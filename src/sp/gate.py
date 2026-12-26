"""Authenticated HTTP Gate over the generic Superposition record plane."""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import secrets
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, TypeVar
from urllib.parse import unquote, urlencode, urlsplit

import anyio
import uvicorn
from anyio import to_thread
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request as FastAPIRequest,
    Response,
)
from fastapi.responses import JSONResponse, RedirectResponse
from joserfc import jwt as joserfc_jwt
from joserfc.errors import JoseError
from joserfc.jwk import OctKey
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from starlette.routing import Match

from sp.address import parse_address
from sp.api import ActorCreated, Credential as ClientCredential
from sp.authz import PolicyDecisionPoint
from sp.records import (
    Actor,
    ChainVerification,
    ContentRevision,
    ContentRevisionSnapshot,
    Decision,
    Edge as SpEdge,
    Grant,
    ImpactReport,
    Instance,
    InstanceSelection,
    InstanceWritePin,
    InterruptProposal,
    InterruptSource,
    Json,
    KindManifest,
    LiveDeployment,
    Manifest,
    PendingWorkItem,
    Holder,
    HostAct,
    PermissionTemplate,
    Policy,
    QuestionProposal,
    QueryResult,
    RecordFilter,
    ResidenceTransfer,
    ResidenceTransferReceipt,
    ScopeTransfer,
    ScopeTransferReceipt,
    ResolutionDraft,
    Runnable,
    Scope,
    ScopeFold,
    TestSetVersion,
    Trace,
    Verdict,
)
from sp.store import GateRefusal, GateStore, IssuedActor, initialize
from sp.store._s3 import S3Records, StoreMoved, records_for

if TYPE_CHECKING:
    from sp.bridge import PhoenixBridge


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _refuse_null_pin(value: str | None) -> str:
    if value is None:
        raise ValueError(
            "null pins nothing: leave the field out for an unbound write, or "
            "send the exact version"
        )
    return value


OptionalPin = Annotated[str | None, AfterValidator(_refuse_null_pin)]


class RegisterActorRequest(Request):
    name: str
    kind: Literal["human", "agent"]
    role: str
    reason: str


class MintActorRequest(Request):
    name: str
    kind: Literal["human", "agent"]
    grants: list[Grant]
    expires_at: str | None = None
    reason: str


class GrantActorRequest(Request):
    grants: list[Grant] = Field(min_length=1)
    reason: str


class RevokeGrantsRequest(Request):
    grants: list[Grant] = Field(min_length=1)
    reason: str


class EnsureActRequest(Request):
    name: str
    reason: str


class EnsurePermissionTemplateRequest(Request):
    name: str
    rights: dict[str, Literal["perform", "propose"]]
    reason: str


class RenewKeyRequest(Request):
    reason: str


class RevokeActorRequest(Request):
    reason: str


class RegisterRunnableRequest(Request):
    name: str
    space_ref: str
    input_signature: dict[str, str]
    # P5: scope is said, never defaulted — root arrives only as an explicit
    # "sp://scope/root" the client spelled out (sp.ROOT).
    scope: str


class CreateScopeRequest(Request):
    parent: str
    path: str
    reason: str


class RenameScopeRequest(Request):
    scope: str
    path: str
    reason: str


class RetireScopeRequest(Request):
    scope: str
    reason: str


class SetPolicyRequest(Request):
    act: str
    scope: str
    four_eyes: bool
    reason: str


class MoveTagRequest(Request):
    address: str
    tag: str
    reason: str


class TemplateScopeRequest(Request):
    scope: str
    reason: str


class InstantiateTemplateRequest(Request):
    template: str
    parent: str
    path: str
    reason: str


class MintResolutionRequest(Request):
    draft: ResolutionDraft
    scope: str | None = None
    folded_layers: list[str] | None = None
    #: The sealed release this is the build of (``configure(release=)``): its fold, not the scope's current one.
    release: str | None = None


class ReleaseMaterialRequest(Request):
    name: str
    pin: str


class SealReleaseRequest(Request):
    subject: str
    materials: list[ReleaseMaterialRequest]
    evidence: Json
    reason: str
    scope: str
    #: Build records of what the release seals, one per runnable: every value each recorded is sealed with it.
    builds: list[str] = Field(default_factory=list)


class ProposeDeploymentRequest(Request):
    """``expected_current`` left out is unbound; an explicit null is a 422
    (2026-12-26, narrowing ADR 0014). ``expected_absent`` pins nothing live."""

    name: str
    # `None` proposes taking the deployment OFF — absence is a set-live
    # target, never a retire verb (ADR 0002, ADR 0014).
    release: str | None
    evidence: list[str]
    reason: str
    expected_current: OptionalPin = None
    expected_absent: bool = False
    # Where the deployment lives; left out, its own scope (the root for a
    # name never proposed).
    scope: str | None = None


class CreateLayerRequest(Request):
    name: str
    scope: str
    space: str
    overrides: dict[str, Any]
    reason: str


class SetLayerRequest(Request):
    """``expected`` left out is unbound; an explicit null is a 422 (2026-12-26)."""

    scope: str
    space: str
    overrides: dict[str, Any]
    reason: str
    expected: OptionalPin = None


class SeedLayerRequest(Request):
    source: str
    name: str
    scope: str
    reason: str


class CreateEdgeRequest(Request):
    scope: str
    target: str
    mode: Literal["track", "pin"]
    reason: str


class RepointEdgeRequest(Request):
    # No mode: the selector's shape chooses (@vN pins, @tag tracks) — P9.
    scope: str
    target: str
    reason: str


class PromoteRequest(Request):
    scope: str
    space: str
    field: str
    reason: str


class ActorAliasRequest(Request):
    alias: str
    reason: str


class ApplyDecisionRequest(Request):
    option: str
    reason: str
    selection: InstanceWritePin | None = None
    edits: dict[str, str] | None = None
    answer: dict[str, Any] | None = None


class ParkInterruptRequest(Request):
    kind: str
    prompt: str
    options: list[str]
    payload: dict[str, Any]
    response_key: str
    source: InterruptSource | None = None
    resume: dict[str, Any] | None = None
    scope: str
    reason: str


class DecideQuestionRequest(Request):
    about: str
    prompt: str
    options: list[str] | None
    answer_name: str
    provenance: str
    option: str
    reason: str
    answer: dict[str, Any] | None = None


class CreateInstanceRequest(Request):
    name: str
    kind: str
    resolution: ResolutionDraft | None = None
    content: Json | None = None
    reason: str
    # P5: scope is said, never defaulted (see RegisterRunnableRequest).
    scope: str
    folded_layers: list[str] | None = None

    @model_validator(mode="after")
    def require_one_birth_shape(self) -> CreateInstanceRequest:
        if (self.resolution is None) == (self.content is None):
            raise ValueError(
                "instance birth requires exactly one of resolution or content"
            )
        if self.content is not None and self.folded_layers is not None:
            raise ValueError("folded_layers is only valid with resolution")
        return self


class ReviseInstanceRequest(Request):
    selection: InstanceWritePin
    digest: str
    reason: str


class PublishInstanceRequest(Request):
    selection: InstanceWritePin
    content: Json
    reason: str


class PublishTogetherItem(Request):
    pin: str
    content: Json


class PublishTogetherRequest(Request):
    items: list[PublishTogetherItem]
    reason: str


class RetireInstanceRequest(Request):
    selection: InstanceWritePin
    reason: str


class AliasInstanceRequest(Request):
    address: str
    alias: str
    reason: str


class ExportResidenceTransferRequest(Request):
    pins: list[str]


class ImportResidenceTransferRequest(Request):
    transfer: ResidenceTransfer
    scope: str
    expected_parents: dict[str, str | None]
    reason: str


class ImportScopeTransferRequest(Request):
    transfer: ScopeTransfer
    under: str
    names: dict[str, str] = {}
    reason: str


class FileVerdictRequest(Request):
    trace_id: str
    correct: bool
    unsafe_omission: bool
    note: str


class ProposeGoldenRequest(Request):
    source_trace_id: str
    expected_answer: str
    reason: str


class RecallRequest(Request):
    reason: str


class RetireGoldenRequest(Request):
    golden_id: str
    reason: str
    selection: InstanceWritePin


class QueryRequest(RecordFilter):
    """P10 wire shape: THE read primitive's request — the RecordFilter body
    plus keyset pagination (cursor over (created_at, id), never an offset)
    and `include_records` hydration so list verbs are sugar over query()."""

    cursor: str | None = None
    limit: int | None = None
    include_records: bool = False


def init_gate(
    data_dir: str | Path | S3Records,
    *,
    operator: str,
    credential_env: str | None = None,
) -> ActorCreated:
    """Initialize a gate world; the receipt carries the operator's credential.

    The receipt is non-serializable and delivered exactly once — the store
    keeps only the key's hash, and no key file is ever written server-side.
    A named environment variable may supply a pre-provisioned credential for
    declarative deployments; the variable's value is never included in an
    error or output.
    """
    operator_credential = _operator_credential_from_env(credential_env)
    issued = initialize(
        data_dir,
        operator=operator,
        operator_credential=operator_credential,
    )
    return ActorCreated(
        actor=issued.actor, credential=ClientCredential(issued.key)
    )


def _operator_credential_from_env(name: str | None) -> str | None:
    if name is None:
        return None
    try:
        return os.environ[name]
    except KeyError:
        raise ValueError(
            f"operator credential environment variable {name!r} is not set"
        ) from None


# --------------------------------------------------------------------------
# Browser sessions (U5): `gate login` one-time link -> HttpOnly signed cookie.
# The cookie references an existing actor — there is no second identity store
# — and a raw actor key never enters the browser. Localhost posture (G14-3):
# a long sliding TTL, re-issued on every session-authenticated request.
# --------------------------------------------------------------------------

SESSION_COOKIE = "sp_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600
LOGIN_LINK_TTL_SECONDS = 15 * 60


def _session_key(data_dir: Path) -> OctKey:
    """The cookie-signing secret, minted once per gate world, never served."""
    path = data_dir / "session_secret"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
        path.chmod(0o600)
    return OctKey.import_key(path.read_text(encoding="utf-8").strip())


def mint_login_link(data_dir: str | Path | S3Records, *, actor_id: str) -> str:
    """Mint a one-time login nonce; the pending-link file IS the one-time store.

    Consuming the link deletes the file, so a nonce works exactly once even
    across gate restarts — no table, no second identity store. On S3 records
    the link is an object there, so any of their servers can redeem it, once.
    """
    nonce = secrets.token_urlsafe(32)
    link = json.dumps(
        {"actor_id": actor_id, "expires_at": time.time() + LOGIN_LINK_TTL_SECONDS}
    ).encode("utf-8")
    records = records_for(data_dir)
    if records is not None:
        records.put_login_link(nonce, link)
        return nonce
    links = Path(data_dir) / "login_links"
    links.mkdir(parents=True, exist_ok=True)
    path = links / nonce
    path.write_bytes(link)
    path.chmod(0o600)
    return nonce


def _take_login_file(data_dir: Path, nonce: str) -> bytes | None:
    path = data_dir / "login_links" / nonce
    claimed = path.with_name(f".{path.name}.{secrets.token_urlsafe(8)}.consumed")
    try:
        # Rename is the single-use boundary: only one concurrent redeemer can
        # move this path. Reading before deletion lets two requests both win.
        path.rename(claimed)
    except FileNotFoundError:
        return None
    try:
        return claimed.read_bytes()
    finally:
        claimed.unlink(missing_ok=True)


def _consume_login_link(data_dir: Path | S3Records, nonce: str) -> str:
    """Atomically claim a nonce, then refuse reuse and expiry."""
    if not nonce or "/" in nonce or nonce in {".", ".."}:
        raise GateRefusal("login link is invalid or already used")
    records = records_for(data_dir)
    link = (
        _take_login_file(data_dir, nonce)
        if records is None
        else records.take_login_link(nonce)
    )
    if link is None:
        raise GateRefusal("login link is invalid or already used")
    try:
        payload = json.loads(link)
        actor_id = str(payload["actor_id"])
        expires_at = float(payload["expires_at"])
    except (KeyError, TypeError, ValueError):
        raise GateRefusal("login link is invalid or already used") from None
    if time.time() > expires_at:
        raise GateRefusal("login link has expired; mint a new one with `gate login`")
    return actor_id


def _relative_next_path(candidate: str) -> str:
    """Accept a same-origin absolute path, never a network-path redirect."""
    decoded = unquote(candidate)
    parsed = urlsplit(decoded)
    if (
        parsed.scheme
        or parsed.netloc
        or not decoded.startswith("/")
        or decoded.startswith("//")
        or "\\" in decoded
        or any(character.isspace() for character in decoded)
    ):
        return "/"
    return candidate


def _translate(
    *,
    conflict: tuple[type[Exception], ...] = (),
    missing: tuple[type[Exception], ...] = (),
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """THE route helper (T10): one auth + error-translation seam for routes.

    Authentication stays the shared dependency chain declared in each
    route's signature (``acting_credential`` -> ``acting_actor`` /
    ``governs``); this decorator owns the other mechanical half — the
    store-refusal translation every route body repeated by hand:

    - exceptions in ``missing``  -> 404
    - exceptions in ``conflict`` -> 409
    - GateRefusal always passes through to the app-level 403 handler
      UNLESS named in ``conflict`` explicitly (``/resolve`` and ``/live``
      render it as 409). Naming ``RuntimeError`` in ``conflict`` does NOT
      opt GateRefusal in — the verdict/golden routes re-raise it while
      translating their (ValueError, RuntimeError, TimeoutError) kin.
    """

    def wrap(handler: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(handler)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                return handler(*args, **kwargs)
            except GateRefusal as error:
                if GateRefusal in conflict:
                    raise HTTPException(
                        status_code=409, detail=str(error)
                    ) from error
                raise
            except missing as error:
                raise HTTPException(status_code=404, detail=str(error)) from error
            except conflict as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

        return wrapped

    return wrap


# --------------------------------------------------------------------------
# Idempotency (P14): every mutating request carries an actor-scoped
# Idempotency-Key bound to the request's canonical hash. The middleware is
# the ONE transport seam: it claims (actor, key) in the store's replay
# ledger before routing — so before any authorization evaluation — and
# stores the final response bytes for byte-identical re-delivery. Coverage
# is FAIL-CLOSED: every matched route with a mutating method is enforced
# unless its name is exempted with a reason (read-only POSTs, the session
# cookie clear). Compositions extend the exempt set via
# ``app.state.sp_idempotency_exempt``.
# --------------------------------------------------------------------------

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
T = TypeVar("T")

# Exempt-with-reason: /query and transfer export are read-only seams;
# /session/logout is an unauthenticated cookie clear — none mints a record.
IDEMPOTENCY_EXEMPT_ROUTES = frozenset(
    {"query_records", "session_logout", "export_residence_transfer"}
)

# Routes whose response delivers a raw credential exactly once: the stored
# replay body is redacted at store time — the secret never enters the table.
SECRET_MINTING_ROUTES = frozenset({"register_actor", "mint_actor", "renew_actor_key"})

_REPLAY_POLL_INTERVAL_SECONDS = 0.02
# Set on a request's state when its act met StoreMoved and wrote nothing.
_STORE_MOVED = "sp_store_moved"
_REPLAY_POLL_CEILING_SECONDS = 30.0


def _moved(error: StoreMoved) -> JSONResponse:
    """The 409 for records another server moved: its ``code`` lets a Session raise ``StoreMoved`` again."""
    return JSONResponse(
        status_code=409, content={"detail": str(error), "code": "store_moved"}
    )


def _canonical_request_hash(method: str, path: str, query: str, body: bytes) -> str:
    """The request's canonical hash: byte-level binding of the act."""
    digest = hashlib.sha256()
    digest.update(f"{method}\n{path}\n{query}\n".encode("utf-8"))
    digest.update(body)
    return digest.hexdigest()


def _redact_secret_receipt(body: bytes) -> bytes:
    """Strip the one-time credential before the response enters the ledger."""
    try:
        payload = json.loads(body)
    except ValueError:
        return body
    if isinstance(payload, dict) and payload.get("key") is not None:
        payload["key"] = None
        payload["secret_delivery"] = (
            "delivered once — renew its key: the credential crossed the "
            "wire exactly once on the original response; the gate keeps only "
            "its hash and cannot replay it"
        )
        return json.dumps(payload).encode("utf-8")
    return body


class _IdempotencyTransport:
    """Pure-ASGI middleware arbitrating exactly-once mutation delivery."""

    def __init__(
        self,
        app: Any,
        *,
        fastapi_app: FastAPI,
        store: GateStore,
        actor_resolver: Callable[[FastAPIRequest], Actor | None],
    ) -> None:
        self.app = app
        self._fastapi_app = fastapi_app
        self._store = store
        self._actor_resolver = actor_resolver

    def _matched_route(self, scope: dict[str, Any]) -> Any | None:
        for route in self._fastapi_app.routes:
            match, _ = route.matches(scope)
            if match == Match.FULL:
                return route
        return None

    def _exempt_names(self) -> frozenset[str]:
        extension = getattr(
            self._fastapi_app.state, "sp_idempotency_exempt", frozenset()
        )
        return IDEMPOTENCY_EXEMPT_ROUTES | frozenset(extension)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] not in _MUTATING_METHODS:
            await self.app(scope, receive, send)
            return
        route = self._matched_route(scope)
        if route is None or getattr(route, "name", None) in self._exempt_names():
            # Unknown paths keep their honest 404; exempt routes are the
            # reviewed read-only/cookie exceptions.
            await self.app(scope, receive, send)
            return
        request = FastAPIRequest(scope)
        actor = await to_thread.run_sync(self._actor_resolver, request)
        if actor is None:
            # No resolvable actor: the route's own credential handling
            # produces today's exact 401/403 — authentication refuses first.
            await self.app(scope, receive, send)
            return
        key = request.headers.get("idempotency-key")
        if not key:
            await JSONResponse(
                status_code=400,
                content={
                    "detail": (
                        "this route mutates records and requires an "
                        "Idempotency-Key header: mint a unique value per "
                        "logical call (e.g. uuid4().hex) and reuse it when "
                        "retrying that same call; the sp client does this "
                        "automatically"
                    )
                },
            )(scope, receive, send)
            return

        body = bytearray()
        replayable: list[dict[str, Any]] = []
        while True:
            message = await receive()
            replayable.append(message)
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        request_hash = _canonical_request_hash(
            scope["method"],
            scope["path"],
            scope.get("query_string", b"").decode("latin-1"),
            bytes(body),
        )
        try:
            # The claim is this request's first write: a server behind another
            # one's writes meets StoreMoved here, takes them in and claims
            # again, so the act below runs on the records as they stand.
            claim = await self._ledger(
                partial(
                    self._store.begin_replay,
                    actor_id=actor.id,
                    key=key,
                    request_hash=request_hash,
                )
            )
        except StoreMoved as moved:
            await _moved(moved)(scope, receive, send)
            return
        if claim.outcome == "mismatch":
            await JSONResponse(
                status_code=409,
                content={
                    "detail": (
                        f"Idempotency-Key {key!r} was already used by this "
                        "actor for a DIFFERENT request (canonical hash "
                        f"mismatch: stored {claim.stored.request_hash[:12]}…, "
                        f"incoming {request_hash[:12]}…); mint a fresh key "
                        "for a new act, or resend the original bytes to "
                        "replay its response"
                    )
                },
            )(scope, receive, send)
            return
        if claim.outcome == "in-flight":
            stored = await self._await_completion(actor_id=actor.id, key=key)
            if stored is None:
                await JSONResponse(
                    status_code=409,
                    content={
                        "detail": (
                            f"the request holding Idempotency-Key {key!r} is "
                            "still executing (or its process died mid-"
                            "flight); refusing a second execution — inspect "
                            "the records, then retry with a NEW key if the "
                            "act did not happen"
                        )
                    },
                )(scope, receive, send)
                return
            await self._deliver(stored, scope, receive, send)
            return
        if claim.outcome == "replay":
            await self._deliver(claim.stored, scope, receive, send)
            return

        # The claim is ours: execute exactly once, store, then respond.
        queue = list(replayable)

        async def replayed_receive() -> dict[str, Any]:
            if queue:
                return queue.pop(0)
            return await receive()

        captured: dict[str, Any] = {"status": 500, "headers": [], "body": bytearray()}

        async def capturing_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
                captured["headers"] = list(message.get("headers", []))
            elif message["type"] == "http.response.body":
                captured["body"] += message.get("body", b"")

        state = scope.setdefault("state", {})
        try:
            await self.app(scope, replayed_receive, capturing_send)
        except BaseException:
            # Seal the key: a same-key retry re-delivers this failure
            # instead of executing a second time (no double-mint even for a
            # post-commit defect). A fresh act takes a fresh key.
            with suppress(StoreMoved):
                await self._ledger(
                    partial(self._store.fail_replay, actor_id=actor.id, key=key)
                )
            raise
        if state.get(_STORE_MOVED):
            # Another server wrote between the claim and the act, and the act
            # wrote nothing: free the key, so the caller's retry with it acts
            # once, on the records as they stand then.
            with suppress(StoreMoved):
                await self._ledger(
                    partial(self._store.release_replay, actor_id=actor.id, key=key)
                )
            await send(
                {
                    "type": "http.response.start",
                    "status": captured["status"],
                    "headers": captured["headers"],
                }
            )
            await send({"type": "http.response.body", "body": bytes(captured["body"])})
            return
        response_body = bytes(captured["body"])
        stored_body = (
            _redact_secret_receipt(response_body)
            if route.name in SECRET_MINTING_ROUTES
            else response_body
        )
        media_type = next(
            (
                value.decode("latin-1")
                for name, value in captured["headers"]
                if name.lower() == b"content-type"
            ),
            None,
        )
        # A process another writer moved ahead of takes its writes in and
        # stores the answer; one moved twice keeps the key claimed, as for a
        # crash.
        with suppress(StoreMoved):
            await self._ledger(
                partial(
                    self._store.complete_replay,
                    actor_id=actor.id,
                    key=key,
                    status_code=captured["status"],
                    media_type=media_type,
                    body=stored_body,
                )
            )
        await send(
            {
                "type": "http.response.start",
                "status": captured["status"],
                "headers": captured["headers"],
            }
        )
        await send({"type": "http.response.body", "body": response_body})

    async def _await_completion(self, *, actor_id: str, key: str) -> Any | None:
        """Bounded wait for the executing twin; None means it never finished."""
        deadline = time.monotonic() + _REPLAY_POLL_CEILING_SECONDS
        while time.monotonic() < deadline:
            # The twin may be executing on another server: its answer arrives
            # through the records' log.
            await to_thread.run_sync(self._store.refresh)
            stored = await to_thread.run_sync(
                partial(self._store.replay_row, actor_id=actor_id, key=key)
            )
            if stored is not None and stored.completed:
                return stored
            await anyio.sleep(_REPLAY_POLL_INTERVAL_SECONDS)
        return None

    async def _ledger(self, call: Callable[[], T]) -> T:
        """One write to the command ledger; when another server wrote first,
        take its writes in and write once more."""
        try:
            return await to_thread.run_sync(call)
        except StoreMoved:
            await to_thread.run_sync(self._store.refresh)
            return await to_thread.run_sync(call)

    @staticmethod
    async def _deliver(stored: Any, scope: Any, receive: Any, send: Any) -> None:
        """Re-deliver the stored response, byte-identical, marked as a replay."""
        await Response(
            content=stored.body,
            status_code=stored.status_code,
            media_type=stored.media_type,
            headers={"idempotency-replayed": "true"},
        )(scope, receive, send)


@dataclass(frozen=True)
class Credential:
    """One authenticated request's actor plus the channel that proved it."""

    actor: Actor
    channel: Literal["bearer", "session"]


class TraceBridge(Protocol):
    """The trace-read surface a bridge must offer the gate (U10, ADR 0006).

    PhoenixBridge and the tests' InMemoryBridge both already conform; the
    gate HOLDS the bridge and serves the read — the studio never talks to a
    bridge directly.
    """

    def trace(self, trace_id: str) -> Trace: ...

    def traces(self, resolution: str) -> list[Trace]: ...


def _closing(store: GateStore, serving: Callable[[Any], Any]) -> Callable[[Any], Any]:
    """An app's lifespan ``serving``, and after it ``store`` closed: a server stopped by a signal runs its app's
    shutdown and no exit hook."""

    @asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[Any]:
        try:
            async with serving(app) as state:
                yield state
        finally:
            store.close()

    return lifespan


def create_app(
    data_dir: str | Path | S3Records,
    *,
    pdp: PolicyDecisionPoint | None = None,
    gate_store: GateStore | None = None,
    decision_applier: Callable[
        [Actor, str, str, str, InstanceWritePin | None], Manifest
    ]
    | None = None,
    trace_bridge: TraceBridge | None = None,
) -> FastAPI:
    if gate_store is not None and pdp is not None:
        raise ValueError("gate_store and pdp are mutually exclusive")
    phoenix_url = os.environ.get("SP_PHOENIX_URL")
    phoenix: PhoenixBridge | None = None
    if phoenix_url:
        # Imported here, not at module scope: sp.bridge drags phoenix, the
        # agents SDK and the OTel SDK (~3s), and a gate without
        # SP_PHOENIX_URL never touches them.
        from sp.bridge import PhoenixBridge

        phoenix = PhoenixBridge(
            phoenix_url,
            project_name=os.environ.get("SP_PHOENIX_PROJECT", "superposition"),
            api_key=os.environ.get("SP_PHOENIX_API_KEY"),
        )
    store = gate_store or GateStore(data_dir, pdp=pdp)
    app = FastAPI(title="Superposition Gate")
    app.router.lifespan_context = _closing(store, app.router.lifespan_context)
    # U10/U11 providers ride app.state so a host composition built through a
    # narrower factory (the handbook create_app takes only data_dir) can
    # attach them after construction; the routes read the same attributes.
    app.state.sp_trace_bridge = trace_bridge or phoenix

    @app.exception_handler(GateRefusal)
    async def gate_refusal(
        _request: FastAPIRequest, error: GateRefusal
    ) -> JSONResponse:
        return JSONResponse(
            status_code=403,
            content={"decision": False, "context": error.context},
        )

    @app.exception_handler(StoreMoved)
    async def store_moved(
        request: FastAPIRequest, error: StoreMoved
    ) -> JSONResponse:
        # The command door frees this request's key: nothing was written.
        setattr(request.state, _STORE_MOVED, True)
        return _moved(error)

    login_links = store.data_dir if store.records is None else store.records
    try:
        session_key = (
            _session_key(store.data_dir)
            if store.records is None
            else OctKey.import_key(store.records.session_secret())
        )
    except BaseException:
        store.close()
        raise

    def _actor_by_id(actor_id: str) -> Actor | None:
        return store.actor_for_id(actor_id)

    def _issue_session_cookie(response: Response, actor_id: str) -> None:
        token = joserfc_jwt.encode(
            {"alg": "HS256"},
            {"sub": actor_id, "exp": int(time.time()) + SESSION_TTL_SECONDS},
            session_key,
        )
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            path="/",
        )

    def _session_actor(request: FastAPIRequest, response: Response) -> Actor | None:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        try:
            claims = joserfc_jwt.decode(
                token, session_key, algorithms=["HS256"]
            ).claims
        except (JoseError, ValueError):
            return None
        if time.time() > float(claims.get("exp", 0)):
            return None
        actor = _actor_by_id(str(claims.get("sub", "")))
        if actor is None or actor.revoked_at is not None:
            return None
        # Sliding TTL (G14-3): every session-authenticated request re-issues.
        _issue_session_cookie(response, actor.id)
        return actor

    def _transport_actor(request: FastAPIRequest) -> Actor | None:
        """The idempotency seam's actor resolution — same credential sources
        as ``acting_credential`` but it never refuses: an unresolvable or
        invalid credential passes through untouched so the route's own
        handling produces today's exact 401/403 (authentication refuses
        before the transport contract does)."""
        authorization = request.headers.get("authorization")
        if authorization is not None:
            if not authorization.startswith("Bearer "):
                return None
            try:
                return store.actor_for_token(authorization.removeprefix("Bearer "))
            except GateRefusal:
                return None
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        try:
            claims = joserfc_jwt.decode(
                token, session_key, algorithms=["HS256"]
            ).claims
        except (JoseError, ValueError):
            return None
        if time.time() > float(claims.get("exp", 0)):
            return None
        try:
            actor = _actor_by_id(str(claims.get("sub", "")))
        except GateRefusal:
            return None
        if actor is None or actor.revoked_at is not None:
            return None
        return actor

    app.add_middleware(
        _IdempotencyTransport,
        fastapi_app=app,
        store=store,
        actor_resolver=_transport_actor,
    )

    def acting_credential(
        request: FastAPIRequest,
        response: Response,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Credential:
        if authorization is not None:
            if not authorization.startswith("Bearer "):
                raise HTTPException(status_code=401, detail="missing bearer credential")
            actor = store.actor_for_token(authorization.removeprefix("Bearer "))
            if actor is None:
                raise HTTPException(status_code=401, detail="invalid bearer credential")
            return Credential(actor=actor, channel="bearer")
        session = _session_actor(request, response)
        if session is not None:
            return Credential(actor=session, channel="session")
        raise HTTPException(status_code=401, detail="missing bearer credential")

    def acting_actor(
        credential: Credential = Depends(acting_credential),
    ) -> Actor:
        return credential.actor

    def governs(act: str) -> Callable[..., Actor]:
        """Actor admin refuses the session channel: no governance via sessions."""

        def dependency(
            credential: Credential = Depends(acting_credential),
        ) -> Actor:
            if credential.channel == "session":
                reason = (
                    f"a browser session may not perform {act!r}; "
                    "governance requires a bearer credential"
                )
                raise GateRefusal(
                    reason,
                    context={
                        "reason": reason,
                        "actor": credential.actor.id,
                        "act": act,
                        "scope": "sp://scope/root",
                        "missing": "bearer credential",
                        "channel": "session",
                    },
                )
            return credential.actor

        return dependency

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/session/login")
    def session_login(token: str, next: str = "/") -> RedirectResponse:
        actor_id = _consume_login_link(login_links, token)
        actor = _actor_by_id(actor_id)
        if actor is None or actor.revoked_at is not None:
            raise GateRefusal("login link names an unknown or revoked actor")
        # Relative destinations only — a login link never becomes a redirector.
        destination = _relative_next_path(next)
        response = RedirectResponse(url=destination, status_code=303)
        _issue_session_cookie(response, actor.id)
        return response

    @app.get("/session/me")
    def session_me(
        credential: Credential = Depends(acting_credential),
    ) -> dict[str, object]:
        return {
            "actor": credential.actor.model_dump(mode="json"),
            "channel": credential.channel,
        }

    @app.post("/session/logout")
    async def session_logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"logged_out": True}

    @app.get("/session/grants", response_model=list[Grant])
    def session_grants(
        credential: Credential = Depends(acting_credential),
    ) -> list[Grant]:
        # A self-read on any authenticated channel: reading your OWN grants
        # is not governance, so governs() deliberately does not gate it.
        return store.permissions(credential.actor.id)

    @app.get("/session/may")
    def session_may(
        act: str, scope: str, credential: Credential = Depends(acting_credential)
    ) -> dict[str, str | None]:
        # A self-read too: what the acting credential may do with one act at one
        # scope, answered by the same PDP that guards every write.
        return {"effect": store.may(credential.actor, act=act, scope=scope)}

    @app.get("/session/rights")
    def session_rights(
        scope: str, credential: Credential = Depends(acting_credential)
    ) -> dict[str, str]:
        return store.rights(credential.actor, scope=scope)

    @app.post("/acts", response_model=HostAct)
    @_translate(conflict=(ValueError,))
    def ensure_act(
        request: EnsureActRequest, acting: Actor = Depends(governs("actors.grant"))
    ) -> HostAct:
        return store.ensure_act(acting, name=request.name, reason=request.reason)

    @app.get("/acts", response_model=list[HostAct])
    def host_acts(_actor: Actor = Depends(acting_actor)) -> list[HostAct]:
        return store.host_acts()

    def _issued_actor_response(issued: IssuedActor) -> dict[str, object]:
        # The one place a raw key crosses the wire — delivered exactly once;
        # the store keeps only the hash and can never re-leak it.
        return {
            "actor": issued.actor.model_dump(mode="json"),
            "key": issued.key,
        }

    @app.post("/actors")
    @_translate(conflict=(ValueError,))
    def register_actor(
        request: RegisterActorRequest,
        actor: Actor = Depends(governs("actors.register")),
    ) -> dict[str, object]:
        return _issued_actor_response(
            store.register_actor(
                actor,
                name=request.name,
                kind=request.kind,
                role=request.role,
                reason=request.reason,
            )
        )

    @app.get("/actors", response_model=list[Actor])
    def list_actors(actor: Actor = Depends(governs("actors.list"))) -> list[Actor]:
        store.authorize(actor, act="actors.list")
        return store.list_actors()

    @app.get("/holders", response_model=list[Holder])
    def holders(
        scope: str, actor: Actor = Depends(governs("actors.list"))
    ) -> list[Holder]:
        # Who holds rights that reach a scope, with them: read where they
        # reach, by whoever may list and read permissions there (a workspace's
        # admin), never at a sibling.
        for act in ("actors.list", "actors.permissions"):
            store.authorize(actor, act=act, scope=scope, perform_only=True)
        return store.holders(scope)

    @app.post("/actors/mint")
    @_translate(conflict=(ValueError,))
    def mint_actor(
        request: MintActorRequest,
        actor: Actor = Depends(governs("actors.mint")),
    ) -> dict[str, object]:
        return _issued_actor_response(
            store.mint_actor(
                actor,
                name=request.name,
                kind=request.kind,
                grants=request.grants,
                expires_at=request.expires_at,
                reason=request.reason,
            )
        )

    @app.post("/actors/{actor_id:path}/key")
    @_translate(missing=(LookupError,), conflict=(ValueError,))
    def renew_actor_key(
        actor_id: str,
        request: RenewKeyRequest,
        actor: Actor = Depends(governs("actors.mint")),
    ) -> dict[str, object]:
        return _issued_actor_response(
            store.renew_key(actor, actor_id=actor_id, reason=request.reason)
        )

    @app.post("/actors/{actor_id:path}/revoke", response_model=Actor)
    @_translate(missing=(LookupError,), conflict=(ValueError,))
    def revoke_actor(
        actor_id: str,
        request: RevokeActorRequest,
        actor: Actor = Depends(governs("actors.revoke")),
    ) -> Actor:
        return store.revoke_actor(actor, actor_id=actor_id, reason=request.reason)

    @app.get("/actors/{actor_id:path}/permissions", response_model=list[Grant])
    @_translate(missing=(ValueError,))
    def permissions(
        actor_id: str,
        scope: str | None = None,
        acting: Actor = Depends(governs("actors.permissions")),
    ) -> list[Grant]:
        if scope is None:
            store.authorize(acting, act="actors.permissions")
            return store.permissions(actor_id)
        store.authorize(
            acting, act="actors.permissions", scope=scope, perform_only=True
        )
        return store.permissions_at(actor_id, scope=scope)

    @app.post("/actors/{actor_id:path}/grants")
    @_translate(missing=(LookupError,), conflict=(ValueError,))
    def grant_actor(
        request: GrantActorRequest,
        actor_id: str,
        acting: Actor = Depends(governs("actors.grant")),
    ) -> dict[str, bool]:
        store.grant(
            acting, actor_id=actor_id, grants=request.grants, reason=request.reason
        )
        return {"granted": True}

    @app.post("/actors/{actor_id:path}/revoked-grants")
    @_translate(missing=(LookupError,))
    def revoke_grants(
        request: RevokeGrantsRequest,
        actor_id: str,
        acting: Actor = Depends(governs("actors.revoke")),
    ) -> dict[str, bool]:
        store.revoke_grants(
            acting, actor_id=actor_id, grants=request.grants, reason=request.reason
        )
        return {"revoked": True}

    @app.post("/permission-templates", response_model=PermissionTemplate)
    @_translate(conflict=(ValueError,))
    def ensure_permission_template(
        request: EnsurePermissionTemplateRequest,
        acting: Actor = Depends(governs("actors.grant")),
    ) -> PermissionTemplate:
        return store.ensure_permission_template(
            acting, name=request.name, rights=request.rights, reason=request.reason
        )

    @app.get("/permission-templates", response_model=list[PermissionTemplate])
    def permission_templates(
        _actor: Actor = Depends(acting_actor),
    ) -> list[PermissionTemplate]:
        return store.permission_templates()

    @app.get("/permission-templates/{name}", response_model=PermissionTemplate)
    @_translate(missing=(LookupError,))
    def permission_template(
        name: str, _actor: Actor = Depends(acting_actor)
    ) -> PermissionTemplate:
        return store.permission_template(name)

    @app.put("/policies", response_model=Policy)
    @_translate(conflict=(ValueError,))
    def set_policy(
        request: SetPolicyRequest,
        acting: Actor = Depends(governs("policies.set")),
    ) -> Policy:
        return store.set_policy(
            acting,
            act=request.act,
            scope=request.scope,
            four_eyes=request.four_eyes,
            reason=request.reason,
        )

    @app.get("/scopes", response_model=list[Scope])
    def scopes(
        include_retired: bool = False, _actor: Actor = Depends(acting_actor)
    ) -> list[Scope]:
        return store.list_scopes(include_retired=include_retired)

    @app.post("/scopes", response_model=Scope)
    @_translate(conflict=(ValueError,))
    def create_scope(
        request: CreateScopeRequest, actor: Actor = Depends(acting_actor)
    ) -> Scope:
        return store.create_scope(
            actor,
            parent=request.parent,
            path=request.path,
            reason=request.reason,
        )

    @app.post("/scopes/rename", response_model=Scope)
    @_translate(conflict=(ValueError,))
    def rename_scope(
        request: RenameScopeRequest, actor: Actor = Depends(acting_actor)
    ) -> Scope:
        return store.rename_scope(
            actor,
            scope=request.scope,
            path=request.path,
            reason=request.reason,
        )

    @app.post("/scopes/retire", response_model=Scope)
    @_translate(conflict=(ValueError,))
    def retire_scope(
        request: RetireScopeRequest, actor: Actor = Depends(acting_actor)
    ) -> Scope:
        return store.retire_scope(
            actor, scope=request.scope, reason=request.reason
        )

    @app.post("/scopes/template", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def template_scope(
        request: TemplateScopeRequest, actor: Actor = Depends(acting_actor)
    ) -> Manifest:
        return store.template_scope(
            actor, scope=request.scope, reason=request.reason
        )

    @app.post("/scopes/instantiate", response_model=Scope)
    @_translate(conflict=(ValueError,))
    def instantiate_template(
        request: InstantiateTemplateRequest, actor: Actor = Depends(acting_actor)
    ) -> Scope:
        return store.instantiate_template(
            actor,
            template=request.template,
            parent=request.parent,
            path=request.path,
            reason=request.reason,
        )

    @app.post("/scopes/transfers/import", response_model=ScopeTransferReceipt)
    @_translate(conflict=(ValueError,))
    def import_scope_transfer(
        request: ImportScopeTransferRequest, actor: Actor = Depends(acting_actor)
    ) -> ScopeTransferReceipt:
        return store.import_scope_transfer(
            actor,
            transfer=request.transfer,
            under=request.under,
            names=request.names,
            reason=request.reason,
        )

    @app.get("/scopes/fold", response_model=ScopeFold)
    @_translate(missing=(ValueError,))
    def fold_scope(
        scope: str, space: str, _actor: Actor = Depends(acting_actor)
    ) -> ScopeFold:
        return store.fold_for_scope(scope, space)

    @app.get("/releases/fold", response_model=ScopeFold)
    @_translate(conflict=(GateRefusal,), missing=(ValueError,))
    def fold_release(
        release: str, space: str, _actor: Actor = Depends(acting_actor)
    ) -> ScopeFold:
        return store.fold_for_release(release, space)

    @app.get("/scopes/impact", response_model=ImpactReport)
    @_translate(missing=(ValueError,))
    def scope_impact(
        scope: str, _actor: Actor = Depends(acting_actor)
    ) -> ImpactReport:
        return store.impact(scope)

    @app.post("/layers", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def create_layer(
        request: CreateLayerRequest, actor: Actor = Depends(acting_actor)
    ) -> Manifest:
        return store.create_layer(
            actor,
            name=request.name,
            scope=request.scope,
            space=request.space,
            overrides=request.overrides,
            reason=request.reason,
        )

    @app.post("/layers/set", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def set_layer(
        request: SetLayerRequest, actor: Actor = Depends(acting_actor)
    ) -> Manifest:
        return store.set_layer(
            actor,
            scope=request.scope,
            space=request.space,
            overrides=request.overrides,
            reason=request.reason,
            expected=request.expected,
        )

    @app.post("/layers/seed", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def seed_layer(
        request: SeedLayerRequest, actor: Actor = Depends(acting_actor)
    ) -> Manifest:
        return store.seed_layer(
            actor,
            source=request.source,
            name=request.name,
            scope=request.scope,
            reason=request.reason,
        )

    @app.post("/layers/promote", response_model=Decision)
    @_translate(conflict=(ValueError,))
    def promote_layer_field(
        request: PromoteRequest, actor: Actor = Depends(acting_actor)
    ) -> Decision:
        return store.propose_promotion(
            actor,
            scope=request.scope,
            space=request.space,
            field=request.field,
            reason=request.reason,
        )

    @app.post("/edges", response_model=SpEdge)
    @_translate(conflict=(ValueError,))
    def create_edge(
        request: CreateEdgeRequest, actor: Actor = Depends(acting_actor)
    ) -> SpEdge:
        return store.create_edge(
            actor,
            scope=request.scope,
            target=request.target,
            mode=request.mode,
            reason=request.reason,
        )

    # P9: a mode/selector change is its own act — the response is the
    # transition Decision, never a rewritten edge row.
    @app.post("/edges/repoint", response_model=Decision)
    @_translate(conflict=(ValueError,))
    def repoint_edge(
        request: RepointEdgeRequest, actor: Actor = Depends(acting_actor)
    ) -> Decision:
        return store.repoint_edge(
            actor,
            scope=request.scope,
            target=request.target,
            reason=request.reason,
        )

    @app.get("/edges", response_model=list[SpEdge])
    @_translate(missing=(ValueError,))
    def list_edges(
        scope: str | None = None, _actor: Actor = Depends(acting_actor)
    ) -> list[SpEdge]:
        return store.list_edges(scope)

    @app.post("/tags/move", response_model=Decision)
    @_translate(conflict=(ValueError,))
    def move_tag(
        request: MoveTagRequest, actor: Actor = Depends(acting_actor)
    ) -> Decision:
        return store.move_tag(
            actor,
            address=request.address,
            tag=request.tag,
            reason=request.reason,
        )

    @app.put("/actors/{actor_id:path}/aliases/{system}", response_model=Actor)
    @_translate(conflict=(ValueError,))
    def set_actor_alias(
        actor_id: str,
        system: str,
        request: ActorAliasRequest,
        acting: Actor = Depends(governs("actors.alias")),
    ) -> Actor:
        return store.set_actor_alias(
            acting,
            actor_id=actor_id,
            system=system,
            alias=request.alias,
            reason=request.reason,
        )

    @app.post("/runnables", response_model=Runnable)
    @_translate(conflict=(ValueError,))
    def register_runnable(
        request: RegisterRunnableRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Runnable:
        return store.register_runnable(actor, **request.model_dump())

    @app.get("/runnables", response_model=list[Runnable])
    def list_runnables(_actor: Actor = Depends(acting_actor)) -> list[Runnable]:
        return store.list_runnables()

    # P10: the phone-book lookup is a real route — clients never fetch the
    # whole collection to find one name.
    @app.get("/runnables/{name}", response_model=Runnable)
    @_translate(missing=(ValueError,))
    def get_runnable(name: str, _actor: Actor = Depends(acting_actor)) -> Runnable:
        return store.get_runnable(name)

    @app.post("/manifests/resolutions", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def mint_resolution(
        request: MintResolutionRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Manifest:
        return store.mint_resolution(
            actor,
            request.draft,
            scope=request.scope,
            folded_layers=request.folded_layers,
            release=request.release,
        )

    @app.post("/releases", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def seal_release(
        request: SealReleaseRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Manifest:
        return store.seal_release(
            actor,
            subject=request.subject,
            materials=[(item.name, item.pin) for item in request.materials],
            evidence=request.evidence,
            reason=request.reason,
            scope=request.scope,
            builds=request.builds,
        )

    # P4: the response union is dead — a create RETURNS a Manifest, always.
    # Parking is not a return shape: it leaves through the kept AARP refusal
    # envelope (403, access_request naming the parked Decision).
    @app.post("/instances", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def create_instance(
        request: CreateInstanceRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Manifest:
        return store.create_instance(
            actor,
            name=request.name,
            kind=request.kind,
            draft=request.resolution,
            content=request.content,
            reason=request.reason,
            scope=request.scope,
            folded_layers=request.folded_layers,
        )

    # P4: the deliberate-proposal door — parks a pending Decision and returns
    # it, even for an actor holding perform authority. Nothing applies here.
    @app.post("/instances/proposals", response_model=Decision)
    @_translate(conflict=(ValueError,))
    def propose_instance(
        request: CreateInstanceRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Decision:
        return store.propose_instance(
            actor,
            name=request.name,
            kind=request.kind,
            draft=request.resolution,
            content=request.content,
            reason=request.reason,
            scope=request.scope,
            folded_layers=request.folded_layers,
        )

    @app.post("/instances/publications", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def publish_instance(
        request: PublishInstanceRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Manifest:
        return store.publish_instance(
            actor,
            selection=request.selection,
            content=request.content,
            reason=request.reason,
        )

    @app.post("/instances/publications/together", response_model=list[Manifest])
    @_translate(conflict=(ValueError,), missing=(LookupError,))
    def publish_together(
        request: PublishTogetherRequest,
        actor: Actor = Depends(acting_actor),
    ) -> list[Manifest]:
        return store.publish_together(
            actor,
            items=[(item.pin, item.content) for item in request.items],
            reason=request.reason,
        )

    @app.post("/instances/publication-proposals", response_model=Decision)
    @_translate(conflict=(ValueError,))
    def propose_instance_publication(
        request: PublishInstanceRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Decision:
        return store.propose_instance_publication(
            actor,
            selection=request.selection,
            content=request.content,
            reason=request.reason,
        )

    @app.post("/instances/retire", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def retire_instance(
        request: RetireInstanceRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Manifest:
        return store.retire_instance(
            actor,
            selection=request.selection,
            reason=request.reason,
        )

    @app.post("/instances/aliases", response_model=Instance)
    @_translate(conflict=(ValueError,))
    def alias_instance(
        request: AliasInstanceRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Instance:
        address = parse_address(request.address)
        return store.alias_instance(
            actor,
            kind=address.kind,
            name=address.name,
            alias=request.alias,
            reason=request.reason,
        )

    @app.post("/instances/transfers/export", response_model=ResidenceTransfer)
    @_translate(conflict=(ValueError,))
    def export_residence_transfer(
        request: ExportResidenceTransferRequest,
        _actor: Actor = Depends(acting_actor),
    ) -> ResidenceTransfer:
        return store.export_residence_transfer(pins=request.pins)

    @app.post(
        "/instances/transfers/import", response_model=ResidenceTransferReceipt
    )
    @_translate(conflict=(ValueError,))
    def import_residence_transfer(
        request: ImportResidenceTransferRequest,
        actor: Actor = Depends(acting_actor),
    ) -> ResidenceTransferReceipt:
        return store.import_residence_transfer(
            actor,
            transfer=request.transfer,
            scope=request.scope,
            expected_parents=request.expected_parents,
            reason=request.reason,
        )

    @app.get("/instances/content", response_model=dict[str, Any])
    @_translate(missing=(ValueError,))
    def instance_content(
        version: str,
        _actor: Actor = Depends(acting_actor),
    ) -> Json:
        return store.instance_content(version)

    @app.get("/instances/select", response_model=InstanceSelection)
    @_translate(missing=(ValueError,))
    def select_instance(
        address: str,
        at: str | None = None,
        _actor: Actor = Depends(acting_actor),
    ) -> InstanceSelection:
        return store.select_instance(address, at=at)

    @app.get("/instances/history", response_model=list[Manifest])
    @_translate(missing=(ValueError,))
    def instance_history(
        kind: str,
        name: str,
        _actor: Actor = Depends(acting_actor),
    ) -> list[Manifest]:
        return store.instance_history(name, kind=kind)

    @app.post("/instances/revisions", response_model=ContentRevision)
    @_translate(conflict=(ValueError,))
    def revise_instance(
        request: ReviseInstanceRequest,
        actor: Actor = Depends(acting_actor),
    ) -> ContentRevision:
        return store.revise_instance(
            actor,
            selection=request.selection,
            digest=request.digest,
            reason=request.reason,
        )

    @app.get(
        "/instances/revisions/snapshot", response_model=ContentRevisionSnapshot
    )
    @_translate(conflict=(ValueError,))
    def content_revision_snapshot(
        versions: str,
        _actor: Actor = Depends(acting_actor),
    ) -> ContentRevisionSnapshot:
        try:
            decoded = json.loads(versions)
        except json.JSONDecodeError as error:
            raise ValueError("revision snapshot versions must be JSON") from error
        if not isinstance(decoded, list) or not all(
            isinstance(version, str) for version in decoded
        ):
            raise ValueError("revision snapshot versions must be a list of strings")
        return store.content_revision_snapshot(decoded)

    @app.post("/query", response_model=QueryResult)
    @_translate(missing=(ValueError,))
    def query_records(
        request: QueryRequest,
        actor: Actor = Depends(acting_actor),
    ) -> QueryResult:
        record_filter = RecordFilter.model_validate(
            request.model_dump(exclude={"cursor", "limit", "include_records"})
        )
        return store.query(
            record_filter,
            acting=actor,
            cursor=request.cursor,
            limit=request.limit,
            include_records=request.include_records,
        )

    @app.post("/kinds", response_model=Manifest)
    @_translate(conflict=(ValueError,))
    def register_kind(
        declaration: KindManifest,
        actor: Actor = Depends(acting_actor),
    ) -> Manifest:
        return store.register_kind_manifest(actor, declaration=declaration)

    @app.get("/kinds", response_model=list[KindManifest])
    def list_kinds(_actor: Actor = Depends(acting_actor)) -> list[KindManifest]:
        return store.list_kind_manifests()

    @app.get("/kinds/{kind}", response_model=KindManifest)
    @_translate(missing=(ValueError,))
    def get_kind(kind: str, _actor: Actor = Depends(acting_actor)) -> KindManifest:
        return store.kind_manifest(kind)

    @app.get("/decisions/{decision_id:path}", response_model=Decision)
    @_translate(missing=(ValueError,))
    def get_decision(
        decision_id: str,
        _actor: Actor = Depends(acting_actor),
    ) -> Decision:
        return store.get_decision(decision_id)

    @app.post("/interrupts", response_model=Decision)
    @_translate(conflict=(ValueError,))
    def park_interrupt(
        request: ParkInterruptRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Decision:
        return store.park_interrupt(
            actor,
            proposal=InterruptProposal(
                kind=request.kind,
                prompt=request.prompt,
                options=request.options,
                payload=request.payload,
                response_key=request.response_key,
                source=request.source or InterruptSource(),
                resume=request.resume,
            ),
            scope=request.scope,
            reason=request.reason,
        )

    @app.post("/questions/decide", response_model=Decision)
    @_translate(conflict=(ValueError,))
    def decide_question(
        request: DecideQuestionRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Decision:
        return store.decide_question(
            actor,
            question=QuestionProposal(
                about=request.about,
                prompt=request.prompt,
                options=request.options,
                answer_name=request.answer_name,
                provenance=request.provenance,
            ),
            option=request.option,
            reason=request.reason,
            answer=request.answer,
        )

    @app.post("/manifests/{manifest_id:path}/recall", response_model=Decision)
    def recall_manifest(manifest_id: str, request: RecallRequest, actor: Actor = Depends(acting_actor)) -> Decision:
        return store.recall_manifest(actor, manifest_id=manifest_id, reason=request.reason)

    @app.get("/chain/verify", response_model=ChainVerification)
    def verify_chain(_actor: Actor = Depends(acting_actor)) -> ChainVerification:
        return store.verify_chain()

    @app.get("/pending", response_model=list[PendingWorkItem])
    def pending(actor: Actor = Depends(acting_actor)) -> list[PendingWorkItem]:
        return store.pending_work(actor)

    # ------------------------------------------------------------------
    # U10 — the trace-events read seam. The gate holds (or proxies) the
    # bridge; served events are exactly what the bridge recorded. No bridge
    # => a loud, honest gap. A fabricated or sample event is a defect.
    # ------------------------------------------------------------------

    def _live_trace_bridge(request: FastAPIRequest) -> TraceBridge:
        bridge = getattr(request.app.state, "sp_trace_bridge", None)
        if bridge is None:
            # 501 = NOT CONFIGURED (review R8): this gate offers no trace
            # door — an honest, presentable gap. 503 is reserved for a
            # configured bridge that FAILED (an outage → visible error).
            raise HTTPException(
                status_code=501,
                detail=(
                    "no trace bridge is configured on this gate; spans live "
                    "on the observability platform and nothing here is "
                    "synthesized"
                ),
            )
        return bridge

    @app.get("/traces", response_model=list[Trace])
    def traces_for_resolution(
        resolution: str,
        request: FastAPIRequest,
        _actor: Actor = Depends(acting_actor),
    ) -> list[Trace]:
        return _live_trace_bridge(request).traces(resolution)

    @app.get("/traces/{trace_id}", response_model=Trace)
    @_translate(missing=(ValueError,))
    def get_trace(
        trace_id: str,
        request: FastAPIRequest,
        _actor: Actor = Depends(acting_actor),
    ) -> Trace:
        return _live_trace_bridge(request).trace(trace_id)

    @app.post(
        "/decisions/{decision_id:path}/apply", response_model=Manifest | Decision
    )
    @_translate(conflict=(ValueError,))
    def apply_decision(
        decision_id: str,
        request: ApplyDecisionRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Manifest | Decision:
        if (
            decision_applier is not None
            and request.edits is None
            and request.answer is None
        ):
            return decision_applier(
                actor,
                decision_id,
                request.option,
                request.reason,
                request.selection,
            )
        return store.apply_decision(
            actor,
            decision_id=decision_id,
            option=request.option,
            reason=request.reason,
            selection=request.selection,
            edits=request.edits,
            answer=request.answer,
        )

    @app.post("/verdicts", response_model=Verdict)
    @_translate(conflict=(ValueError, RuntimeError, TimeoutError,))
    def file_verdict(
        request: FileVerdictRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Verdict:
        if phoenix is None:
            raise HTTPException(
                status_code=503, detail="Phoenix bridge is not configured"
            )
        store.authorize(
            actor,
            act="verdicts.file",
            subject=request.trace_id,
            resource_type="trace",
        )
        alias = actor.aliases.get("phoenix")
        if alias is None:
            raise GateRefusal(
                "authenticated Gate actor has no phoenix alias for verdict authorship"
            )
        return phoenix.file_verdict(
            trace_id=request.trace_id,
            actor_id=actor.id,
            expected_user_id=alias,
            correct=request.correct,
            unsafe_omission=request.unsafe_omission,
            note=request.note,
        )

    @app.get("/verdicts", response_model=list[Verdict])
    def list_verdicts(
        trace_id: str,
        _actor: Actor = Depends(acting_actor),
    ) -> list[Verdict]:
        if phoenix is None:
            raise HTTPException(
                status_code=503, detail="Phoenix bridge is not configured"
            )
        return phoenix.verdicts(
            trace_id,
            actor_for_user_id=lambda user_id: store.actor_id_for_alias(
                system="phoenix", alias=user_id
            ),
        )

    @app.post("/test-sets/{instance}/golden-proposals", response_model=Decision)
    @_translate(conflict=(ValueError, RuntimeError, TimeoutError,))
    def propose_golden(
        instance: str,
        request: ProposeGoldenRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Decision:
        if phoenix is None:
            raise HTTPException(
                status_code=503, detail="Phoenix bridge is not configured"
            )
        return store.propose_golden(
            actor,
            instance=instance,
            answer=phoenix.answer_trace(request.source_trace_id),
            expected_answer=request.expected_answer,
            reason=request.reason,
        )

    @app.get("/manifests/{manifest_id:path}/test-set", response_model=TestSetVersion)
    @_translate(missing=(ValueError,))
    def get_test_set(
        manifest_id: str,
        _actor: Actor = Depends(acting_actor),
    ) -> TestSetVersion:
        return store.test_set(manifest_id)

    @app.post("/test-sets/{instance}/retire", response_model=Manifest)
    def retire_golden(
        instance: str,
        request: RetireGoldenRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Manifest:
        return store.retire_golden(
            actor,
            instance=instance,
            golden_id=request.golden_id,
            reason=request.reason,
            selection=request.selection,
        )

    @app.get("/resolve", response_model=Manifest)
    @_translate(conflict=(GateRefusal,), missing=(ValueError,))
    def resolve_record(
        identifier: str,
        _actor: Actor = Depends(acting_actor),
    ) -> Manifest:
        return store.resolve(identifier)

    @app.get("/live", response_model=LiveDeployment)
    @_translate(conflict=(GateRefusal,), missing=(ValueError,))
    def live_deployment(
        name: str,
        _actor: Actor = Depends(acting_actor),
    ) -> LiveDeployment:
        return store.live(name)

    @app.post("/deployments/proposals", response_model=Decision)
    @_translate(conflict=(ValueError,))
    def propose_live_deployment(
        request: ProposeDeploymentRequest,
        actor: Actor = Depends(acting_actor),
    ) -> Decision:
        return store.propose_deployment_transition(
            actor,
            subject=request.name,
            to_manifest=request.release,
            evidence=request.evidence,
            reason=request.reason,
            expected_current=request.expected_current,
            expected_absent=request.expected_absent,
            scope=request.scope,
        )

    return app


def login_url(
    data_dir: str | Path | S3Records,
    *,
    actor: str,
    base_url: str = "http://127.0.0.1:8787",
    next_path: str = "/",
) -> str:
    """Mint a one-time login link for an existing actor (name or id)."""
    with GateStore(data_dir) as store:
        matched = next(
            (
                candidate
                for candidate in store.list_actors()
                if actor in (candidate.name, candidate.id)
            ),
            None,
        )
        if matched is None:
            raise ValueError(f"actor not found: {actor!r}")
        try:
            store.actor_for_id(matched.id)
        except GateRefusal as error:
            raise ValueError(str(error)) from error
    nonce = mint_login_link(data_dir, actor_id=matched.id)
    query = urlencode({"token": nonce, "next": next_path})
    return f"{base_url.rstrip('/')}/session/login?{query}"


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m sp.gate")
    subcommands = parser.add_subparsers(dest="command", required=True)
    init_parser = subcommands.add_parser("init")
    where = "a folder, or records in S3 as s3://bucket/prefix"
    init_parser.add_argument("--data-dir", required=True, help=where)
    init_parser.add_argument("--operator", required=True)
    init_parser.add_argument(
        "--credential-env",
        help="read a pre-provisioned operator credential from this environment variable",
    )
    serve_parser = subcommands.add_parser("serve")
    serve_parser.add_argument("--data-dir", required=True, help=where)
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8787)
    login_parser = subcommands.add_parser(
        "login", help="mint a one-time browser login link for an existing actor"
    )
    login_parser.add_argument("--data-dir", required=True, help=where)
    login_parser.add_argument("--actor", required=True, help="actor name or id")
    login_parser.add_argument("--base-url", default="http://127.0.0.1:8787")
    login_parser.add_argument("--next", dest="next_path", default="/")
    args = parser.parse_args()
    if args.command == "init":
        # The operator's one-time key delivery: printed exactly once, here —
        # the store keeps only the hash and can never show it again.
        operator_credential = _operator_credential_from_env(args.credential_env)
        issued = initialize(
            args.data_dir,
            operator=args.operator,
            operator_credential=operator_credential,
        )
        print(f"actor: {issued.actor.id} ({issued.actor.name})")
        if args.credential_env is None:
            print(f"api key (shown once, store it yourself): {issued.key}")
        return
    if args.command == "login":
        print(
            login_url(
                args.data_dir,
                actor=args.actor,
                base_url=args.base_url,
                next_path=args.next_path,
            )
        )
        return
    uvicorn.run(create_app(args.data_dir), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
