"""Authenticated client for the generic Gate and the bracketless core loop.

configure() applies the cascade and records the configuration — a Resolution;
the runtime comes back as the engine's own object carrying a tagged reporter.
sp never brackets execution; capture() survives only as the explicit bracket
for engines that emit no telemetry (ADR 0007).
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import httpx
from opentelemetry.trace import Link, Span, Status, StatusCode, use_span
from pydantic import ValidationError

from sp.address import (
    InstanceRef,
    ScopeRef,
    VersionRef,
    describe_ref,
    format_address,
    parse_address,
)
from sp.errors import (
    ApprovalRequired,
    AuthenticationError,
    AuthorizationRefused,
    Conflict,
    CredentialDeliveredOnce,
    NotFound,
    SelfResolutionRefused,
    SpError,
    StaleSubject,
    StoreMoved,
)
from sp.evaluation import compare_evaluations, group_evaluations
from sp.mint import (
    ContentBindingDeclaration,
    ResolvedContentBinding,
    RunPins,
    bound_content,
    content_binding_declarations,
    describe_resolution,
    engine_adapter,
    flatten_values,
    instantiate_reached_parameters,
    merge_fold,
    mint_resolution,
    rebuild_release,
    recorded_resolution,
    replay_resolution,
    sealed_build,
    sealed_content,
    takes_host_arguments,
)
from sp.records import (
    Actor,
    Decision,
    DoorPointer,
    Edge,
    Evaluation,
    EvaluationComparison,
    EvaluationGroup,
    CompatReport,
    CompatVerdict,
    ChainVerification,
    ContentRevision,
    ContentRevisionSnapshot,
    Exploration,
    ExploredParameter,
    Grant,
    ImpactReport,
    Instance,
    InstanceSelection,
    InstanceVersion,
    InstanceWritePin,
    InterruptProposal,
    InterruptSource,
    Json,
    KindManifest,
    KnownPending,
    KnownProposal,
    LiveDeployment,
    Manifest,
    PendingWorkItem,
    Holder,
    HostAct,
    PermissionTemplate,
    Policy,
    QueryResult,
    RecordFilter,
    ResidenceTransfer,
    ResidenceTransferReceipt,
    ScopeTransfer,
    ScopeTransferReceipt,
    Moved,
    Resolution,
    ResolutionDraft,
    ResolutionParameter,
    Runnable,
    Scope,
    ScopeFold,
    TableQuestion,
    Template,
    TestSetVersion,
    Trace,
    UnknownPending,
    Verdict,
    pending_view,
    reject_manifest_behavior,
)

if TYPE_CHECKING:
    # Annotation-only: importing sp.bridge drags phoenix, the agents SDK and
    # the OTel SDK (~3s). A bridge always arrives from the caller, so the
    # client path never needs the class at runtime.
    from sp.bridge import PhoenixBridge
    from sp.store._s3 import S3Records


# The root scope, spoken explicitly. No write verb defaults to it: a write
# that means "the broadest possible place" says scope=sp.ROOT (P5).
ROOT = "sp://scope/root"


class NothingLive:
    """The pinned absence — say ``expected_current=sp.NOTHING_LIVE``.

    Pins a deployment proposal to "no release has ever gone live for this
    name": the first-activation seed applies only on a virgin deployment
    and refuses ``sp.StaleSubject`` (``pinned=None``) when one is live.
    Leaving ``expected_current`` out stays "unbound" — absence cannot be
    asserted by omission (ADR 0014, 2026-08-17). An explicit ``None`` says
    neither and refuses ``TypeError`` (2026-12-26, narrowing ADR 0014).
    """

    _instance: NothingLive | None = None

    def __new__(cls) -> NothingLive:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "sp.NOTHING_LIVE"


NOTHING_LIVE = NothingLive()


_UNSET: Any = object()


def _refuse_none_pin(value: object, *, parameter: str, pins: str) -> None:
    if value is None:
        raise TypeError(
            f"{parameter}=None pins nothing: leave it out for an unbound write, "
            f"or pass {pins}"
        )


# P8: every parameter that names a record accepts the record itself, a typed
# ref, or the one address grammar — isinstance-dispatched, never duck-typed,
# and a wrong-kind ref refuses naming both kinds.
ScopeLike = str | Scope | ScopeRef


def _scope_id(value: ScopeLike, *, parameter: str) -> str:
    if isinstance(value, Scope):
        return value.id
    if isinstance(value, ScopeRef):
        return value.id
    if isinstance(value, str):
        return value
    raise TypeError(
        f"{parameter} expects a scope — a Scope record, a ScopeRef, or an "
        f"'sp://scope/…' string; got {describe_ref(value)}"
    )


def _record_address(value: Any, *, parameter: str) -> str:
    if isinstance(value, (InstanceRef, VersionRef)):
        return value.address
    if isinstance(value, (Instance, InstanceVersion, InstanceHandle)):
        return value.address
    if isinstance(value, str):
        return value
    raise TypeError(
        f"{parameter} expects an instance — a record, an InstanceRef / "
        f"VersionRef, or an 'sp://kind/name[@selector]' string; got "
        f"{describe_ref(value)}"
    )


# P14 transport honesty: mutating requests carry an actor-scoped
# Idempotency-Key, so retrying them after an ambiguous timeout is SAFE —
# the gate replays the stored response instead of executing twice.
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Read-only POSTs the gate exempts: no key, no retry-key semantics needed.
_IDEMPOTENCY_EXEMPT_PATHS = frozenset(
    {"/query", "/session/logout", "/instances/transfers/export"}
)
_RETRY_ATTEMPTS = 3
_RETRY_BACKOFF_SECONDS = 0.05
# The caller's command a write belongs to (`command`): its id and how many
# writes it has sent so far, in this thread or task.
_COMMAND: ContextVar[list[Any] | None] = ContextVar("sp_command", default=None)


@contextmanager
def command(command_id: str) -> Iterator[None]:
    """Carry the caller's own command id on every write inside the block.

    Each write already carries an Idempotency-Key, but a fresh one per call.
    Inside ``command``, the n-th write sends ``<command_id>`` (then
    ``<command_id>.2``, ``.3``, ...), so a caller that retries a whole command
    after a lost answer, even from another process or another server on the
    same records, gets each write's first answer back and acts on none twice::

        with sp.command(request_id):
            handle.publish(content=edited, reason="Save")

    The writes inside one command run one after another: the number is the
    write's place in that order. Tasks or threads started inside the block
    share its count, so writes sent in parallel may take other numbers on a
    retry, and the gate refuses each one that meets another body under its
    key (409); give each parallel write its own command.
    """
    if not command_id:
        raise ValueError("a command id is a non-empty string")
    token = _COMMAND.set([command_id, 0])
    try:
        yield
    finally:
        _COMMAND.reset(token)


def _idempotency_key() -> str:
    held = _COMMAND.get()
    if held is None:
        return uuid4().hex
    held[1] += 1
    return held[0] if held[1] == 1 else f"{held[0]}.{held[1]}"


class Credential:
    """One actor's API key, held privately — repr and str never show it.

    Deliberately NOT a Record: there is no model_dump path, and no public
    attribute carries key material.
    """

    def __init__(self, key: str) -> None:
        self._key = key

    @classmethod
    def from_file(cls, path: str | Path) -> Credential:
        """Operator convenience: read a key the operator chose to keep on disk."""
        return cls(Path(path).read_text(encoding="utf-8").strip())

    @classmethod
    def from_env(cls) -> Credential:
        """The login() default: SP_API_KEY from the process environment.

        The SDK reads the environment directly and never parses .env files —
        loading .env stays the application's move (direnv / dotenv).
        """
        key = os.environ.get("SP_API_KEY")
        if not key:
            raise AuthenticationError(
                "no credential: pass login(credential=…) or set SP_API_KEY "
                "in the environment"
            )
        return cls(key)

    def __repr__(self) -> str:
        return "Credential(redacted)"

    def __str__(self) -> str:
        return "Credential(redacted)"


@dataclass(frozen=True)
class SessionIdentity:
    """Who a session verified as: the actor plus the channel that proved it."""

    actor: Actor
    channel: str

    @property
    def name(self) -> str:
        return self.actor.name


class ActorCreated:
    """Non-serializable receipt: an actor plus the one-time credential just made for it.

    The wire delivered the key exactly once; the server keeps only the hash.
    Deliberately NOT a Record — no model_dump path can emit the secret into
    a log or a payload.
    """

    def __init__(self, *, actor: Actor, credential: Credential) -> None:
        self.actor = actor
        self.credential = credential

    def __repr__(self) -> str:
        return (
            f"ActorCreated(actor={self.actor.name!r}, credential=Credential(redacted))"
        )

    def reveal_credential(self) -> str:
        """Reveal the one-time credential to an explicit delivery surface.

        The Gate delivered this secret once and retained only its hash. This
        deliberate method lets an operator copy that receipt while repr, str,
        and serialization remain redacted.
        """
        return self.credential._key


def connect(
    url: str | None = None,
    *,
    bridge: PhoenixBridge | None = None,
    timeout: float = 30.0,
) -> World:
    """Open a World at a gate address; url defaults to SP_GATE_URL.

    The bridge binds exactly once, here: it is the two ruled halves — the
    private OTel tracer provider/exporter (stamp-outward) and the platform
    read client (read-inward). Every session on this World reaches the same
    bridge; nothing threads a bridge through individual calls.
    """
    if url is None:
        url = os.environ.get("SP_GATE_URL")
        if not url:
            raise ValueError(
                "no gate url: pass connect(url=…) or set SP_GATE_URL in the environment"
            )
    return World(url, bridge=bridge, timeout=timeout)


_IN_PROCESS_URL = "http://in-process"


def _in_process_door(
    data_dir: str | Path,
    app_factory: Callable[[str | Path], Any] | None = None,
) -> tuple[str, Any]:
    """Build the in-process door: (url, client) over the SAME Gate app.

    The one place the door is assembled — ``open()`` and ``sp.local.Sandbox``
    both call it, so there is exactly one in-process path. The app is the one
    ``create_app`` builds (same route dependencies, same idempotency
    middleware, same AARP envelope); only the transport changes. Starlette's
    sync ASGI client is a blocking portal around that app — no socket, no
    port, no uvicorn. Its ``TestClient`` name is incidental; a direct-store
    client is forbidden because it would have to re-implement route authority.

    The portal is entered ONCE and held for the world's life. Left unentered,
    the client raises a fresh portal — a fresh thread — for every request, and
    the gate's sync routes run on worker threads that die with it; the store's
    connection pool is per-thread, so each verb would open its own connections
    and strand them for the collector to find. Held open, the same worker
    threads serve every request and the pool lends and re-lends what it has.
    (The Gate app declares no lifespan, so entering only starts the portal.)

    ``sp.gate`` and ``starlette.testclient`` are imported here, not at module
    scope, so plain ``import sp`` never pays for a door nobody opened.
    """
    import sp.gate
    from starlette.testclient import TestClient

    app = (app_factory or sp.gate.create_app)(data_dir)
    client = TestClient(
        app,
        base_url=_IN_PROCESS_URL,
        raise_server_exceptions=False,
        follow_redirects=False,
    )
    client.__enter__()
    return _IN_PROCESS_URL, client


def open(
    data_dir: str | Path | S3Records,
    *,
    bridge: PhoenixBridge | None = None,
    app_factory: Callable[[str | Path], Any] | None = None,
    timeout: float = 30.0,
) -> World:
    """Open a World on one box: the Gate app in THIS process, no socket.

    The second door beside :func:`connect`. ``connect(url)`` speaks to a
    separate gate process over HTTP (any language, any box); ``open(data_dir)``
    hosts the very same FastAPI app here and reaches it through an in-process
    ASGI call. Same authority checks, same records, same typed refusals —
    minus the transport. ``app_factory`` mounts a composition's own gate (the
    handbook demo, a host's app) exactly as the loopback server does.

    ``data_dir`` is a folder, or records in S3 (an ``sp.S3Records`` or an
    ``s3://bucket/prefix`` URL): each write lands in the bucket before its
    call returns, and the world reads back whole on the next open.

    The one law: in-process, the Host process IS the Gate process. Authority
    reads are store-driven, so N Worlds over one store stay consistent.
    """
    from sp.store._s3 import local_dir, records_for

    records = records_for(data_dir)
    url, client = _in_process_door(
        data_dir if records is None else records, app_factory
    )
    return World(
        url,
        bridge=bridge,
        timeout=timeout,
        client=client,
        data_dir=local_dir(data_dir if records is None else records),
        records=records,
    )


class World:
    """One gate address plus the one pooled HTTP client every session shares."""

    def __init__(
        self,
        url: str,
        *,
        bridge: PhoenixBridge | None = None,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        data_dir: Path | None = None,
        records: S3Records | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.bridge = bridge
        # A supplied client is the in-process door's blocking ASGI portal; it
        # answers the same request/response surface, so nothing downstream
        # (Session._request included) knows which transport it holds.
        self._client = client if client is not None else httpx.Client(timeout=timeout)
        self._data_dir = data_dir
        self._records = records

    def refresh(self) -> int | None:
        """Take in what other servers wrote to this world's records in S3, and
        return the log position reached (`S3Records.refresh`). A world on a
        folder, or behind a gate elsewhere, is always current: None."""
        return None if self._records is None else self._records.refresh()

    def login(self, credential: Credential | None = None) -> Session:
        """Verify a credential now and return the frozen Session speaking it."""
        return Session(
            self, credential if credential is not None else Credential.from_env()
        )

    def close(self) -> None:
        self._client.close()
        if self._data_dir is not None:
            # The gate store lives in THIS process and pools its connections;
            # a closed in-process world must leave the database quiescent —
            # checkpointable and copyable, no descriptors accumulating.
            from sp.store import close_open_connections

            # Empty the pool BEFORE the portal goes down: the free lists it
            # must clear are thread-local to the portal's worker threads, and
            # a dead thread's list is one the pool can no longer reach — it
            # would linger in a reference cycle until the collector got to it.
            # (Nothing is in flight: close() is the owner's own call.)
            close_open_connections(self._data_dir / "gate.db")
            self._client.__exit__(None, None, None)

    def __enter__(self) -> World:
        return self

    def __exit__(self, *exception: object) -> None:
        self.close()

    def __repr__(self) -> str:
        if self._data_dir is not None:
            return (
                f"World(url={self.url!r}, in-process, "
                f"data_dir={str(self._data_dir)!r})"
            )
        return f"World(url={self.url!r})"


class Session:
    """One verified actor speaking through a World; frozen once constructed.

    Construction verifies the credential eagerly (GET /session/me) — a bad
    key fails at login, never on the tenth call. A session never swaps its
    principal; another identity is another login() on the same World.
    """

    me: SessionIdentity
    instances: Instances
    scopes: Scopes
    layers: Layers
    edges: Edges
    tags: Tags
    actors: Actors
    acts: Acts
    permission_templates: PermissionTemplates
    runnables: Runnables
    decisions: Decisions
    interrupts: Interrupts

    def __init__(self, world: World, credential: Credential) -> None:
        object.__setattr__(self, "_world", world)
        object.__setattr__(self, "_credential", credential)
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "instances", Instances(self))
        object.__setattr__(self, "scopes", Scopes(self))
        object.__setattr__(self, "layers", Layers(self))
        object.__setattr__(self, "edges", Edges(self))
        object.__setattr__(self, "tags", Tags(self))
        object.__setattr__(self, "actors", Actors(self))
        object.__setattr__(self, "acts", Acts(self))
        object.__setattr__(self, "permission_templates", PermissionTemplates(self))
        object.__setattr__(self, "runnables", Runnables(self))
        object.__setattr__(self, "releases", Releases(self))
        object.__setattr__(self, "decisions", Decisions(self))
        object.__setattr__(self, "interrupts", Interrupts(self))
        identity = self._request("GET", "/session/me")
        object.__setattr__(
            self,
            "me",
            SessionIdentity(
                actor=Actor.model_validate(identity["actor"]),
                channel=str(identity["channel"]),
            ),
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(
            f"Session is frozen: cannot set {name!r}; a session never changes "
            "its principal — log in again on the World for another identity"
        )

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"Session is frozen: cannot delete {name!r}")

    def __repr__(self) -> str:
        state = "closed" if self._closed else "open"
        return (
            f"Session(actor={self.me.actor.name!r}, "
            f"channel={self.me.channel!r}, {state})"
        )

    def close(self) -> None:
        """Logically close this session; the World's shared pool stays open."""
        object.__setattr__(self, "_closed", True)

    def my_grants(self) -> list[Grant]:
        """The acting actor's own grants — a self-read, no admin grant needed."""
        return [
            Grant.model_validate(row) for row in self._request("GET", "/session/grants")
        ]

    def may(
        self, act: str, *, scope: ScopeLike
    ) -> Literal["perform", "propose"] | None:
        """What this session may do with ``act`` at ``scope`` now: perform it,
        only propose it, or nothing (None). The PDP that guards every write
        answers, for sp's own acts and a host's declared ones alike, so a host
        checks a right by asking, never by re-deriving scope ancestry; a grant
        taken back answers at once. A self-read: no admin grant needed."""
        return self._request(
            "GET",
            "/session/may",
            params={"act": act, "scope": _scope_id(scope, parameter="may scope=")},
        )["effect"]

    def rights(self, *, scope: ScopeLike) -> dict[str, Literal["perform", "propose"]]:
        """Every act this session may perform or propose at ``scope``, each as
        ``may`` answers it, in one read: what a screen draws its buttons from."""
        return self._request(
            "GET",
            "/session/rights",
            params={"scope": _scope_id(scope, parameter="rights scope=")},
        )

    def revoke_actor(self, actor_id: str, *, reason: str) -> Actor:
        return Actor.model_validate(
            self._request(
                "POST", f"/actors/{actor_id}/revoke", json={"reason": reason}
            )
        )

    def permissions(
        self, actor_id: str, *, scope: ScopeLike | None = None
    ) -> list[Grant]:
        """An actor's grants. With ``scope``, only those given there or beneath
        it, read by whoever may read permissions at that scope: a workspace's
        admin reads a person's rights at that workspace, never elsewhere."""
        params = (
            None
            if scope is None
            else {"scope": _scope_id(scope, parameter="permissions scope=")}
        )
        return [
            Grant.model_validate(row)
            for row in self._request(
                "GET", f"/actors/{actor_id}/permissions", params=params
            )
        ]

    def grant(self, actor_id: str, *grants: Grant, reason: str) -> None:
        """Give grants in one act, each checked at its own scope.

        A template is given as its grants: ``grant(actor, *admin.at(atlas))``.
        """
        self._request(
            "POST",
            f"/actors/{actor_id}/grants",
            json={
                "grants": [grant.model_dump(mode="json") for grant in grants],
                "reason": reason,
            },
        )

    def revoke_grant(self, actor_id: str, *grants: Grant, reason: str) -> None:
        """Take back some grants in one act; the actor keeps the rest.

        Each is checked at its own scope, and the next act that needed one is
        refused at once, an open session's included. A template is taken back
        as its grants: ``revoke_grant(actor, *admin.at(atlas))``.
        """
        self._request(
            "POST",
            f"/actors/{actor_id}/revoked-grants",
            json={
                "grants": [grant.model_dump(mode="json") for grant in grants],
                "reason": reason,
            },
        )

    def set_policy(
        self, *, act: str, scope: ScopeLike, four_eyes: bool, reason: str
    ) -> Policy:
        """Demand (or stop demanding) a second pair of eyes for one act.

        With ``four_eyes=True`` at ``scope``, a Decision for ``act`` there —
        and anywhere beneath it, unless a nearer policy says otherwise —
        refuses ``sp.SelfResolutionRefused`` when the actor that proposed it
        tries to resolve it; the Decision stays pending for someone else.
        Off everywhere until said. A human hand only.
        """
        return Policy.model_validate(
            self._request(
                "PUT",
                "/policies",
                json={
                    "act": act,
                    "scope": _scope_id(scope, parameter="set_policy scope="),
                    "four_eyes": four_eyes,
                    "reason": reason,
                },
            )
        )

    def impact(self, scope: ScopeLike) -> ImpactReport:
        return ImpactReport.model_validate(
            self._request(
                "GET",
                "/scopes/impact",
                params={"scope": _scope_id(scope, parameter="impact scope=")},
            )
        )

    def list_actors(self) -> list[Actor]:
        return [Actor.model_validate(row) for row in self._request("GET", "/actors")]

    def holders(self, *, scope: ScopeLike) -> list[Holder]:
        """Who holds rights that reach ``scope`` (given there, above it or
        beneath it), each with those grants, in one read: a workspace's people.
        Read by whoever may list actors and read permissions at that scope."""
        return [
            Holder.model_validate(row)
            for row in self._request(
                "GET",
                "/holders",
                params={"scope": _scope_id(scope, parameter="holders scope=")},
            )
        ]

    def set_actor_alias(
        self, actor_id: str, *, system: str, alias: str, reason: str
    ) -> Actor:
        return Actor.model_validate(
            self._request(
                "PUT",
                f"/actors/{actor_id}/aliases/{system}",
                json={"alias": alias, "reason": reason},
            )
        )

    def at(self, scope: ScopeLike) -> ScopedSession:
        """An immutable view of this session bound to one scope.

        Writes through the view carry the scope without repeating it; the
        base session is unchanged. A view never rebinds — a different scope
        is another ``at()`` on the base session.
        """
        return ScopedSession(self, _scope_id(scope, parameter="at() scope"))

    def _runnable_handle(
        self, record: Runnable, space: Callable[..., Any]
    ) -> RegisteredRunnable:
        """Build the handle type this session hands back for runnables.

        Project session subclasses override this to return their own typed
        handle from the one registration/lookup path.
        """
        return RegisteredRunnable(session=self, record=record, space=space)

    def runnable(
        self,
        name: str,
        *,
        space: Callable[..., Any],
        ref: str | None = None,
        aliases: Collection[str] = (),
    ) -> RegisteredRunnable:
        """One phone-book lookup (GET /runnables/{name}) — never a scan. The row
        may name ``space`` in any way ``verify_space`` accepts."""
        record = self.runnables._record(name)
        verify_space(record, space, ref=ref, aliases=aliases)
        return self.runnables._bind(record, space)

    def list_resolutions(self) -> list[Resolution]:
        """Sugar over query(RecordFilter): the resolution-role manifests."""
        return [
            Manifest.from_wire(payload).as_resolution()
            for payload in self._query_records(
                RecordFilter(record="manifest", role="resolution")
            )
        ]

    def recall(self, manifest_id: str, *, reason: str) -> Decision:
        return Decision.model_validate(
            self._request(
                "POST", f"/manifests/{manifest_id}/recall", json={"reason": reason}
            )
        )

    def verify_chain(self) -> ChainVerification:
        return ChainVerification.model_validate(self._request("GET", "/chain/verify"))

    def decision(self, decision_id: str) -> Decision:
        return Decision.model_validate(
            self._request("GET", f"/decisions/{decision_id}")
        )

    def pending(self) -> list[KnownPending[KnownProposal] | UnknownPending]:
        """This actor's pending decisions, typed per act.

        A known act arrives as ``KnownPending`` with its typed proposal
        payload; an unknown act arrives as ``UnknownPending`` with the raw
        payload intact — never a crash (W15).
        """
        return [
            pending_view(PendingWorkItem.model_validate(row))
            for row in self._request("GET", "/pending")
        ]

    def query(
        self,
        record_filter: RecordFilter,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        include_records: bool = False,
    ) -> QueryResult:
        """THE read primitive: one typed filter, filtered server-side.

        Pagination is a stable keyset cursor over ``(created_at, id)`` —
        pass ``limit=`` for a page and walk ``next_cursor`` until ``None``;
        a concurrent append can never duplicate or skip rows already walked.
        ``include_records=True`` carries each row's full record back in the
        SAME round-trip, so reading N records never costs N follow-up
        ``resolve()`` calls; without it a row is its projection and
        ``payload`` is ``None``.
        """
        return QueryResult.model_validate(
            self._request(
                "POST",
                "/query",
                json={
                    **record_filter.model_dump(mode="json"),
                    "cursor": cursor,
                    "limit": limit,
                    "include_records": include_records,
                },
            )
        )

    def _query_records(self, record_filter: RecordFilter) -> list[Json]:
        """The hydration seam every list verb rides: full record payloads
        for one filter, straight off query(RecordFilter)."""
        result = self.query(record_filter, include_records=True)
        payloads: list[Json] = []
        for row in result.records:
            if row.payload is None:
                raise SpError(f"query hydration returned no payload for {row.id!r}")
            payloads.append(row.payload)
        return payloads

    def register_kind(self, declaration: KindManifest | Json) -> Manifest:
        # Behavior smuggled into a declaration is refused before the wire — a
        # callable can never be JSON, so the registration seam is where it dies.
        if isinstance(declaration, KindManifest):
            body = declaration.model_dump(mode="json")
        else:
            reject_manifest_behavior(declaration)
            body = KindManifest.model_validate(declaration).model_dump(mode="json")
        return Manifest.from_wire(self._request("POST", "/kinds", json=body))

    def ensure_kind(self, declaration: KindManifest | Json) -> KindManifest:
        """Register-or-verify one kind declaration (ensure, ADR 0015).

        Absent registers it; present-and-identical returns the registered
        declaration; present-but-different raises ``sp.Conflict`` — an
        ensure never revises a registered kind. A lost registration race
        lands on the same verify.
        """
        if isinstance(declaration, KindManifest):
            wanted = declaration
        else:
            reject_manifest_behavior(declaration)
            wanted = KindManifest.model_validate(declaration)
        try:
            existing = self.kind(wanted.kind)
        except NotFound:
            try:
                self.register_kind(wanted)
            except Conflict as refusal:
                # Only a lost registration race leaves the kind readable;
                # any other refusal (a door naming an unregistered
                # runnable, …) surfaces itself, never a masking NotFound.
                try:
                    existing = self.kind(wanted.kind)
                except NotFound:
                    raise refusal from None
            else:
                return wanted
        if existing.model_dump(mode="json") != wanted.model_dump(mode="json"):
            raise Conflict(
                f"kind is already registered with a different declaration: "
                f"{wanted.kind!r}; ensure_kind never revises a kind"
            )
        return existing

    def kind(self, kind: str) -> KindManifest:
        return KindManifest.model_validate(self._request("GET", f"/kinds/{kind}"))

    def kinds(self) -> list[KindManifest]:
        return [
            KindManifest.model_validate(row) for row in self._request("GET", "/kinds")
        ]

    def decide(
        self,
        decision: Decision | str | None = None,
        *,
        question: TableQuestion | None = None,
        option: str,
        reason: str,
        edits: Json | None = None,
        answer: Json | None = None,
    ) -> Manifest | Decision:
        """Resolve a pending Decision or decide one pulled table question."""
        if (decision is None) == (question is None):
            raise TypeError("decide() requires exactly one of decision or question")
        if question is not None:
            if edits is not None:
                raise TypeError("decide(question=...) does not accept edits")
            options = question.ask.options
            return Decision.model_validate(
                self._request(
                    "POST",
                    "/questions/decide",
                    json={
                        "about": question.about,
                        "prompt": question.ask.prompt,
                        "options": list(options) if options is not None else None,
                        "answer_name": question.answer_name,
                        "provenance": question.provenance,
                        "option": option,
                        "reason": reason,
                        "answer": answer,
                    },
                )
            )
        assert decision is not None
        return self._decide(
            decision,
            option=option,
            reason=reason,
            selection=None,
            edits=edits,
            answer=answer,
        )

    def _decide(
        self,
        decision: Decision | str,
        *,
        option: str,
        reason: str,
        selection: InstanceHandle | None,
        edits: Json | None = None,
        answer: Json | None = None,
    ) -> Manifest | Decision:
        decision_id = decision.id if isinstance(decision, Decision) else decision
        payload: Json = {"option": option, "reason": reason}
        if selection is not None:
            payload["selection"] = selection.write_pin.model_dump(mode="json")
        if edits is not None:
            payload["edits"] = edits
        if answer is not None:
            payload["answer"] = answer
        result = self._request(
            "POST",
            f"/decisions/{decision_id}/apply",
            json=payload,
        )
        try:
            return Decision.model_validate(result)
        except ValidationError:
            pass
        return Manifest.from_wire(result)

    def file_verdict(
        self,
        *,
        trace_id: str,
        correct: bool,
        unsafe_omission: bool,
        note: str,
    ) -> Verdict:
        return Verdict.model_validate(
            self._request(
                "POST",
                "/verdicts",
                json={
                    "trace_id": trace_id,
                    "correct": correct,
                    "unsafe_omission": unsafe_omission,
                    "note": note,
                },
            )
        )

    def verdicts(self, trace_id: str) -> list[Verdict]:
        return [
            Verdict.model_validate(row)
            for row in self._request("GET", "/verdicts", params={"trace_id": trace_id})
        ]

    def propose_golden(
        self,
        *,
        instance: str,
        source_trace_id: str,
        expected_answer: str,
        reason: str,
    ) -> Decision:
        return Decision.model_validate(
            self._request(
                "POST",
                f"/test-sets/{instance}/golden-proposals",
                json={
                    "source_trace_id": source_trace_id,
                    "expected_answer": expected_answer,
                    "reason": reason,
                },
            )
        )

    def test_set(self, manifest_id: str) -> TestSetVersion:
        return TestSetVersion.model_validate(
            self._request("GET", f"/manifests/{manifest_id}/test-set")
        )

    def resolve(
        self,
        identifier: str
        | Manifest
        | Instance
        | InstanceRef
        | VersionRef
        | InstanceHandle,
    ) -> Manifest:
        """One exact record from any identifier form — the returned manifest
        arrives role-typed (Resolution / InstanceVersion / Template / …)."""
        if isinstance(identifier, Manifest):
            identifier = identifier.id
        else:
            identifier = _record_address(identifier, parameter="resolve identifier")
        return Manifest.from_wire(
            self._request("GET", "/resolve", params={"identifier": identifier})
        )

    def content(self, version: str | InstanceVersion) -> Json:
        """The exact content an instance-version Pin holds, as a Reading's
        ``content`` reads it: a read of a version a release or a build named,
        with no selection of its instance first."""
        pin = version.id if isinstance(version, InstanceVersion) else version
        return self._request("GET", "/instances/content", params={"version": pin})

    def trace(self, trace_id: str) -> Trace:
        """U10: one recorded event sequence, served by the gate's bridge."""
        return Trace.model_validate(self._request("GET", f"/traces/{trace_id}"))

    def traces(self, resolution: str) -> list[Trace]:
        """U10: every recorded trace whose spans pin this resolution."""
        return [
            Trace.model_validate(row)
            for row in self._request(
                "GET", "/traces", params={"resolution": resolution}
            )
        ]

    def live(self, name: str) -> LiveDeployment:
        return LiveDeployment.model_validate(
            self._request("GET", "/live", params={"name": name})
        )

    def propose_live(
        self,
        *,
        name: str,
        release: str | Manifest | NothingLive,
        evidence: list[str],
        reason: str,
        expected_current: str | Manifest | NothingLive = _UNSET,
        scope: ScopeLike | None = None,
    ) -> Decision:
        """Propose a deployment transition, optionally bound to its current Release.

        A deployment lives at one scope (a workspace), placed by its first
        proposal: the proposal is checked there, and so are the decision's
        resolver, its four-eyes policy and any grant taken back since.
        ``scope`` left out is the deployment's own scope, or the root for a
        name never proposed; a scope other than its own refuses.

        ``release=NOTHING_LIVE`` proposes taking the deployment OFF — absence
        is a set-live target, never a retire verb (ADR 0002). A later proposal
        pinned ``expected_current=NOTHING_LIVE`` brings a Release back.

        ``expected_current=NOTHING_LIVE`` pins absence instead: the proposal
        applies only while nothing has ever gone live for ``name`` and
        refuses ``sp.StaleSubject`` otherwise (ADR 0014).

        ``expected_current`` left out proposes from whatever is live now. An
        explicit ``None`` refuses ``TypeError`` before any request
        (2026-12-26, narrowing ADR 0014).
        """

        _refuse_none_pin(
            expected_current,
            parameter="expected_current",
            pins="sp.NOTHING_LIVE to assert nothing is live, or the exact Release",
        )
        expected_absent = isinstance(expected_current, NothingLive)
        if isinstance(release, NothingLive):
            if expected_absent:
                raise TypeError(
                    "release=NOTHING_LIVE with expected_current=NOTHING_LIVE is "
                    "contradictory: taking a deployment off requires something "
                    "live to take off"
                )
            release_id: str | None = None
        else:
            release_id = release.id if isinstance(release, Manifest) else release
        pin: Json = {}
        if expected_current is not _UNSET and not expected_absent:
            expected_current_id = (
                expected_current.id
                if isinstance(expected_current, Manifest)
                else expected_current
            )
            try:
                parsed = parse_address(expected_current_id)
            except ValueError as error:
                raise TypeError(
                    "expected_current requires an exact canonical Manifest identity"
                ) from error
            if (
                parsed.kind != "manifest"
                or parsed.selector is not None
                or len(parsed.name) != 64
                or any(character not in "0123456789abcdef" for character in parsed.name)
                or expected_current_id != format_address("manifest", parsed.name)
            ):
                raise TypeError(
                    "expected_current requires an exact canonical "
                    "'sp://manifest/<digest>' identity"
                )
            pin = {"expected_current": expected_current_id}

        return Decision.model_validate(
            self._request(
                "POST",
                "/deployments/proposals",
                json={
                    "name": name,
                    "release": release_id,
                    "evidence": evidence,
                    "reason": reason,
                    **pin,
                    "expected_absent": expected_absent,
                    "scope": (
                        None
                        if scope is None
                        else _scope_id(scope, parameter="propose_live scope=")
                    ),
                },
            )
        )

    def compare_evaluations(
        self, baseline: Evaluation, candidate: Evaluation, *, metric: str
    ) -> EvaluationComparison:
        return compare_evaluations(
            baseline, candidate, resolve=self.resolve, metric=metric
        )

    def group_evaluations(self, evaluations: list[Evaluation]) -> list[EvaluationGroup]:
        return group_evaluations(evaluations, resolve=self.resolve)

    def _mint_resolution(
        self,
        draft: Json,
        *,
        scope: str | None = None,
        folded_layers: list[str] | None = None,
        release: str | None = None,
    ) -> Resolution:
        return Manifest.from_wire(
            self._request(
                "POST",
                "/manifests/resolutions",
                json={
                    "draft": draft,
                    "scope": scope,
                    "folded_layers": folded_layers,
                    **({"release": release} if release is not None else {}),
                },
            )
        ).as_resolution()

    def _content_revision_snapshot(
        self, instance_versions: list[str]
    ) -> ContentRevisionSnapshot:
        return ContentRevisionSnapshot.model_validate(
            self._request(
                "GET",
                "/instances/revisions/snapshot",
                params={"versions": json.dumps(instance_versions)},
            )
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        if self._closed:
            raise RuntimeError(
                f"session for {self.me.actor.name!r} is closed; "
                "log in again on the World"
            )
        headers = {"Authorization": f"Bearer {self._credential._key}"}
        if "json" in kwargs:
            # Serialize exactly once per logical call: every retry sends
            # byte-identical body bytes, so the server's canonical hash
            # (byte-level) recognizes the retry as the SAME act.
            kwargs["content"] = json.dumps(kwargs.pop("json")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        keyed = method in _MUTATING_METHODS and path not in _IDEMPOTENCY_EXEMPT_PATHS
        if keyed:
            # One key per logical call, REUSED across this call's retries —
            # an ambiguous timeout replays the stored response instead of
            # minting a second record (P14). A new call is a new key.
            headers["Idempotency-Key"] = _idempotency_key()
        attempts = _RETRY_ATTEMPTS if keyed else 1
        for attempt in range(1, attempts + 1):
            try:
                response = self._world._client.request(
                    method,
                    self._world.url + path,
                    headers=headers,
                    **kwargs,
                )
                break
            except httpx.TransportError:
                if attempt == attempts:
                    raise
                time.sleep(_RETRY_BACKOFF_SECONDS * attempt)
        if response.is_error:
            self._raise_typed(response)
        return response.json()

    def _raise_typed(self, response: httpx.Response) -> None:
        """Translate one error response into the taxonomy — the only place.

        The wire is the kept AARP envelope and its codes; this reads it and
        raises the typed outcome. A parked write costs one extra GET to hand
        back the typed pending Decision instead of an id to spelunk.
        """
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if (
            isinstance(payload, dict)
            and payload.get("decision") is False
            and isinstance(payload.get("context"), dict)
        ):
            context = payload["context"]
            message = (
                f"gate returned {response.status_code}: "
                f"{context.get('reason', context)}"
            )
            access_request = context.get("access_request")
            if context.get("reason") == "approval_required" and isinstance(
                access_request, dict
            ):
                decision = self.decision(str(access_request["id"]))
                raise ApprovalRequired(message, decision=decision, context=context)
            code = context.get("code")
            if code == "stale_subject":
                raise StaleSubject(
                    message,
                    current=context.get("current"),
                    pinned=context.get("pinned"),
                    context=context,
                )
            if code == "authentication":
                raise AuthenticationError(message, context=context)
            if code == "four_eyes":
                raise SelfResolutionRefused(
                    message,
                    decision=context.get("decision"),
                    proposed_by=context.get("proposed_by"),
                    context=context,
                )
            raise AuthorizationRefused(
                message,
                actor=context.get("actor"),
                act=context.get("act"),
                scope=context.get("scope"),
                missing=context.get("missing"),
                context=context,
            )
        detail = (
            payload.get("detail", response.text)
            if isinstance(payload, dict)
            else response.text
        )
        message = f"gate returned {response.status_code}: {detail}"
        if response.status_code == 401:
            raise AuthenticationError(message)
        if response.status_code == 404:
            raise NotFound(message)
        if response.status_code == 409:
            if isinstance(payload, dict) and payload.get("code") == "store_moved":
                raise StoreMoved(message)
            raise Conflict(message)
        raise SpError(message)


class Scopes:
    """Authenticated collection for the one scope tree."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def list(self, *, include_retired: bool = False) -> list[Scope]:
        """The scope tree. Retired scopes are off by default, never gone."""
        return [
            Scope.model_validate(row)
            for row in self.session._request(
                "GET",
                "/scopes",
                params={"include_retired": "true" if include_retired else "false"},
            )
        ]

    def create(self, *, parent: ScopeLike, path: str, reason: str) -> Scope:
        return Scope.model_validate(
            self.session._request(
                "POST",
                "/scopes",
                json={
                    "parent": _scope_id(parent, parameter="scopes.create parent="),
                    "path": path,
                    "reason": reason,
                },
            )
        )

    def ensure(self, *, parent: ScopeLike, path: str, reason: str) -> Scope:
        """Create-or-return the child scope ``path`` under ``parent``
        (ensure, ADR 0015).

        A scope carries no content to diverge, so present simply returns
        the existing child; absent creates it; a lost create race returns
        the winner.
        """
        parent_id = _scope_id(parent, parameter="scopes.ensure parent=")

        def existing_child() -> Scope | None:
            for scope in self.list():
                if (
                    scope.parent_id == parent_id
                    and scope.display_path.rsplit("/", 1)[-1] == path
                ):
                    return scope
            return None

        found = existing_child()
        if found is not None:
            return found
        try:
            return self.create(parent=parent_id, path=path, reason=reason)
        except Conflict:
            found = existing_child()
            if found is None:
                raise
            return found

    def rename(self, *, scope: ScopeLike, path: str, reason: str) -> Scope:
        return Scope.model_validate(
            self.session._request(
                "POST",
                "/scopes/rename",
                json={
                    "scope": _scope_id(scope, parameter="scopes.rename scope="),
                    "path": path,
                    "reason": reason,
                },
            )
        )

    def retire(self, *, scope: ScopeLike, reason: str) -> Scope:
        """Retire a scope: soft, recorded, and the segment is never reborn.

        The scope leaves `list()`, its display path stays taken forever, and
        records already stamped beneath it stay queryable. There is no
        cascade (a live child refuses) and no un-retire.
        """
        return Scope.model_validate(
            self.session._request(
                "POST",
                "/scopes/retire",
                json={
                    "scope": _scope_id(scope, parameter="scopes.retire scope="),
                    "reason": reason,
                },
            )
        )

    def import_transfer(
        self,
        transfer: ScopeTransfer,
        *,
        under: ScopeLike,
        names: dict[str, str] | None = None,
        reason: str,
    ) -> ScopeTransferReceipt:
        """Take another world's scope in under ``under``: its people with their keys, their rights there and the
        decisions made there (``sp.read(...).export_scope``; ADR 0027). The root
        operator's alone, all or nothing; taking the same transfer in again writes nothing.

        ``names`` renames a person whose name another actor already holds here (by their id in the transfer); a
        name or key held here refuses the whole move with ``sp.Conflict``, naming each.
        """
        return ScopeTransferReceipt.model_validate(
            self.session._request(
                "POST",
                "/scopes/transfers/import",
                json={
                    "transfer": transfer.model_dump(mode="json"),
                    "under": _scope_id(under, parameter="scopes.import_transfer under="),
                    "names": dict(names or {}),
                    "reason": reason,
                },
            )
        )

    def template(self, *, scope: ScopeLike, reason: str) -> Template:
        """Materialize a scope subtree — returns the typed Template view."""
        return Manifest.from_wire(
            self.session._request(
                "POST",
                "/scopes/template",
                json={
                    "scope": _scope_id(scope, parameter="scopes.template scope="),
                    "reason": reason,
                },
            )
        ).as_template()

    def instantiate(
        self,
        *,
        template: str | Manifest,
        parent: ScopeLike,
        path: str,
        reason: str,
    ) -> Scope:
        return Scope.model_validate(
            self.session._request(
                "POST",
                "/scopes/instantiate",
                json={
                    "template": (
                        template.id if isinstance(template, Manifest) else template
                    ),
                    "parent": _scope_id(parent, parameter="scopes.instantiate parent="),
                    "path": path,
                    "reason": reason,
                },
            )
        )


class Layers:
    """Authenticated collection for the override documents the cascade folds.

    Constructed unbound on a Session (every write says scope=) or bound by
    a ``session.at(scope)`` view (the view's scope rides every write).
    """

    def __init__(self, session: Session, *, scope: str | None = None) -> None:
        self.session = session
        self._scope = scope

    def create(
        self,
        *,
        name: str,
        space: str,
        overrides: Json,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> InstanceVersion:
        return Manifest.from_wire(
            self.session._request(
                "POST",
                "/layers",
                json={
                    "name": name,
                    "scope": _bind_scope(
                        self._scope,
                        _optional_scope(scope, "layers.create"),
                        verb="layers.create",
                    ),
                    "space": space,
                    "overrides": overrides,
                    "reason": reason,
                },
            )
        ).as_instance_version()

    def set(
        self,
        *,
        space: str,
        overrides: Json,
        reason: str,
        scope: ScopeLike | None = None,
        expected: str | InstanceVersion = _UNSET,
    ) -> InstanceVersion:
        """The layer's next version. ``expected`` is the version the change was
        made from: when the layer has moved since, ``sp.StaleSubject`` names
        both and nothing is written (ADR 0021). Left out, the write is made
        from the version the layer is at; an explicit ``None`` refuses
        ``TypeError`` before any request (2026-12-26)."""
        _refuse_none_pin(
            expected, parameter="expected", pins="the exact version the change was made from"
        )
        pin: Json = (
            {}
            if expected is _UNSET
            else {
                "expected": (
                    expected.id if isinstance(expected, InstanceVersion) else expected
                )
            }
        )
        return Manifest.from_wire(
            self.session._request(
                "POST",
                "/layers/set",
                json={
                    "scope": _bind_scope(
                        self._scope,
                        _optional_scope(scope, "layers.set"),
                        verb="layers.set",
                    ),
                    "space": space,
                    "overrides": overrides,
                    "reason": reason,
                    **pin,
                },
            )
        ).as_instance_version()

    def seed(
        self,
        *,
        source: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        name: str,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> InstanceVersion:
        return Manifest.from_wire(
            self.session._request(
                "POST",
                "/layers/seed",
                json={
                    "source": _record_address(source, parameter="layers.seed source="),
                    "name": name,
                    "scope": _bind_scope(
                        self._scope,
                        _optional_scope(scope, "layers.seed"),
                        verb="layers.seed",
                    ),
                    "reason": reason,
                },
            )
        ).as_instance_version()

    def promote(
        self,
        *,
        space: str,
        field: str,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> Decision:
        return Decision.model_validate(
            self.session._request(
                "POST",
                "/layers/promote",
                json={
                    "scope": _bind_scope(
                        self._scope,
                        _optional_scope(scope, "layers.promote"),
                        verb="layers.promote",
                    ),
                    "space": space,
                    "field": field,
                    "reason": reason,
                },
            )
        )


class Edges:
    """Authenticated collection for cross-layer references and their modes.

    Track and Pin are CREATE-ONLY verbs (P9): an existing edge refuses
    toward ``repoint()``, the one mode/selector-change path — its own
    transition record preserving the original edge's authorship.

    Constructed unbound on a Session (every write says scope=) or bound by
    a ``session.at(scope)`` view (the view's scope rides every write).
    """

    def __init__(self, session: Session, *, scope: str | None = None) -> None:
        self.session = session
        self._scope = scope

    def track(
        self,
        *,
        target: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> Edge:
        """Create a track edge: the reference follows a named tag."""
        return self._create(
            target=target,
            mode="track",
            reason=reason,
            scope=scope,
            verb="edges.track",
        )

    def pin(
        self,
        *,
        target: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> Edge:
        """Create a pin edge: the reference freezes an exact version (@vN)."""
        return self._create(
            target=target,
            mode="pin",
            reason=reason,
            scope=scope,
            verb="edges.pin",
        )

    def _create(
        self,
        *,
        target: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        mode: Literal["track", "pin"],
        reason: str,
        scope: ScopeLike | None,
        verb: str,
    ) -> Edge:
        return Edge.model_validate(
            self.session._request(
                "POST",
                "/edges",
                json={
                    "scope": _bind_scope(
                        self._scope,
                        _optional_scope(scope, verb),
                        verb=verb,
                    ),
                    "target": _record_address(target, parameter=f"{verb} target="),
                    "mode": mode,
                    "reason": reason,
                },
            )
        )

    def repoint(
        self,
        *,
        target: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> Decision:
        """Re-point the scope's existing edge — the mode-change act (P9).

        The selector's shape chooses the new mode (@vN pins, @tag tracks).
        Returns the transition Decision: a NEW record carrying the
        repointing actor, the reason, and the from/to modes — the original
        edge's authorship is never overwritten in place.
        """
        return Decision.model_validate(
            self.session._request(
                "POST",
                "/edges/repoint",
                json={
                    "scope": _bind_scope(
                        self._scope,
                        _optional_scope(scope, "edges.repoint"),
                        verb="edges.repoint",
                    ),
                    "target": _record_address(
                        target, parameter="edges.repoint target="
                    ),
                    "reason": reason,
                },
            )
        )

    def list(self, scope: ScopeLike | None = None) -> list[Edge]:
        params = (
            {"scope": _scope_id(scope, parameter="edges.list scope=")}
            if scope is not None
            else {}
        )
        return [
            Edge.model_validate(row)
            for row in self.session._request("GET", "/edges", params=params)
        ]


class Tags:
    """Authenticated collection for named tags — every move is a decision.

    Writes stay on the session (a record carries no credential): the thing
    being tagged arrives as the record/handle itself, or as a str address
    in the one ``kind/name[@selector]`` grammar — call sites never
    assemble addresses out of f-strings.
    """

    def __init__(self, session: Session) -> None:
        self.session = session

    def move(
        self,
        record_or_ref: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        tag: str,
        *,
        reason: str,
    ) -> Decision:
        """Move ``tag`` onto the version the record/handle/address names."""
        return Decision.model_validate(
            self.session._request(
                "POST",
                "/tags/move",
                json={
                    "address": (
                        record_or_ref.version.address
                        if isinstance(record_or_ref, InstanceHandle)
                        else _record_address(
                            record_or_ref, parameter="tags.move record_or_ref="
                        )
                    ),
                    "tag": tag,
                    "reason": reason,
                },
            )
        )


class ScopedSession:
    """One session bound to one scope — an immutable view, never a transport.

    Writes through the view's namespaces carry the scope without repeating
    it. The base session is unchanged; the view is frozen like Session and
    never rebinds — a different scope is another ``session.at(...)``.
    """

    scope: str
    instances: Instances
    layers: Layers
    edges: Edges

    def __init__(
        self,
        session: Session,
        scope: str,
    ) -> None:
        object.__setattr__(self, "session", session)
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "instances", Instances(session, scope=scope))
        object.__setattr__(self, "layers", Layers(session, scope=scope))
        object.__setattr__(self, "edges", Edges(session, scope=scope))

    def at(self, scope: str) -> ScopedSession:
        raise RuntimeError(
            f"this view is already bound to {self.scope!r} and never rebinds; "
            "ask the base session: session.at(scope)"
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(
            f"ScopedSession is frozen: cannot set {name!r}; a view never "
            "changes its scope — take another at() on the base session"
        )

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"ScopedSession is frozen: cannot delete {name!r}")

    def __repr__(self) -> str:
        return (
            f"ScopedSession(actor={self.session.me.actor.name!r}, scope={self.scope!r})"
        )


class Actors:
    """Authenticated collection for creating actors (one verb, two authorities) and renewing their keys."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def add(
        self,
        *,
        name: str,
        kind: Literal["human", "agent"],
        role: str | None = None,
        grants: list[Grant] | None = None,
        expires_at: str | None = None,
        reason: str,
    ) -> ActorCreated:
        """Create an actor; the receipt carries its credential exactly once.

        Exactly one authority shape: `role=` uses the operator route and its
        role bundle; `grants=` uses the grant-checked delegation route (the
        acting actor can never hand out authority it does not hold).
        """
        if (role is None) == (grants is None):
            raise ValueError(
                "actors.add takes exactly one authority shape: role=… "
                "(operator role bundle) or grants=… (delegated, grant-checked)"
            )
        if role is not None:
            if expires_at is not None:
                raise ValueError(
                    "expires_at is a delegation feature; role-bundle "
                    "registration cannot express an expiry"
                )
            payload = self.session._request(
                "POST",
                "/actors",
                json={"name": name, "kind": kind, "role": role, "reason": reason},
            )
        else:
            payload = self.session._request(
                "POST",
                "/actors/mint",
                json={
                    "name": name,
                    "kind": kind,
                    "grants": [item.model_dump(mode="json") for item in grants or []],
                    "expires_at": expires_at,
                    "reason": reason,
                },
            )
        return self._open_receipt(payload)

    def renew_key(self, actor_id: str, *, reason: str) -> ActorCreated:
        """Give an actor a new credential, delivered once like its first; the old one signs nobody in any more."""
        return self._open_receipt(
            self.session._request(
                "POST", f"/actors/{actor_id}/key", json={"reason": reason}
            )
        )

    @staticmethod
    def _open_receipt(payload: Json) -> ActorCreated:
        if payload.get("key") is None:
            # The gate replayed a secret-minting receipt: the credential
            # crossed the wire exactly once on the original response and was
            # lost with it. The actor EXISTS; fabricating a credential here
            # would be a lie — surface the typed outcome instead.
            raise CredentialDeliveredOnce(
                str(
                    payload.get("secret_delivery")
                    or "the credential was delivered exactly once and cannot "
                    "be replayed; renew its key"
                ),
                actor=Actor.model_validate(payload["actor"]),
            )
        return ActorCreated(
            actor=Actor.model_validate(payload["actor"]),
            credential=Credential(str(payload["key"])),
        )


class Acts:
    """A host's own acts (a member asks in the host's chat): granted, taken back and answered by ``may`` like sp's."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def ensure(self, *, name: str, reason: str) -> HostAct:
        """Declare the act, or verify it is declared; its declarer holds it at the root, to hand on."""
        return HostAct.model_validate(
            self.session._request("POST", "/acts", json={"name": name, "reason": reason})
        )

    def list(self) -> list[HostAct]:
        return [HostAct.model_validate(row) for row in self.session._request("GET", "/acts")]


class PermissionTemplates:
    """Named sets of rights, given at a scope as plain grants (End user, Admin)."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def ensure(
        self,
        *,
        name: str,
        rights: dict[str, Literal["perform", "propose"]],
        reason: str,
    ) -> PermissionTemplate:
        """Define the template, or verify the one on file; other rights refuse."""
        return PermissionTemplate.model_validate(
            self.session._request(
                "POST",
                "/permission-templates",
                json={"name": name, "rights": rights, "reason": reason},
            )
        )

    def get(self, name: str) -> PermissionTemplate:
        return PermissionTemplate.model_validate(
            self.session._request("GET", f"/permission-templates/{name}")
        )

    def list(self) -> list[PermissionTemplate]:
        return [
            PermissionTemplate.model_validate(row)
            for row in self.session._request("GET", "/permission-templates")
        ]


def _optional_scope(value: ScopeLike | None, verb: str) -> str | None:
    """Coerce an optional scope parameter to its id before binding."""
    if value is None:
        return None
    return _scope_id(value, parameter=f"{verb} scope=")


def _bind_scope(bound: str | None, passed: str | None, *, verb: str) -> str:
    """Resolve one write's scope: explicit always, view-bound once, never silent.

    An unbound namespace REQUIRES scope=; a view-bound namespace REFUSES a
    repeated scope= (the view already carries it). Raised before any wire
    call — omission writes nothing.
    """
    if bound is not None:
        if passed is not None:
            raise TypeError(
                f"{verb} through at({bound!r}) already carries its scope; "
                "do not pass scope="
            )
        return bound
    if passed is None:
        raise TypeError(
            f"{verb} requires scope=; root is never a silent default — "
            "say scope=sp.ROOT to mean it"
        )
    return passed


class Instances:
    """Authenticated collection for creating and selecting Instances.

    Constructed unbound on a Session (every write says scope=) or bound by
    a ``session.at(scope)`` view (the view's scope rides every write).
    """

    def __init__(
        self,
        session: Session,
        *,
        scope: str | None = None,
    ) -> None:
        self.session = session
        self._scope = scope

    def _draft_for(
        self,
        *,
        using: str,
        values: Json | None,
        uses: Mapping[
            str,
            InstanceVersion | InstanceRef | VersionRef | InstanceHandle | None,
        ]
        | None,
        scope: str,
    ) -> tuple[Json, ScopeFold]:
        operation = self.session.runnables[using]
        fold = operation.overrides(scope=scope)
        _value, draft = mint_resolution(
            operation.space,
            runnable=operation.runnable.name,
            values=merge_fold(fold, values),
            bindings=_resolve_content_bindings(
                self.session,
                content_binding_declarations(operation.space),
                uses,
            ),
        )
        return draft.model_dump(mode="json"), fold

    def _birth_for(
        self,
        *,
        using: str | None,
        values: Json | None,
        uses: Mapping[
            str,
            InstanceVersion | InstanceRef | VersionRef | InstanceHandle | None,
        ]
        | None,
        content: Json | None,
        scope: str,
    ) -> tuple[Json | None, Json | None, list[str] | None]:
        if (using is None) == (content is None):
            raise TypeError(
                "instance birth requires exactly one of using= or content="
            )
        if content is not None:
            if values is not None:
                raise TypeError("values= is only valid with using=")
            if uses is not None:
                raise TypeError("uses= is only valid with using=")
            return None, content, None
        assert using is not None
        draft, fold = self._draft_for(
            using=using, values=values, uses=uses, scope=scope
        )
        return draft, None, fold.layers

    def create(
        self,
        *,
        kind: str,
        name: str,
        using: str | None = None,
        values: Json | None = None,
        uses: Mapping[
            str,
            InstanceVersion | InstanceRef | VersionRef | InstanceHandle | None,
        ]
        | None = None,
        content: Json | None = None,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> InstanceVersion:
        """Create an Instance — a Manifest (its v1 instance-version), always.

        Birth is a configure of the kind's space (ADR 0013), so it carries
        the SAME two coordinates ``configure`` does: ``values=`` chooses
        parameters and ``uses=`` binds the named content this instance is
        born against. The binding freezes to one exact instance-version in
        the birth Resolution, exactly as ``configure(uses=)`` does.

        Insufficient authority with a propose grant parks the write and
        raises ``sp.ApprovalRequired`` carrying the typed pending Decision;
        a return is always the applied instance-version Manifest.
        """
        scope = _bind_scope(
            self._scope,
            _optional_scope(scope, "instances.create"),
            verb="instances.create",
        )
        draft, content, folded_layers = self._birth_for(
            using=using, values=values, uses=uses, content=content, scope=scope
        )
        payload = self.session._request(
            "POST",
            "/instances",
            json={
                "name": name,
                "kind": kind,
                "resolution": draft,
                "content": content,
                "reason": reason,
                "scope": scope,
                "folded_layers": folded_layers,
            },
        )
        return Manifest.from_wire(payload).as_instance_version()

    def ensure(
        self,
        *,
        kind: str,
        name: str,
        content: Json,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> InstanceVersion:
        """Create-or-verify one content-backed Instance (ensure, ADR 0015).

        Absent creates it with exactly this content; present with the same
        current content in the same scope returns the existing current
        version; present-but-different raises ``sp.Conflict`` — advancing
        content stays the explicit ``publish()`` door, never an ensure. A
        lost birth race lands on the same verify. Content birth only:
        runnable-backed (``using=``) instances keep the explicit
        ``create()``.
        """
        bound = _bind_scope(
            self._scope,
            _optional_scope(scope, "instances.ensure"),
            verb="instances.ensure",
        )
        address = format_address(kind, name)

        def verified(handle: InstanceHandle) -> InstanceVersion:
            if handle.instance.scope_id != bound:
                raise Conflict(
                    f"instance is already registered in another scope: "
                    f"{kind}/{name} lives at {handle.instance.scope_id!r}, "
                    f"not {bound!r}"
                )
            if handle.content() != content:
                raise Conflict(
                    f"instance is already registered with different content: "
                    f"{kind}/{name}; advancing content is publish(), never "
                    "ensure()"
                )
            return handle.version

        try:
            handle = self.select(address)
        except NotFound:
            try:
                return self.create(
                    kind=kind, name=name, content=content, reason=reason, scope=bound
                )
            except Conflict as refusal:
                # Only a lost birth race leaves the instance selectable; any
                # other refusal (the kind is not registered, …) surfaces
                # itself, never a masking NotFound.
                try:
                    handle = self.select(address)
                except NotFound:
                    raise refusal from None
        return verified(handle)

    def propose(
        self,
        *,
        kind: str,
        name: str,
        using: str | None = None,
        values: Json | None = None,
        uses: Mapping[
            str,
            InstanceVersion | InstanceRef | VersionRef | InstanceHandle | None,
        ]
        | None = None,
        content: Json | None = None,
        reason: str,
        scope: ScopeLike | None = None,
    ) -> Decision:
        """Propose an Instance creation — parks a typed Decision, always.

        Intent-first: even an actor holding perform authority gets a pending
        Decision; nothing applies until ``decide()``. The proposal carries
        the same birth coordinates ``create()`` does, ``uses=`` included.
        """
        scope = _bind_scope(
            self._scope,
            _optional_scope(scope, "instances.propose"),
            verb="instances.propose",
        )
        draft, content, folded_layers = self._birth_for(
            using=using, values=values, uses=uses, content=content, scope=scope
        )
        payload = self.session._request(
            "POST",
            "/instances/proposals",
            json={
                "name": name,
                "kind": kind,
                "resolution": draft,
                "content": content,
                "reason": reason,
                "scope": scope,
                "folded_layers": folded_layers,
            },
        )
        return Decision.model_validate(payload)

    def list(
        self,
        *,
        kind: str | None = None,
        scope: ScopeLike | None = None,
        include_retired: bool = False,
    ) -> list[Instance]:
        """Sugar over query(RecordFilter) on the instance plane —
        filtered server-side; a view-bound namespace lists its own scope.

        Retired instances are off by default, never gone: ask for them with
        ``include_retired=True`` (the same field the raw filter carries)."""
        bound = (
            self._scope
            if scope is None
            else _scope_id(scope, parameter="instances.list scope=")
        )
        return [
            Instance.model_validate(payload)
            for payload in self.session._query_records(
                RecordFilter(
                    record="instance",
                    kind=kind,
                    scope=bound,
                    include_retired=include_retired,
                )
            )
        ]

    def select(
        self,
        address: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        *,
        at: str | None = None,
    ) -> InstanceHandle:
        params: dict[str, str] = {
            "address": _record_address(address, parameter="instances.select address")
        }
        if at is not None:
            params["at"] = at
        selection = InstanceSelection.model_validate(
            self.session._request("GET", "/instances/select", params=params)
        )
        return InstanceHandle(session=self.session, selection=selection)

    def retire(
        self,
        instance: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        *,
        reason: str,
    ) -> InstanceVersion:
        """Retire an Instance — the terminal Instance Version, always.

        The instance leaves ``list()``, takes no further versions, and its
        name is never reborn; the record and every pin survive, and
        ``select()`` still hands back the retired version (``status`` is
        ``"retired"``). There is no un-retire.
        """
        selection = self.select(instance)
        return Manifest.from_wire(
            self.session._request(
                "POST",
                "/instances/retire",
                json={
                    "selection": selection.write_pin.model_dump(mode="json"),
                    "reason": reason,
                },
            )
        ).as_instance_version()

    def alias(
        self,
        instance: str
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        *,
        alias: str,
        reason: str,
    ) -> Instance:
        """Give an Instance a second name — additive, and nothing moves.

        ``select("sp://kind/<alias>")`` answers with this instance from here
        on. A registered name always wins the lookup, so an alias never
        shadows one and an alias equal to a real name of that kind refuses
        (``sp.Conflict``); exact pins are Manifest ids and never went through
        a name at all, so they are untouched. There is no un-alias.
        """
        selection = self.select(instance)
        return Instance.model_validate(
            self.session._request(
                "POST",
                "/instances/aliases",
                json={
                    "address": selection.address,
                    "alias": alias,
                    "reason": reason,
                },
            )
        )

    def revise(
        self,
        instance: str
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | InstanceHandle,
        *,
        digest: str,
        reason: str,
    ) -> ContentRevision:
        """Attest one content digest against the instance's pinned version."""

        selection = self.select(instance)
        return Manifest.from_wire(
            self.session._request(
                "POST",
                "/instances/revisions",
                json={
                    "selection": selection.write_pin.model_dump(mode="json"),
                    "digest": digest,
                    "reason": reason,
                },
            )
        ).as_content_revision()

    @staticmethod
    def _exact_transfer_pin(
        value: str | InstanceVersion | InstanceHandle,
    ) -> str:
        if isinstance(value, InstanceHandle):
            return value.pin
        if isinstance(value, InstanceVersion):
            return value.id
        if isinstance(value, str):
            try:
                parsed = parse_address(value)
            except ValueError as error:
                raise TypeError(
                    "Residence transfer export requires exact Instance Version "
                    f"Manifest Pins; got {value!r}"
                ) from error
            if parsed.kind == "manifest" and parsed.selector is None:
                return format_address(parsed.kind, parsed.name)
        raise TypeError(
            "Residence transfer export requires InstanceVersion records, selected "
            "InstanceHandles, or exact 'sp://manifest/…' Pins"
        )

    def publish_together(
        self,
        changes: Sequence[tuple[str | InstanceVersion | InstanceHandle, Json]],
        *,
        reason: str,
    ) -> list[InstanceVersion]:
        """Several instances' next versions, each from the exact version it was
        edited at (its Pin), in one write: all of them, or none (ADR 0021).

        A layer is one of them like any instance, its content what
        ``content()`` reads (its space, unchanged, and its overrides). One Pin
        that has moved refuses the whole write with ``sp.StaleSubject`` naming
        it, and nothing is written.
        """
        return [
            Manifest.from_wire(row).as_instance_version()
            for row in self.session._request(
                "POST",
                "/instances/publications/together",
                json={
                    "items": [
                        {"pin": self._exact_transfer_pin(pin), "content": content}
                        for pin, content in changes
                    ],
                    "reason": reason,
                },
            )
        ]

    def export(
        self,
        pins: list[str | InstanceVersion | InstanceHandle],
    ) -> ResidenceTransfer:
        """Export exact document-payload Pins; mutable addresses never qualify."""
        return ResidenceTransfer.model_validate(
            self.session._request(
                "POST",
                "/instances/transfers/export",
                json={"pins": [self._exact_transfer_pin(pin) for pin in pins]},
            )
        )

    @staticmethod
    def _expected_parent_pin(
        value: str | InstanceVersion | InstanceHandle | None,
    ) -> str | None:
        if value is None:
            return None
        return Instances._exact_transfer_pin(value)

    def import_transfer(
        self,
        transfer: ResidenceTransfer,
        *,
        expected_parents: dict[
            str, str | InstanceVersion | InstanceHandle | None
        ],
        reason: str,
        scope: ScopeLike | None = None,
    ) -> ResidenceTransferReceipt:
        """Atomically birth or advance local Instances from an exact transfer."""
        scope = _bind_scope(
            self._scope,
            _optional_scope(scope, "instances.import_transfer"),
            verb="instances.import_transfer",
        )
        normalized: dict[str, str | None] = {}
        for address, parent in expected_parents.items():
            try:
                parsed = parse_address(address)
            except ValueError as error:
                raise TypeError(
                    "Residence transfer expected-parent keys must be mutable "
                    f"Instance addresses; got {address!r}"
                ) from error
            if parsed.selector is not None or parsed.kind == "manifest":
                raise TypeError(
                    "Residence transfer expected-parent keys must be mutable "
                    f"Instance addresses; got {address!r}"
                )
            normalized_address = format_address(parsed.kind, parsed.name)
            if normalized_address in normalized:
                raise TypeError(
                    "Residence transfer expected parents repeat Instance "
                    f"{normalized_address!r}"
                )
            normalized[normalized_address] = (
                self._expected_parent_pin(parent)
            )
        return ResidenceTransferReceipt.model_validate(
            self.session._request(
                "POST",
                "/instances/transfers/import",
                json={
                    "transfer": transfer.model_dump(mode="json"),
                    "scope": scope,
                    "expected_parents": normalized,
                    "reason": reason,
                },
            )
        )


class InstanceHandle:
    """One generic Instance selected at an immutable instance-version pin."""

    def __init__(
        self,
        *,
        session: Session,
        selection: InstanceSelection,
    ) -> None:
        self.session = session
        self.instance = selection.instance
        self.version = selection.version

    @property
    def address(self) -> str:
        return self.instance.address

    @property
    def ref(self) -> InstanceRef:
        return self.instance.ref

    def at(self, version: int) -> VersionRef:
        return self.instance.at(version)

    def at_tag(self, tag: str) -> VersionRef:
        return self.instance.at_tag(tag)

    @property
    def pin(self) -> str:
        return self.version.id

    @property
    def write_pin(self) -> InstanceWritePin:
        return InstanceWritePin(
            kind=self.instance.kind,
            name=self.instance.name,
            version=self.pin,
        )

    def current(self) -> InstanceVersion:
        return self.session.instances.select(self.address).version

    def history(self) -> list[InstanceVersion | ContentRevision]:
        return [
            Manifest.from_wire(row)
            for row in self.session._request(
                "GET",
                "/instances/history",
                params={"kind": self.instance.kind, "name": self.instance.name},
            )
        ]

    def content(self) -> Json:
        """Read the exact retained JSON selected by this immutable Pin."""
        return self.session._request(
            "GET", "/instances/content", params={"version": self.pin}
        )

    def publish(self, *, content: Json, reason: str) -> InstanceVersion:
        """Publish canonical JSON as the next version from this exact Pin."""
        payload = self.session._request(
            "POST",
            "/instances/publications",
            json={
                "selection": self.write_pin.model_dump(mode="json"),
                "content": content,
                "reason": reason,
            },
        )
        return Manifest.from_wire(payload).as_instance_version()

    def propose(self, *, content: Json, reason: str) -> Decision:
        """Park an exact next-version publication without advancing current."""
        return Decision.model_validate(
            self.session._request(
                "POST",
                "/instances/publication-proposals",
                json={
                    "selection": self.write_pin.model_dump(mode="json"),
                    "content": content,
                    "reason": reason,
                },
            )
        )

    @property
    def doors(self) -> Mapping[str, DoorPointer]:
        """The selected kind's discovery metadata; never an execution surface."""
        declaration = self.session.kind(self.instance.kind)
        return MappingProxyType(
            {
                name: DoorPointer(
                    runnable=runnable,
                    address=format_address("runnable", runnable),
                )
                for name, runnable in declaration.doors.items()
            }
        )

    def decide(
        self,
        decision: Decision | str,
        *,
        option: str,
        reason: str,
        edits: Json | None = None,
    ) -> Manifest:
        """Resolve a pending Decision against this handle's pinned version."""
        resolved = self.session._decide(
            decision, option=option, reason=reason, selection=self, edits=edits
        )
        if not isinstance(resolved, Manifest):
            raise Conflict("an instance selection cannot resolve an interrupt")
        return resolved

    def retire_case(self, golden_id: str, *, reason: str) -> Manifest:
        if self.instance.kind != "test-set":
            raise Conflict("case retirement requires a test-set selection")
        return Manifest.from_wire(
            self.session._request(
                "POST",
                f"/test-sets/{self.instance.name}/retire",
                json={
                    "golden_id": golden_id,
                    "reason": reason,
                    "selection": self.write_pin.model_dump(mode="json"),
                },
            )
        )


class Decisions:
    """Authenticated collection for the decision ledger's reads.

    ``list`` is sugar over server-side ``query(RecordFilter)`` — the same
    filter Studio widgets bind; every narrowing binds on the wire and the
    response arrives pre-filtered.
    """

    def __init__(self, session: Session) -> None:
        self.session = session

    def list(
        self,
        *,
        act: str | None = None,
        status: str | None = None,
        scope: ScopeLike | None = None,
        subject: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
    ) -> list[Decision]:
        return [
            Decision.model_validate(payload)
            for payload in self.session._query_records(
                RecordFilter(
                    record="decision",
                    act=act,
                    status=status,
                    scope=(
                        _scope_id(scope, parameter="decisions.list scope=")
                        if scope is not None
                        else None
                    ),
                    subject=subject,
                    created_after=created_after,
                    created_before=created_before,
                )
            )
        ]

    def get(self, decision_id: str) -> Decision:
        return self.session.decision(decision_id)


class Interrupts:
    """Execution-agnostic interrupts parked as ordinary Decisions."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def park(
        self,
        *,
        kind: str,
        prompt: str,
        options: list[str],
        payload: Json,
        response_key: str,
        scope: ScopeLike,
        reason: str,
        resume: Json | None = None,
        source: InterruptSource | None = None,
    ) -> Decision:
        """Park one question as a pending Decision at ``scope``.

        ``resume`` names a registered runnable an executor re-drives once it
        is decided. Leave it out for a question about the host's own act: the
        host performs that act after ``decide``, as the decision says.
        """
        return Decision.model_validate(
            self.session._request(
                "POST",
                "/interrupts",
                json={
                    "kind": kind,
                    "prompt": prompt,
                    "options": options,
                    "payload": payload,
                    "response_key": response_key,
                    "source": (source or InterruptSource()).model_dump(mode="json"),
                    "resume": resume,
                    "scope": _scope_id(scope, parameter="interrupts.park scope="),
                    "reason": reason,
                },
            )
        )

    def resumable(self, *, scope: ScopeLike) -> list[Decision]:
        """Read resolved interrupts whose recipes await an external executor."""
        return [
            decision
            for decision in self.session.decisions.list(
                act="runs.interrupt", status="resolved", scope=scope
            )
            if isinstance(decision.proposal, InterruptProposal)
            and decision.proposal.resume is not None
        ]


def _resolve_content_bindings(
    session: Session,
    declarations: tuple[ContentBindingDeclaration, ...],
    uses: Mapping[
        str,
        InstanceVersion | InstanceRef | VersionRef | InstanceHandle | None,
    ]
    | None,
) -> tuple[ResolvedContentBinding, ...]:
    """Validate binding vocabulary and freeze every ref to one version record."""

    def freeze(name: str, value: Any) -> InstanceVersion:
        if isinstance(value, InstanceHandle):
            address = value.version.address
        elif isinstance(value, (InstanceVersion, InstanceRef, VersionRef)):
            address = value.address
        else:
            raise TypeError(
                f"uses[{name!r}] expects an instance handle, ref, "
                f"or version snapshot; got {type(value).__name__}"
            )
        return session.instances.select(address).version

    return bound_content(declarations, uses, freeze)


ReleaseMaterialLike = str | InstanceVersion | VersionRef | InstanceHandle


class Releases:
    """Authenticated Release sealing over exact local Instance Version Pins."""

    def __init__(self, session: Session) -> None:
        self.session = session

    @staticmethod
    def _pin(value: ReleaseMaterialLike) -> str:
        if isinstance(value, InstanceVersion):
            return value.id
        if isinstance(value, InstanceHandle):
            return value.pin
        if isinstance(value, VersionRef):
            return value.address
        if isinstance(value, str):
            return value
        raise TypeError(
            "release materials require InstanceVersion records, selected "
            "InstanceHandles, VersionRefs, or exact Pin strings"
        )

    def seal(
        self,
        subject: str,
        materials: Mapping[str, ReleaseMaterialLike]
        | list[tuple[str, ReleaseMaterialLike]],
        evidence: Json,
        reason: str,
        scope: ScopeLike,
        builds: Sequence[Resolution | Configured | str] = (),
    ) -> Manifest:
        """Seal a dynamically named set of exact Instance Versions.

        A mapping is convenient for ordinary calls; the list-of-pairs shape
        preserves duplicate names so the Gate can refuse them explicitly.

        ``builds`` are the build records of what the release seals, one per
        runnable (``configure(scope=)`` of exactly this selection, trying no
        value): the release holds each, so every value its runnable read,
        defaults included, is sealed beside the layer versions. A rebuild of
        the release, and ``configure(release=)``, state those values, so a
        default moved by later code moves nothing and is named (``Moved``).
        """
        items = list(materials.items()) if isinstance(materials, Mapping) else materials
        named = [
            build if isinstance(build, str) else (build.resolution if isinstance(build, Configured) else build).id
            for build in builds
        ]
        return Manifest.from_wire(
            self.session._request(
                "POST",
                "/releases",
                json={
                    "subject": subject,
                    "materials": [
                        {"name": name, "pin": self._pin(pin)} for name, pin in items
                    ],
                    "evidence": evidence,
                    "reason": reason,
                    "scope": _scope_id(scope, parameter="releases.seal scope="),
                    **({"builds": named} if named else {}),
                },
            )
        )

    def list(self, *, scope: ScopeLike | None = None) -> list[Manifest]:
        """Sugar over query(RecordFilter): the release-role manifests.

        One hydrated round-trip — listing N sealed releases never costs N
        follow-up reads. ``scope=`` narrows to that scope's subtree.
        """
        return [
            Manifest.from_wire(payload)
            for payload in self.session._query_records(
                RecordFilter(
                    record="manifest",
                    role="release",
                    scope=(
                        None
                        if scope is None
                        else _scope_id(scope, parameter="releases.list scope=")
                    ),
                )
            )
        ]


def space_address(space: Callable[..., Any]) -> str:
    """Where the code keeps a space today: its ``module:qualname``."""
    return f"{space.__module__}:{space.__qualname__}"


def verify_space(
    record: Runnable,
    space: Callable[..., Any],
    *,
    ref: str | None,
    aliases: Collection[str],
) -> None:
    """Refuse a phone-book row registered for another space (ADR 0028).

    A row names ``space`` by ``ref`` (the logical name its Host gives it), by
    the address the code keeps it at today, or by one of ``aliases`` (the
    addresses earlier versions of the code registered it under).
    """
    address = space_address(space)
    if record.space_ref not in {ref or address, address, *aliases}:
        raise Conflict(
            f"runnable {record.name!r} is registered for a different space: "
            f"{record.space_ref!r}, not {ref or address!r}"
        )


class Runnables:
    """Authenticated collection for the runnable phone book."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self._bound: dict[str, Callable[..., Any]] = {}

    def _bind(self, record: Runnable, space: Callable[..., Any]) -> RegisteredRunnable:
        """The row's handle over ``space``, which later lookups by name reuse."""
        self._bound[record.name] = space
        return self.session._runnable_handle(record, space)

    def list(self) -> list[Runnable]:
        return [
            Runnable.model_validate(row)
            for row in self.session._request("GET", "/runnables")
        ]

    def _record(self, name: str) -> Runnable:
        """One phone-book row: GET /runnables/{name} — never a full fetch."""
        return Runnable.model_validate(
            self.session._request("GET", f"/runnables/{name}")
        )

    def __getitem__(self, name: str) -> RegisteredRunnable:
        """The phone-book lookup: ``session.runnables["routing"]``.

        One GET /runnables/{name}; the space is the one this session bound to
        the name (``register``, ``ensure``, ``Session.runnable``), else it
        imports from the registered address — an unimportable reference, or a
        logical name no space was bound to, refuses loudly.
        """
        record = self._record(name)
        if name in self._bound:
            return self.session._runnable_handle(record, self._bound[name])
        module_name, separator, qualname = record.space_ref.partition(":")
        if not separator:
            raise Conflict(
                f"runnable {name!r} is registered under a logical name, "
                f"{record.space_ref!r}, which says nothing of where its space is: "
                "open it with session.runnable(name, space=..., ref=...)"
            )
        if not module_name or not qualname or "<locals>" in qualname:
            raise Conflict(
                f"runnable {name!r} has an unimportable space reference: "
                f"{record.space_ref!r}"
            )
        space: Any = import_module(module_name)
        for part in qualname.split("."):
            space = getattr(space, part, None)
            if space is None:
                raise Conflict(
                    f"runnable {name!r} space is unavailable: {record.space_ref!r}"
                )
        if not callable(space):
            raise Conflict(
                f"runnable {name!r} space is not callable: {record.space_ref!r}"
            )
        return self.session._runnable_handle(record, space)

    def register(
        self,
        name: str,
        *,
        space: Callable[..., Any],
        scope: ScopeLike | None = None,
        ref: str | None = None,
    ) -> RegisteredRunnable:
        """Add a named runnable to the world's one runnable phone book.

        A runnable name is a registry entry, listable before it has ever
        run. The one registry lives at the root scope; registration without
        ``scope=`` is authorized there. Pass ``scope=`` to place the
        registration authority at a narrower scope. The row records ``ref``,
        the space's logical name, else the address the code keeps it at.
        """
        scope_id = (
            _scope_id(scope, parameter="runnables.register scope=")
            if scope is not None
            else None
        )
        if takes_host_arguments(space):
            # Content and the Host's required resources deliberately cannot be
            # fabricated at registration. Runtime ports become knowable when
            # configure() supplies the real ones (input_signature(), too).
            input_signature = {}
        else:
            _runtime, _draft, input_signature = describe_resolution(
                space, runnable=name, values=None
            )
        record = Runnable.model_validate(
            self.session._request(
                "POST",
                "/runnables",
                json={
                    "name": name,
                    "space_ref": ref or space_address(space),
                    "input_signature": input_signature,
                    "scope": scope_id if scope_id is not None else ROOT,
                },
            )
        )
        return self._bind(record, space)

    def ensure(
        self,
        name: str,
        *,
        space: Callable[..., Any],
        scope: ScopeLike | None = None,
        ref: str | None = None,
        aliases: Collection[str] = (),
    ) -> RegisteredRunnable:
        """Register-or-verify one phone-book entry (ensure, ADR 0015).

        Absent registers it; present and naming ``space`` (``verify_space``)
        returns the registered runnable bound to ``space``, its row as it was
        written; present-but-different raises ``sp.Conflict``. A lost
        registration race lands on the same verify.
        """
        try:
            record = self._record(name)
        except NotFound:
            try:
                return self.register(name, space=space, scope=scope, ref=ref)
            except Conflict as refusal:
                # Only a lost registration race leaves the name readable;
                # any other refusal surfaces itself, never a masking
                # NotFound.
                try:
                    record = self._record(name)
                except NotFound:
                    raise refusal from None
        verify_space(record, space, ref=ref, aliases=aliases)
        return self._bind(record, space)


def _material_name(name: str, held: Any) -> str | None:
    """A release build's content binding: the release's material of the name given (``configure(release=)``)."""
    if held is None or isinstance(held, str):
        return held
    raise TypeError(
        f"configure(release=) binds {name!r} to one of the release's materials by its name, not to {type(held).__name__}"
    )


class RegisteredRunnable:
    """A registered space: configure() is the one identity-minting moment."""

    def __init__(
        self, *, session: Session, record: Runnable, space: Callable[..., Any]
    ) -> None:
        self.session = session
        self.runnable = record
        self.space = space

    def overrides(self, *, scope: ScopeLike) -> ScopeFold:
        """What the layers on ``scope``'s path say for this runnable, and from
        which exact versions.

        Read root to ``scope``: ``values`` holds each field a layer overrides
        (a deeper layer wins), ``layers`` the exact layer versions in that
        order, and ``sources`` the version that supplied each field. These are
        the values ``configure(scope=…)`` builds with and records.
        """
        return ScopeFold.model_validate(
            self.session._request(
                "GET",
                "/scopes/fold",
                params={
                    "scope": _scope_id(scope, parameter="overrides scope="),
                    "space": self.runnable.name,
                },
            )
        )

    def release_fold(self, release: str | Manifest) -> ScopeFold:
        """What the layer versions a sealed release seals say for this runnable, folded root to the release's scope:
        the values ``configure(release=…)`` builds with and records, and ``sp.read(…).runnable(…).rebuild`` builds with
        and records nothing (ADR 0023). No current layer is read."""
        return ScopeFold.model_validate(
            self.session._request(
                "GET",
                "/releases/fold",
                params={
                    "release": release if isinstance(release, str) else release.id,
                    "space": self.runnable.name,
                },
            )
        )

    def configure(
        self,
        *,
        scope: ScopeLike | None = None,
        values: Json | None = None,
        uses: Mapping[
            str,
            InstanceVersion | InstanceRef | VersionRef | InstanceHandle | str | None,
        ]
        | None = None,
        resources: Mapping[str, Any] | None = None,
        trial: Json | None = None,
        release: str | Manifest | None = None,
        retirable: Collection[str] = (),
    ) -> Configured:
        """Apply the cascade and record the configuration — a Resolution.

        With ``scope=`` the cascade folds exactly here — deeper layers win
        per-field, caller values fill only fields no layer owns, and the
        minted record carries the exact folded layer versions as provenance.
        Serving never folds. Without ``scope=`` this is the documented
        scope-less mint: an anonymous resolution with no cascade coordinate.

        ``resources`` are the Host's live objects (model clients, lanes, an
        opened corpus), handed to the space's parameters by name. They reach
        the runtime and never the record: the Resolution, and its address,
        are the same whichever objects the Host built.

        ``trial`` maps parameter paths to values tried for this Resolution
        alone: each one wins over a layer's value or the space's default, and
        the Resolution marks it (``resolution.trial``), so a trial never reads
        back as a committed setting. Layers are unchanged.

        ``retirable`` names settings of a part that may be off: one the space does not reach is not submitted, while the
        Resolution keeps its scope, its layers and, in ``folded``, the value. A tried value is never skipped.

        The returned ``Configured`` carries the full Resolution manifest (no
        id-string refetch) and ``.runtime`` — the engine's OWN object. When
        the World holds a bridge and the engine emits OTel telemetry (a
        instrumentable runtime), it comes back carrying a tagged reporter:
        run it with any runner and the engine's own telemetry lands in the
        platform under ``sp.resolution``; failure is the trace's error
        status; sp keeps no run row. A silent engine's runtime comes back
        untouched — ``capture()`` is its explicit bracket (ADR 0007's two
        integration doors).
        """
        if release is not None:
            return self._configure_release(release, values=values, uses=uses, resources=resources, scope=scope, trial=trial,
                                           retirable=retirable)
        tried = dict(trial or {})
        both = sorted(set(tried) & set(flatten_values(values)))
        if both:
            raise TypeError(
                f"{both!r} are both stated in values= and tried in trial=; "
                "a value is one or the other"
            )
        resolved_uses = _resolve_content_bindings(
            self.session,
            content_binding_declarations(self.space),
            uses,
        )
        fold = None if scope is None else self.overrides(scope=scope)
        runtime, draft, _input_signature = describe_resolution(
            self.space,
            runnable=self.runnable.name,
            values=values if fold is None else merge_fold(fold, values),
            bindings=resolved_uses,
            resources=resources,
            trial=tried,
            retirable=retirable,
        )
        resolution = self.session._mint_resolution(
            draft.model_dump(mode="json"),
            scope=fold.scope if fold is not None else None,
            folded_layers=fold.layers if fold is not None else None,
        )
        acquire_pins = _content_run_pin_supplier(self.session, resolution)
        return Configured(
            bridge=self.session._world.bridge,
            runnable=self.runnable,
            resolution=resolution,
            runtime=_instrumented_runtime(
                runtime,
                bridge=self.session._world.bridge,
                resolution_id=resolution.id,
                acquire_pins=acquire_pins,
            ),
            acquire_pins=acquire_pins,
        )

    def _configure_release(
        self,
        release: str | Manifest,
        *,
        values: Json | None,
        uses: Mapping[str, Any] | None,
        resources: Mapping[str, Any] | None,
        scope: ScopeLike | None,
        trial: Json | None,
        retirable: Collection[str],
    ) -> Configured:
        """``configure(release=…)``: the build a sealed release holds, recorded. Its fold is the release's own
        (``release_fold``), so no layer moved, made or pinned since the seal moves it, and the Resolution minted is the
        build record of that selection (its scope the release's, its folded layers the ones the release seals): what a
        check of exactly the release names, and replays. ``uses`` binds each content name to the release's material
        of the name given, as a rebuild does; ``values`` fill only fields no sealed layer owns. It takes no ``scope=``
        (the release's is the scope) and no ``trial=`` (a trial is never a release).

        When the release seals this runnable's build, every value that build recorded is stated, as a rebuild states
        it, and the record names what moved since (``Resolution.moved``): the check after a code deploy."""
        if scope is not None or trial:
            raise TypeError("configure(release=) builds exactly what the release seals: it takes no scope= or trial=")
        sealed = self.session.resolve(release if isinstance(release, str) else release.id)
        fold = self.release_fold(sealed.id)
        named = {name: _material_name(name, held) for name, held in (uses or {}).items()}
        built = sealed_build(sealed, self.runnable.name)
        runtime, draft, _moved = rebuild_release(
            self.space,
            sealed,
            fold,
            runnable=self.runnable.name,
            values=values,
            bindings=sealed_content(self.space, sealed, named, resolve=self.session.resolve),
            resources=resources,
            built=None if built is None else self.session.resolve(built).as_resolution(),
            retirable=retirable,
        )
        resolution = self.session._mint_resolution(
            draft.model_dump(mode="json"), folded_layers=fold.layers, release=sealed.id
        )
        acquire_pins = _content_run_pin_supplier(self.session, resolution)
        return Configured(
            bridge=self.session._world.bridge,
            runnable=self.runnable,
            resolution=resolution,
            runtime=_instrumented_runtime(
                runtime,
                bridge=self.session._world.bridge,
                resolution_id=resolution.id,
                acquire_pins=acquire_pins,
            ),
            acquire_pins=acquire_pins,
        )

    def explore(
        self,
        instance: InstanceHandle
        | Instance
        | InstanceVersion
        | InstanceRef
        | VersionRef
        | str,
        *,
        values: Json | None = None,
        reachable: Mapping[str, list[Any]] | None = None,
        resources: Mapping[str, Any] | None = None,
    ) -> Exploration:
        """Describe this space against ONE instance's live content — a Host
        Command, run in the Host process (ADR 0009's package boundary).
        ``resources`` are the Host's live objects, as ``configure`` takes them.

        Exploration mints nothing. It instantiates the registered space the
        same way ``configure`` does — in the caller's own process, against the
        content THIS instance is bound to — and reports every reached
        parameter with its full declared vocabulary and bounds. The Gate never
        instantiates a space; it serves the records this reads.

        Content is the first coordinate: the binding comes from the instance's
        birth Resolution, taken at the bound instance's CURRENT version.
        Current, not the birth-pinned version, because exploration answers
        "what can this instance be configured to do NOW": serving follows the
        same Track, so exploring the pinned birth version would offer options
        a run could not reach. A required binding the birth Resolution does
        not carry refuses with the SAME ``TypeError`` ``configure(uses=)``
        raises for it.

        ``values`` pins choices during the exploration (explore-with-pins):
        the reached parameter set derives along the branches those values
        select, so flipping a branch value re-derives the dependent set.

        ``reachable`` is the HOST's own knowledge, passed in: {path -> the
        subset that instance's live state can actually reach}. sp never
        computes it — which indexes exist today is the product's fact, not a
        manifest's — so a parameter the host says nothing about reports
        ``reachable=None`` and renders unrestricted, and one it gates reports
        the subset so absent options render disabled, never missing.
        """
        # An already-selected handle is the selection: the Host that computed
        # ``reachable`` for this instance never pays for a second lookup.
        selected = (
            instance
            if isinstance(instance, InstanceHandle)
            else self.session.instances.select(instance)
        )
        reachable_by_path = dict(reachable or {})
        parameters: list[ExploredParameter] = []
        for event in instantiate_reached_parameters(
            self.space,
            values=values,
            bindings=self._bound_content(selected),
            resources=resources,
        ):
            path = str(event["path"])
            options = event.get("options")
            reachable_options = reachable_by_path.get(path)
            parameters.append(
                ExploredParameter(
                    path=path,
                    kind=str(event["kind"]),
                    default=event.get("default_value"),
                    options=list(options) if options is not None else None,
                    reachable=(
                        list(reachable_options)
                        if reachable_options is not None
                        else None
                    ),
                    minimum=event.get("minimum"),
                    maximum=event.get("maximum"),
                    metadata=event.get("metadata"),
                )
            )
        return Exploration(
            runnable=self.runnable.name,
            instance=f"{selected.instance.kind}/{selected.instance.name}",
            version=selected.pin,
            parameters=parameters,
        )

    def _bound_content(
        self, selected: InstanceHandle
    ) -> tuple[ResolvedContentBinding, ...]:
        """The content ONE instance is bound to, at each bound instance's
        CURRENT version — the exploration coordinate.

        A runnable-backed birth records the Resolution itself as the birth
        manifest; a content birth records the instance version, which names
        its resolution (when it has one) on a birth-resolution edge. Either
        way the ``uses`` of that Resolution names the bound instances, and
        every name is then re-selected as an ``InstanceRef`` so the freeze
        lands on the version a run would use today.
        """
        declarations = content_binding_declarations(self.space)
        if not declarations:
            return ()
        birth: Manifest | None = self.session.resolve(
            selected.instance.birth_manifest
        )
        if birth is not None and birth.role != "resolution":
            named = next(
                (
                    edge.target
                    for edge in birth.provenance
                    if edge.relation == "birth-resolution"
                ),
                None,
            )
            birth = None if named is None else self.session.resolve(named)
        bound: dict[str, str | None] = (
            {}
            if birth is None or birth.role != "resolution"
            else birth.as_resolution().uses
        )
        uses: dict[str, InstanceRef | None] = {}
        for declaration in declarations:
            pin = bound.get(declaration.name)
            uses[declaration.name] = (
                None
                if pin is None
                else self.session.resolve(str(pin)).as_instance_version().ref
            )
        return _resolve_content_bindings(self.session, declarations, uses)

    def replay(
        self,
        saved_resolution: str | Manifest,
        *,
        resources: Mapping[str, Any] | None = None,
    ) -> Configured:
        """Reconstruct the runtime for one exact recorded Resolution without writing.

        A live Host needs the runtime selected by an already-applied deployment
        Decision. Replaying states every recorded value (no layer is read), so a
        layer moved since cannot move the runtime; it verifies the space's code,
        parameters and content bindings against the record (``ReplayRefused``
        names what moved), then instruments the runtime with the saved
        Resolution id. It never mints another Resolution. ``resources`` are the
        Host's live objects, as ``configure`` takes them.
        """
        saved = recorded_resolution(self.session.resolve(saved_resolution), self.runnable.name)
        runtime = replay_resolution(
            self.space, saved, resolve=self.session.resolve, resources=resources
        )
        acquire_pins = _content_run_pin_supplier(self.session, saved)
        return Configured(
            bridge=self.session._world.bridge,
            runnable=self.runnable,
            resolution=saved,
            runtime=_instrumented_runtime(
                runtime,
                bridge=self.session._world.bridge,
                resolution_id=saved.id,
                acquire_pins=acquire_pins,
            ),
            acquire_pins=acquire_pins,
        )

    def compat_report(
        self,
        saved_resolution: str | Manifest,
        *,
        resources: Mapping[str, Any] | None = None,
    ) -> CompatReport:
        """Resolve one saved resolution against this runnable's current space."""
        saved = recorded_resolution(self.session.resolve(saved_resolution), self.runnable.name)
        saved_bindings = tuple(
            ResolvedContentBinding(
                name=binding.name,
                snapshot=(
                    None
                    if binding.instance_version is None
                    else self.session.resolve(
                        binding.instance_version
                    ).as_instance_version()
                ),
                source=binding.source,
            )
            for binding in saved.bindings
        )
        _runtime, current = mint_resolution(
            self.space,
            runnable=self.runnable.name,
            values=None,
            bindings=saved_bindings,
            resources=resources,
        )
        current_by_path = {item.path: item for item in current.parameters}
        verdicts: list[CompatVerdict] = []
        for old in saved.parameters:
            now = current_by_path.get(old.path)
            if now is None:
                verdicts.append(
                    CompatVerdict(
                        key=old.path,
                        status="issue",
                        reason="parameter retired",
                        hint="choose a current parameter",
                    )
                )
            elif now.options is not None and old.selected not in now.options:
                verdicts.append(
                    CompatVerdict(
                        key=old.path,
                        status="issue",
                        reason=f"saved value {old.selected!r} is no longer offered",
                        hint=f"choose one of {now.options!r}",
                    )
                )
            else:
                verdicts.append(CompatVerdict(key=old.path, status="applies"))
        return CompatReport(
            savedFp=saved.effective_fingerprint,
            currentFp=current.effective_fingerprint,
            verdicts=verdicts,
        )

    def input_signature(
        self,
        *,
        values: Json | None = None,
        uses: Mapping[
            str,
            InstanceVersion | InstanceRef | VersionRef | InstanceHandle | None,
        ]
        | None = None,
        resources: Mapping[str, Any] | None = None,
    ) -> dict[str, str]:
        resolved_uses = _resolve_content_bindings(
            self.session,
            content_binding_declarations(self.space),
            uses,
        )
        _configured, _draft, input_signature = describe_resolution(
            self.space,
            runnable=self.runnable.name,
            values=values,
            bindings=resolved_uses,
            resources=resources,
        )
        return input_signature


def _content_run_pin_supplier(
    session: Session, resolution: Resolution
) -> Callable[[], RunPins]:
    instance_versions = [
        binding.instance_version
        for binding in resolution.bindings
        if binding.instance_version is not None
    ]

    def acquire() -> RunPins:
        if not instance_versions:
            return RunPins()
        snapshot = session._content_revision_snapshot(instance_versions)
        return RunPins(
            content=tuple(instance_versions),
            revisions=tuple(
                head.revision if head.revision is not None else "none"
                for head in snapshot.heads
            ),
        )

    return acquire


def _instrumented_runtime(
    runtime: Any,
    *,
    bridge: PhoenixBridge | None,
    resolution_id: str,
    acquire_pins: Callable[[], RunPins] | None = None,
) -> Any:
    """Hand back the engine's own runtime, carrying the tagged reporter.

    Instrumentation exists exactly when there is somewhere for telemetry to
    land (a World-bound bridge) and an engine that can carry the reporter (a
    supported engine runtime). Everything else comes back untouched — a silent
    engine's door is the explicit ``capture()`` bracket.
    """
    if bridge is None:
        return runtime
    if not callable(getattr(runtime, "with_processors", None)):
        return runtime
    pins = RunPins(resolution=resolution_id)
    return engine_adapter().instrument(
        runtime,
        pins,
        bridge.tracer_provider,
        acquire_pins=acquire_pins,
        enrich_openinference=getattr(bridge, "enrich_openinference", False),
    )


class Configured:
    """One configure() outcome: the Resolution plus the runnable runtime.

    ``resolution`` is the full minted Manifest (config role); ``runtime`` is
    the engine's own object — sp wraps nothing and never brackets execution.
    ``capture()`` is the one sanctioned bracket, for silent engines only;
    ``bridge`` is where its trace lands (none for a Reading's replay).
    """

    def __init__(
        self,
        *,
        bridge: PhoenixBridge | None,
        runnable: Runnable,
        resolution: Resolution,
        runtime: Any,
        acquire_pins: Callable[[], RunPins] = RunPins,
    ) -> None:
        self.bridge = bridge
        self.runnable = runnable
        self.resolution = resolution
        self.runtime = runtime
        self._acquire_pins = acquire_pins

    def __repr__(self) -> str:
        return (
            f"Configured(runnable={self.runnable.name!r}, "
            f"resolution={self.resolution.id!r})"
        )

    @contextmanager
    def capture(
        self,
        *,
        inputs: Json,
        reason: str,
        retry_of: CapturedRun | None = None,
    ) -> Iterator[CapturedRun]:
        """The explicit bracket for engines that emit no telemetry.

        Manufactures the trace the engine cannot: a root span stamped with
        this configuration's pins and the mandatory ``reason=``. Exactly one
        terminal transition per run — ``run.complete(result)`` on success, or
        the exception (error-status trace); exiting without either refuses.
        A retry is its own trace, linked to the failed run it retries. Not
        the teaching path: an OTel-emitting engine needs no bracket at all.
        """
        bridge = self.bridge
        if bridge is None:
            raise SpError(
                "capture needs a platform to hold the trace: bind a bridge "
                "at sp.connect(url, bridge=…)"
            )
        links: list[Link] | None = None
        if retry_of is not None:
            links = [
                Link(
                    retry_of._root_context,
                    attributes={"sp.lineage.relationship": "retry"},
                )
            ]
        run_pins = self._acquire_pins()
        content = list(run_pins.content)
        revisions = list(run_pins.revisions)
        span = bridge.start_span(
            f"{self.runnable.name}.run",
            resolution=self.resolution.id,
            content=content,
            revisions=revisions,
            inputs=inputs,
            reason=reason,
            links=links,
        )
        run = CapturedRun(
            configured=self,
            bridge=bridge,
            span=span,
            inputs=inputs,
            content=content,
            revisions=revisions,
        )
        try:
            # use_span records the exception and sets ERROR status; ending
            # stays ours so every exit path ends the root span exactly once.
            with use_span(span, end_on_exit=False):
                yield run
        except BaseException:
            run._closed = True
            span.end()
            bridge.flush()
            raise
        run._closed = True
        if run._completed:
            span.set_status(Status(StatusCode.OK))
            span.end()
            bridge.flush()
            return
        span.set_status(
            Status(
                StatusCode.ERROR,
                "capture exited without a terminal transition",
            )
        )
        span.end()
        bridge.flush()
        raise RuntimeError(
            f"capture of {self.runnable.name!r} exited without a terminal "
            "transition: call run.complete(result) or let the failure raise"
        )


@dataclass(frozen=True)
class Rebuilt:
    """One runnable built as a sealed release holds it, with nothing minted
    (``sp.read(where).runnable(name, space=).rebuild``).

    ``release`` is what was built, the name an answer carries; ``fold`` the
    layer versions it seals for this runnable and what each says. The rest is
    what a build record of the same selection on this code holds, by a
    Resolution's names: ``parameters``, ``folded``, ``uses``, ``code_digest``
    and ``effective_fingerprint``. ``runtime`` is the engine's own object,
    holding the Host's resources.

    ``moved`` is what moved between the build the release seals for this
    runnable and this one (``Moved``): each setting new to this code, each
    default it moved (the sealed value kept) and each one it no longer reads;
    None when the release seals no build of it.
    """

    runnable: Runnable
    release: Manifest
    fold: ScopeFold
    draft: ResolutionDraft
    runtime: Any
    moved: Moved | None = None

    @property
    def layers(self) -> list[str]:
        """The exact layer versions folded, root first."""
        return list(self.fold.layers)

    @property
    def folded(self) -> Json:
        return self.fold.folded

    @property
    def parameters(self) -> list[ResolutionParameter]:
        return list(self.draft.parameters)

    @property
    def uses(self) -> dict[str, str | None]:
        return {binding.name: binding.instance_version for binding in self.draft.bindings}

    @property
    def code_digest(self) -> str:
        return self.draft.code_digest

    @property
    def effective_fingerprint(self) -> str:
        return self.draft.effective_fingerprint


class CapturedRun:
    """The handle a capture bracket yields; a Run is a trace, never a row."""

    def __init__(
        self,
        *,
        configured: Configured,
        bridge: PhoenixBridge,
        span: Span,
        inputs: Json,
        content: list[str],
        revisions: list[str],
    ) -> None:
        self._configured = configured
        self._bridge = bridge
        self._span = span
        self._root_context = span.get_span_context()
        self._completed = False
        self._closed = False
        self.inputs = inputs
        self.content = content
        self.revisions = revisions
        self.resolution = configured.resolution.id
        self.trace_id = format(self._root_context.trace_id, "032x")
        self.result: Json | None = None

    def complete(self, result: Json) -> None:
        """Record the run's result — the one successful terminal transition."""
        if self._closed:
            raise RuntimeError(
                "this capture bracket already closed; a run has exactly one "
                "terminal transition"
            )
        if self._completed:
            raise RuntimeError(
                "run already completed; a run has exactly one terminal transition"
            )
        name = self._configured.runnable.name
        result_span = self._bridge.start_span(
            f"{name}.result",
            resolution=self.resolution,
            content=self.content,
            revisions=self.revisions,
            inputs=self.inputs,
        )
        result_span.set_attribute("output.mime_type", "application/json")
        result_span.set_attribute("output.value", json.dumps(result, sort_keys=True))
        result_span.end()
        self.result = result
        self._completed = True

    def __repr__(self) -> str:
        return (
            f"CapturedRun(trace_id={self.trace_id!r}, resolution={self.resolution!r})"
        )
