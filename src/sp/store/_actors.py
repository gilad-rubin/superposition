"""The actors/authz seam: credentials, grants, the authorize boundary."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import unicodedata
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from sp.address import format_address
from sp.authz import (
    AuthorizationAction,
    AuthorizationRequest,
    AuthorizationResource,
    AuthorizationResponse,
    AuthorizationSubject,
)
from sp.records import (
    Actor,
    Grant,
    Holder,
    HostAct,
    Json,
    PermissionTemplate,
    Policy,
    ProvenanceEdge,
    utc_now,
)

from sp.store._base import (
    POLICY_VERSION,
    ROOT_SCOPE,
    GateRefusal,
    _canonical,
    _scope_chain,
    _scope_subtree,
)


ActorKind = Literal["human", "agent"]
GrantEffect = Literal["perform", "propose"]
RoleName = Literal["operator", "expert", "agent"]
ROLE_NAMES: tuple[RoleName, ...] = ("operator", "expert", "agent")


@dataclass(frozen=True)
class ActionSpec:
    """One native Gate act and its defaults for newly born authority."""

    name: str
    human_hand: bool = False
    # Four-eyes is off for every seeded act: a scope that wants a second
    # pair of eyes turns it on itself through `policies.set`.
    four_eyes: bool = False
    operator: GrantEffect | None = "perform"
    expert: GrantEffect | None = None
    agent: GrantEffect | None = None


ACTION_SPECS: tuple[ActionSpec, ...] = (
    ActionSpec("actors.register"),
    ActionSpec("actors.alias"),
    ActionSpec("actors.grant"),
    ActionSpec("actors.mint"),
    ActionSpec("actors.revoke"),
    ActionSpec("actors.list"),
    ActionSpec("actors.permissions"),
    ActionSpec("scopes.create"),
    ActionSpec("scopes.rename"),
    ActionSpec("scopes.retire"),
    ActionSpec("scopes.template"),
    ActionSpec("scopes.instantiate"),
    ActionSpec("tags.move"),
    ActionSpec("layers.create"),
    ActionSpec("layers.set"),
    ActionSpec("layers.seed"),
    ActionSpec("layers.promote"),
    ActionSpec("edges.create"),
    ActionSpec("edges.repoint"),
    ActionSpec("edges.upgrade"),
    ActionSpec("kinds.register"),
    ActionSpec("runnables.register"),
    ActionSpec("questions.decide"),
    ActionSpec("runs.interrupt", expert="perform", agent="propose"),
    ActionSpec("resolutions.mint", expert="perform", agent="perform"),
    ActionSpec("instances.create", expert="perform", agent="propose"),
    ActionSpec("instances.publish", expert="perform", agent="propose"),
    ActionSpec("instances.retire", expert="perform"),
    ActionSpec("instances.alias", expert="perform"),
    ActionSpec("instances.revise", expert="perform"),
    ActionSpec("instances.upload", expert="perform"),
    ActionSpec("instances.add-index"),
    ActionSpec("verdicts.file", expert="perform"),
    ActionSpec(
        "test-sets.admit-golden", expert="perform", agent="propose"
    ),
    ActionSpec("test-sets.retire-golden", expert="perform"),
    ActionSpec("decisions.resolve"),
    ActionSpec("releases.seal", human_hand=True),
    ActionSpec(
        "deployments.propose-live", expert="perform", agent="perform"
    ),
    ActionSpec("deployments.set-live", human_hand=True),
    ActionSpec("manifests.recall"),
    # Changing what an act demands is itself an act, and a human one: a
    # credential that could relax its own four-eyes requirement would be no
    # requirement at all. Operator perform only.
    ActionSpec("policies.set", human_hand=True),
)


ACTS = tuple(spec.name for spec in ACTION_SPECS)
#: The families of sp's own acts (`actors`, `instances`, …): a host's act is never under one of them.
NATIVE_FAMILIES = frozenset(act.split(".", 1)[0] for act in ACTS)
ROLE_BUNDLES: dict[RoleName, tuple[tuple[str, GrantEffect], ...]] = {
    role: tuple(
        (spec.name, effect)
        for spec in ACTION_SPECS
        if (effect := getattr(spec, role)) is not None
    )
    for role in ROLE_NAMES
}


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _mint_api_key() -> str:
    """Mint one scannable API key; only its hash is ever stored."""
    return "sp_ak_" + secrets.token_urlsafe(32)


def _require_api_key_shape(token: str) -> None:
    """Refuse credentials that are not a full 256-bit SP API-key encoding."""
    if re.fullmatch(r"sp_ak_[A-Za-z0-9_-]{43}", token) is None:
        raise ValueError(
            "operator credential must have the scannable high-entropy SP API-key shape"
        )


#: Marks some scripts write inside a name: geresh (U+05F3) and gershayim (U+05F4), beside the plain separators.
_NAME_MARKS = frozenset("-_ \u05f3\u05f4")


def _require_safe_actor_name(name: str) -> None:
    """Letters and numbers in any script (with their combining marks, e.g. niqqud), spaces, hyphens, underscores
    and the marks above; never other punctuation, symbols or invisible controls (a bidi override)."""
    if not name.strip() or any(
        character not in _NAME_MARKS
        and unicodedata.category(character)[0] not in "LMN"
        for character in name
    ):
        raise ValueError(
            "actor name may contain only letters, numbers, hyphens, underscores, spaces, and \u05f3 \u05f4"
        )


def _distinct_grants(grants: list[Grant]) -> list[Grant]:
    """One grant per key ``(act, scope, effect)``: two templates that share a
    right give it once. The same key with another expiry or attributes would
    state two facts about one row, and refuses."""
    distinct: dict[tuple[str, str, str], Grant] = {}
    for grant in grants:
        key = (grant.act, grant.scope_id, grant.effect)
        if distinct.setdefault(key, grant) != grant:
            raise ValueError(
                f"two grants for {grant.act}:{grant.effect}@{grant.scope_id} "
                "differ in expires_at/attributes"
            )
    return list(distinct.values())


def _actor_facts(row: sqlite3.Row) -> Json:
    """Who the actor is, as the manifest states it."""
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "role": row["role"],
        "sponsor": row["sponsor"],
        "expires_at": row["expires_at"],
    }


@dataclass(frozen=True)
class IssuedActor:
    """One actor plus the raw key just made for it, alive only to cross the wire once.

    Not a Record and never exported: the caller (a gate route or init_gate)
    delivers `key` exactly once; the store keeps only the hash.
    """

    actor: Actor
    key: str = field(repr=False)  # a logged repr must never re-leak the secret


class LocalPolicyDecisionPoint:
    """Embedded AuthZEN-shaped PDP backed by the Gate policy registry.

    Holds no authority state: the scope chain, the acting actor's grants and
    the governing act policy are read from the database on every evaluation,
    so two stores opened on one ``gate.db`` always agree on who may act.
    """

    def __init__(self, borrow: Any) -> None:
        self._borrow = borrow

    def evaluate(
        self,
        request: AuthorizationRequest,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> AuthorizationResponse:
        """Evaluate one request; ``connection`` makes the evaluation binding.

        With a caller-owned ``connection`` (a write transaction under BEGIN
        IMMEDIATE) the scope chain, the grants AND the act policy are read on
        that exact connection — the same snapshot the commit applies to — so a
        revocation committed before the lock was taken always refuses. Without
        one the same reads happen on a freshly borrowed connection (the cheap
        pre-transaction shape); either way nothing survives the call.
        """
        properties = request.subject.properties or {}
        scope_id = request.resource.id
        # A grant at an ancestor covers the whole subtree beneath it, and the
        # nearest declared act policy on the chain wins. Read fresh each time —
        # scopes and grants move mid-session and the tables stay tiny.
        held: AbstractContextManager[sqlite3.Connection] = (
            nullcontext(connection) if connection is not None else self._borrow()
        )
        with held as read_connection:
            chain = _scope_chain(read_connection, scope_id)
            grants = [
                (
                    str(row["act"]),
                    str(row["scope_id"]),
                    str(row["effect"]),
                    str(row["expires_at"]) if row["expires_at"] is not None else None,
                    json.loads(str(row["attributes"])),
                )
                for row in read_connection.execute(
                    "SELECT act, scope_id, effect, expires_at, attributes FROM grants "
                    "WHERE actor_id=?",
                    (request.subject.id,),
                ).fetchall()
            ]
            declared = {
                str(row["scope_id"]): (
                    bool(row["human_hand"]),
                    bool(row["four_eyes"]),
                    str(row["version"]),
                )
                for row in read_connection.execute(
                    "SELECT scope_id, human_hand, four_eyes, version FROM act_policies "
                    "WHERE act=?",
                    (request.action.name,),
                ).fetchall()
            }
        policy_scope, policy = next(
            (
                (node, found)
                for node in chain
                if (found := declared.get(node)) is not None
            ),
            (None, None),
        )
        now = utc_now()
        # The grants that carried this decision, in scope-then-effect order.
        # Their attributes ride back to the host untouched; sp reads only
        # act/scope/effect/expiry to decide (ADR 0009).
        matched = sorted(
            (
                (grant_scope, effect, expires_at, attributes)
                for act, grant_scope, effect, expires_at, attributes in grants
                if act == request.action.name
                and grant_scope in chain
                and (expires_at is None or expires_at > now)
            ),
            key=lambda item: (item[0], item[1]),
        )
        effects = {effect for _, effect, _, _ in matched}
        version = policy[2] if policy is not None else POLICY_VERSION
        allowed = "perform" in effects
        predicate_failed = bool(
            allowed
            and policy is not None
            and policy[0]
            and properties.get("kind") != "human"
        )
        if predicate_failed:
            allowed = False
        # Four-eyes, evaluated last: the grant is held and the hand is right,
        # but this actor is the one that proposed the decision it is trying
        # to resolve. Only an apply names `proposed_by` (the shared
        # pre-authorize step in the decisions seam), so every other act and
        # every born-resolved decision passes here untouched.
        resource_properties = request.resource.properties or {}
        proposed_by = resource_properties.get("proposed_by")
        self_resolution = bool(
            allowed
            and policy is not None
            and policy[1]
            and proposed_by is not None
            and proposed_by == request.subject.id
        )
        if self_resolution:
            allowed = False
        effect = "propose" if "propose" in effects else "refuse"
        receipt_body = {
            "request": request.model_dump(mode="json", exclude_none=True),
            "policy_version": version,
            "decision": allowed,
            "unauthorized_effect": None if allowed else effect,
        }
        receipt = (
            "sp-authz://decision/"
            + hashlib.sha256(_canonical(receipt_body).encode("utf-8")).hexdigest()
        )
        refusal_context: dict[str, Any] = {}
        if predicate_failed:
            refusal_context = {
                "reason": (
                    f"actor {request.subject.id!r} may not perform act "
                    f"{request.action.name!r} at scope {scope_id!r}; human-hand "
                    "predicate requires the acting credential to be human"
                ),
                "policy_version": version,
            }
        elif self_resolution:
            refusal_context = {
                "reason": (
                    f"actor {request.subject.id!r} may not resolve decision "
                    f"{resource_properties.get('decision')!r} it proposed "
                    f"(four-eyes policy at scope {policy_scope!r})"
                ),
                "code": "four_eyes",
                "decision": resource_properties.get("decision"),
                "proposed_by": proposed_by,
                "policy_version": version,
            }
        elif not allowed and effect == "propose":
            refusal_context = {"reason": "approval_required"}
        elif not allowed:
            refusal_context = {
                "reason": (
                    f"actor {request.subject.id!r} may not perform act "
                    f"{request.action.name!r} at scope {request.resource.id!r}; "
                    "missing perform grant"
                ),
                "policy_version": version,
            }
        return AuthorizationResponse(
            decision=allowed,
            context=(
                {
                    "authorization_decision_id": receipt,
                    "policy_version": version,
                    "grants": [
                        {
                            "act": request.action.name,
                            "scope_id": grant_scope,
                            "effect": effect,
                            "expires_at": expires_at,
                            "attributes": attributes,
                        }
                        for grant_scope, effect, expires_at, attributes in matched
                    ],
                }
                if allowed
                else refusal_context
            ),
        )


class _Actors:
    """actors seam methods of GateStore (composed in sp.store._core)."""

    def _reconcile_projections(self) -> None:
        """Reconcile projection metadata; authority itself evolves by migration."""
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._seed_kind_manifests(connection)
            connection.commit()

    def _authorization_request(
        self,
        acting: Actor,
        *,
        act: str,
        subject: str,
        resource_type: str,
        scope: str = ROOT_SCOPE,
        resource_properties: Json | None = None,
    ) -> AuthorizationRequest:
        """Shape one AuthZEN request.

        ``resource_properties`` merges extra facts about the thing being
        acted on into the resource — the apply path adds the Decision's id
        and its proposer so the four-eyes predicate can read them.
        """
        return AuthorizationRequest(
            subject=AuthorizationSubject(
                type="actor",
                id=acting.id,
                properties={"kind": acting.kind, "role": acting.role},
            ),
            action=AuthorizationAction(name=act),
            resource=AuthorizationResource(
                type="scope",
                id=scope,
                properties={
                    "subject": subject,
                    "subject_type": resource_type,
                    **(resource_properties or {}),
                },
            ),
        )

    def _evaluate(
        self,
        request: AuthorizationRequest,
        *,
        connection: sqlite3.Connection | None = None,
        held: AuthorizationResponse | None = None,
    ) -> AuthorizationResponse:
        """The authorize-under-transaction seam: one PDP dispatch.

        ``connection`` is the caller's OPEN write transaction (BEGIN
        IMMEDIATE). With the embedded local PDP the evaluation then reads
        grants and the scope chain on that exact connection — check and
        commit share one snapshot, so a revocation landing between the
        cheap pre-transaction check and the write refuses and rolls back.

        ``held`` is the site's pre-transaction response. It exists for the
        EXTERNAL-PDP RULE: an external PDP cannot share the sqlite
        snapshot, so re-evaluating it pre-write is NOT atomic — a
        revocation can still land between the PDP's answer and the local
        commit. Duplicating the call buys nothing, so with an external PDP
        the held response IS the decision (one evaluation per act, exactly
        the pre-boundary shape). A real external-PDP integration must
        instead supply an authorization epoch/lease with each decision and
        the gate must verify the lease is still valid at commit time.
        """
        if connection is not None and self._local_pdp is not None:
            return self._local_pdp.evaluate(request, connection=connection)
        if held is not None:
            return held
        return self.pdp.evaluate(request)

    def authorize(
        self,
        acting: Actor,
        *,
        act: str,
        subject: str = "gate",
        resource_type: str = "gate",
        scope: str = ROOT_SCOPE,
        perform_only: bool = False,
        connection: sqlite3.Connection | None = None,
        held: AuthorizationResponse | None = None,
        resource_properties: Json | None = None,
    ) -> AuthorizationResponse:
        """Authorize or raise; ``connection`` makes the evaluation binding
        (reads on the caller's write transaction), ``held`` carries the
        site's pre-transaction response for the external-PDP single-
        evaluation rule — see ``_evaluate``. ``resource_properties`` adds
        facts about the thing being acted on for the policy predicates."""
        response = self._evaluate(
            self._authorization_request(
                acting,
                act=act,
                subject=subject,
                resource_type=resource_type,
                scope=scope,
                resource_properties=resource_properties,
            ),
            connection=connection,
            held=held,
        )
        if not response.decision:
            if perform_only and response.context.get("reason") == "approval_required":
                response = response.model_copy(
                    update={
                        "context": {
                            "reason": (
                                f"actor {acting.id!r} may not perform act {act!r} "
                                f"at scope {scope!r}; missing perform grant"
                            ),
                            "policy_version": POLICY_VERSION,
                        }
                    }
                )
            reason = str(
                response.context.get(
                    "reason",
                    f"actor {acting.id!r} may not perform act {act!r} at "
                    f"scope {subject!r}; missing grant",
                )
            )
            raise GateRefusal(
                reason,
                context={**response.context, "reason": reason},
            )
        return response

    @staticmethod
    def _require_authorized_or_requestable(
        response: AuthorizationResponse,
    ) -> None:
        """Refuse denials that cannot become a parked Decision."""
        if response.decision or response.context.get("reason") == "approval_required":
            return
        reason = str(response.context.get("reason", "missing grant"))
        raise GateRefusal(
            reason,
            context={**response.context, "reason": reason},
        )

    @staticmethod
    def _emit_parked_access_request(
        response: AuthorizationResponse,
        *,
        decision_id: str,
    ) -> None:
        """Return AARP's deny-with-requestability envelope after the park commits."""
        if response.decision:
            return
        _Actors._require_authorized_or_requestable(response)
        context = {
            **response.context,
            "access_request": {"id": decision_id, "expires_at": None},
        }
        raise GateRefusal("approval_required", context=context)

    def _record_actor_act(
        self,
        connection: sqlite3.Connection,
        acting: Actor,
        *,
        actor_id: str,
        act: str,
        reason: str,
        facts: Json,
        authz: AuthorizationResponse,
        **stated: Any,
    ) -> None:
        """Mint the one chained role="actor" manifest this act leaves behind.

        Called inside the verb's own BEGIN IMMEDIATE with the binding
        authorization response, so the recorded fact and the row it
        describes commit together or not at all. Each act chains to the
        subject's previous actor manifest, so "who granted what, when, why"
        reads back as an unbroken line per actor.
        """
        previous = connection.execute(
            "SELECT id FROM manifests WHERE role='actor' AND subject=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (actor_id,),
        ).fetchone()
        self._store_manifest(
            connection,
            subject=actor_id,
            role="actor",
            state={"act": act, "reason": reason, "actor": facts, **stated},
            materials=[],
            provenance=(
                []
                if previous is None
                else [ProvenanceEdge(relation="parent", target=str(previous["id"]))]
            ),
            principal=acting.id,
            scope_id=ROOT_SCOPE,
            authorization_decision=authz.context.get("authorization_decision_id"),
            policy_version=authz.context.get("policy_version"),
            created_at=utc_now(),
            legacy_id=None,
        )

    def actor_for_token(self, token: str) -> Actor | None:
        """Name the actor a raw credential belongs to, or ``None``.

        Read from the actors table on every call — a credential revoked by
        another store is refused here on its very next use; one revoked by
        another server on S3 records, within their ``max_staleness``.
        """
        self.follow()
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT actors.* FROM actor_keys JOIN actors "
                "ON actors.id = actor_keys.actor_id WHERE actor_keys.token_hash = ?",
                (_token_hash(token),),
            ).fetchone()
            if row is None:
                return None
            actor = self._actor(connection, row)
            self._validate_credential(connection, actor)
        return actor

    def actor_for_id(self, actor_id: str) -> Actor | None:
        """Return an active actor named by an already-verified credential."""
        self.follow()
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT * FROM actors WHERE id=?", (actor_id,)
            ).fetchone()
            if row is None:
                return None
            actor = self._actor(connection, row)
            self._validate_credential(connection, actor)
        return actor

    @staticmethod
    def _refuse_credential(reason: str) -> GateRefusal:
        """A credential-validity refusal: marked so clients type it as
        authentication (the kept envelope's context gains only a code)."""
        return GateRefusal(reason, context={"reason": reason, "code": "authentication"})

    def _validate_credential(
        self, connection: sqlite3.Connection, actor: Actor
    ) -> None:
        """Walk the Sponsor chain on ``connection``: the one credential walker."""
        now = datetime.now(timezone.utc)
        current = actor
        first = True
        while True:
            if current.revoked_at is not None:
                label = "actor" if first else "revoked ancestor"
                raise self._refuse_credential(
                    f"credential refused: {label} {current.id!r} is revoked"
                )
            if (
                current.expires_at is not None
                and datetime.fromisoformat(current.expires_at) <= now
            ):
                raise self._refuse_credential(
                    f"credential refused: actor {current.id!r} expired at {current.expires_at}"
                )
            if current.sponsor is None:
                return
            row = connection.execute(
                "SELECT * FROM actors WHERE id=?", (current.sponsor,)
            ).fetchone()
            if row is None:
                raise self._refuse_credential(
                    f"credential refused: missing ancestor {current.sponsor!r}"
                )
            current = self._actor(connection, row)
            first = False

    def actor_id_for_alias(self, *, system: str, alias: str) -> str | None:
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT actor_id FROM actor_aliases WHERE system = ? AND alias = ?",
                (system, alias),
            ).fetchone()
        return str(row["actor_id"]) if row is not None else None

    def register_actor(
        self, acting: Actor, *, name: str, kind: ActorKind, role: str, reason: str
    ) -> IssuedActor:
        if role not in ROLE_BUNDLES:
            raise ValueError(f"unknown grant bundle: {role!r}")
        if acting.sponsor is not None or acting.role != "operator":
            raise GateRefusal(
                "direct actor registration is restricted to the root operator; "
                "delegated actor creation uses actors.mint"
            )
        if kind == "agent" and acting.kind != "human":
            raise GateRefusal("agent registration requires an acting human Sponsor")
        held = self.authorize(acting, act="actors.register")
        _require_safe_actor_name(name)
        actor_id = format_address("actor", uuid4().hex)
        created_at = utc_now()
        token = _mint_api_key()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Binding check: same connection, same snapshot as the commit.
            authz = self.authorize(
                acting, act="actors.register", connection=connection, held=held
            )
            try:
                connection.execute(
                    "INSERT INTO actors (id, name, kind, role, sponsor, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        actor_id,
                        name,
                        kind,
                        role,
                        acting.id if kind == "agent" else None,
                        created_at,
                    ),
                )
                connection.execute(
                    "INSERT INTO actor_keys (token_hash, actor_id) VALUES (?, ?)",
                    (_token_hash(token), actor_id),
                )
                connection.executemany(
                    "INSERT INTO grants (actor_id, act, scope_id, effect, expires_at, attributes) VALUES (?, ?, ?, ?, NULL, '{}')",
                    (
                        (actor_id, act, ROOT_SCOPE, effect)
                        for act, effect in ROLE_BUNDLES[role]
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(
                    f"actor name is already registered: {name!r}"
                ) from error
            self._record_actor_act(
                connection,
                acting,
                actor_id=actor_id,
                act="actors.register",
                reason=reason,
                facts={
                    "id": actor_id,
                    "name": name,
                    "kind": kind,
                    "role": role,
                    "sponsor": acting.id if kind == "agent" else None,
                    "expires_at": None,
                },
                authz=authz,
                grants=[
                    {
                        "act": act,
                        "scope_id": ROOT_SCOPE,
                        "effect": effect,
                        # A role bundle states authority, never host data.
                        "attributes": {},
                    }
                    for act, effect in ROLE_BUNDLES[role]
                ],
            )
            connection.commit()
        actor = Actor(
            id=actor_id,
            name=name,
            kind=kind,
            role=role,
            sponsor=acting.id if kind == "agent" else None,
            created_at=created_at,
        )
        return IssuedActor(actor=actor, key=token)

    def permissions(self, actor_id: str) -> list[Grant]:
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT * FROM actors WHERE id=?", (actor_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"actor is not registered: {actor_id}")
            actor = self._actor(connection, row)
            self._validate_credential(connection, actor)
            rows = connection.execute(
                "SELECT act, scope_id, effect, expires_at, attributes FROM grants WHERE actor_id=? "
                "AND (expires_at IS NULL OR expires_at > ?) ORDER BY act, scope_id, effect",
                (actor_id, utc_now()),
            ).fetchall()
            policies = {
                (str(row["act"]), str(row["scope_id"])): bool(row["human_hand"])
                for row in connection.execute(
                    "SELECT act, scope_id, human_hand FROM act_policies"
                ).fetchall()
            }
            visible = []
            for row in rows:
                if actor.kind != "human" and row["effect"] == "perform":
                    policy = next(
                        (
                            policies[(str(row["act"]), scope)]
                            for scope in _scope_chain(connection, str(row["scope_id"]))
                            if (str(row["act"]), scope) in policies
                        ),
                        False,
                    )
                    if policy:
                        continue
                visible.append(
                    Grant(
                        act=row["act"],
                        scope_id=row["scope_id"],
                        effect=row["effect"],
                        expires_at=row["expires_at"],
                        attributes=json.loads(str(row["attributes"])),
                    )
                )
        return visible

    @staticmethod
    def _reach(connection: sqlite3.Connection, scope: str) -> set[str]:
        """The scopes whose grants bear on ``scope``: its chain up to the root,
        which the PDP reads, and every scope beneath it. A sibling's are not."""
        return set(_scope_chain(connection, scope)) | _scope_subtree(connection, scope)

    def permissions_at(self, actor_id: str, *, scope: str) -> list[Grant]:
        """An actor's grants that reach ``scope``: given there, above it, or
        beneath it. Each names its own scope, so a reader tells a right given
        here from one that comes from above."""
        grants = self.permissions(actor_id)
        with self.borrow() as connection:
            reach = self._reach(connection, scope)
        return [grant for grant in grants if grant.scope_id in reach]

    def holders(self, scope: str) -> list[Holder]:
        """Who holds rights that reach ``scope``, each with those grants, in the
        order they were added: the people of a workspace and their rights in one
        read. An actor whose credential no longer stands (revoked, expired, a
        revoked sponsor) holds nothing and is left out."""
        with self.borrow() as connection:
            reach = sorted(self._reach(connection, scope))
            marks = ",".join("?" * len(reach))
            rows = connection.execute(
                "SELECT * FROM actors WHERE id IN (SELECT actor_id FROM grants "
                f"WHERE scope_id IN ({marks})) ORDER BY seq",
                reach,
            ).fetchall()
            actors = [self._actor(connection, row) for row in rows]
        held = []
        for actor in actors:
            try:
                grants = self.permissions_at(actor.id, scope=scope)
            except GateRefusal:
                continue
            held.append(Holder(actor=actor, grants=grants))
        return held

    def _grant_coverage(
        self, effective: list[Grant], requested: Grant
    ) -> tuple[bool, str | None]:
        """Whether effective grants cover the requested grant, and how long.

        A held grant covers the same act at its own scope and every
        descendant scope, for its own effect and the weaker one: who may
        perform an act may hand out the right only to propose it. Returns the
        loosest covering expiry (None means unbounded). Attributes are opaque
        host data and never compared — attenuation reads act, scope, effect
        and expiry only.
        """
        with self.borrow() as connection:
            ancestry = set(_scope_chain(connection, requested.scope_id))
        covering = [
            item
            for item in effective
            if item.act == requested.act
            and item.effect in (requested.effect, "perform")
            and item.scope_id in ancestry
        ]
        if not covering:
            return False, None
        expiries = [item.expires_at for item in covering]
        if any(expiry is None for expiry in expiries):
            return True, None
        return True, max(expiry for expiry in expiries if expiry is not None)

    def _is_excess_grant(self, effective: list[Grant], requested: Grant) -> bool:
        covered, loosest_expiry = self._grant_coverage(effective, requested)
        if not covered:
            return True
        return loosest_expiry is not None and (
            requested.expires_at is None or requested.expires_at > loosest_expiry
        )

    def _authorize_at_scopes(
        self,
        acting: Actor,
        *,
        act: str,
        scopes: set[str],
        connection: sqlite3.Connection | None = None,
        held: dict[str, AuthorizationResponse] | None = None,
    ) -> dict[str, AuthorizationResponse]:
        """Authorize ``act`` at every scope a call touches (the root when none).

        A grant is given, taken back or minted where it lands: a workspace's
        admin hands out rights at that workspace, never anywhere else. The
        same two-phase shape as ``authorize`` — ``held`` is the
        pre-transaction answer per scope, ``connection`` the binding one.
        """
        return {
            scope: self.authorize(
                acting,
                act=act,
                scope=scope,
                perform_only=True,
                connection=connection,
                held=None if held is None else held[scope],
            )
            for scope in sorted(scopes or {ROOT_SCOPE})
        }

    def _require_registered(self, actor_id: str) -> None:
        with self.borrow() as connection:
            registered = connection.execute(
                "SELECT 1 FROM actors WHERE id=?", (actor_id,)
            ).fetchone()
        if registered is None:
            # A typo'd id is a missing subject (404), never a conflict.
            raise LookupError(f"actor is not registered: {actor_id}")

    def grant(
        self, acting: Actor, *, actor_id: str, grants: list[Grant], reason: str
    ) -> None:
        """Add attenuated Grants in one act; re-granting the same key never drifts.

        Each is authorized at its own scope, so a template given at a
        workspace needs ``actors.grant`` there. The key is ``(actor_id, act,
        scope_id, effect)``. Absent, it is written. Present with the same
        expiry and attributes, it is already true and is skipped. Present with
        a different expiry or different attributes, the whole act refuses:
        the row already on file would silently outlive the words the caller
        just used, so the honest correction is revoke-and-re-grant.
        """
        grants = _distinct_grants(grants)
        scopes = {grant.scope_id for grant in grants}
        held = self._authorize_at_scopes(acting, act="actors.grant", scopes=scopes)
        self._require_registered(actor_id)
        effective = self.permissions(acting.id)
        for grant in grants:
            if self._is_excess_grant(effective, grant):
                raise GateRefusal(
                    f"actor {acting.id!r} requested excess grant: "
                    f"{grant.act}:{grant.effect}@{grant.scope_id}"
                )
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self._authorize_at_scopes(
                acting,
                act="actors.grant",
                scopes=scopes,
                connection=connection,
                held=held,
            )
            added: list[Grant] = []
            for grant in grants:
                attributes = _canonical(grant.attributes)
                # Read the standing row on the write connection: the snapshot
                # the INSERT would commit into is the one the comparison sees.
                standing = connection.execute(
                    "SELECT expires_at, attributes FROM grants "
                    "WHERE actor_id=? AND act=? AND scope_id=? AND effect=?",
                    (actor_id, grant.act, grant.scope_id, grant.effect),
                ).fetchone()
                if standing is not None:
                    recorded = (
                        str(standing["expires_at"])
                        if standing["expires_at"] is not None
                        else None,
                        _canonical(json.loads(str(standing["attributes"]))),
                    )
                    if recorded != (grant.expires_at, attributes):
                        connection.rollback()
                        raise ValueError(
                            "grant already recorded with different "
                            "expires_at/attributes; revoke and re-grant"
                        )
                    continue
                connection.execute(
                    "INSERT INTO grants (actor_id, act, scope_id, effect, expires_at, attributes) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        actor_id,
                        grant.act,
                        grant.scope_id,
                        grant.effect,
                        grant.expires_at,
                        attributes,
                    ),
                )
                added.append(grant)
            if not added:
                connection.rollback()
                return
            target = connection.execute(
                "SELECT * FROM actors WHERE id=?", (actor_id,)
            ).fetchone()
            self._record_actor_act(
                connection,
                acting,
                actor_id=actor_id,
                act="actors.grant",
                reason=reason,
                facts=_actor_facts(target),
                authz=authz[min(grant.scope_id for grant in added)],
                grants=[grant.model_dump(mode="json") for grant in added],
            )
            connection.commit()

    def revoke_grants(
        self, acting: Actor, *, actor_id: str, grants: list[Grant], reason: str
    ) -> None:
        """Take back some of an actor's Grants; the actor keeps the rest.

        Each is checked at its own scope (``actors.revoke`` there), and the
        acting actor must itself cover what it takes back, the attenuation
        rule read in reverse: a workspace's admin takes back rights at that
        workspace only. A grant the actor does not hold is a missing subject.
        Grants are read fresh on every act, so the next act of an open
        session is already refused.
        """
        grants = _distinct_grants(grants)
        scopes = {grant.scope_id for grant in grants}
        held = self._authorize_at_scopes(acting, act="actors.revoke", scopes=scopes)
        self._require_registered(actor_id)
        effective = self.permissions(acting.id)
        for grant in grants:
            if not self._grant_coverage(effective, grant)[0]:
                raise GateRefusal(
                    f"actor {acting.id!r} may not take back a grant it does not "
                    f"hold: {grant.act}:{grant.effect}@{grant.scope_id}"
                )
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self._authorize_at_scopes(
                acting,
                act="actors.revoke",
                scopes=scopes,
                connection=connection,
                held=held,
            )
            for grant in grants:
                removed = connection.execute(
                    "DELETE FROM grants "
                    "WHERE actor_id=? AND act=? AND scope_id=? AND effect=?",
                    (actor_id, grant.act, grant.scope_id, grant.effect),
                )
                if removed.rowcount == 0:
                    connection.rollback()
                    raise LookupError(
                        f"actor {actor_id} holds no grant "
                        f"{grant.act}:{grant.effect}@{grant.scope_id}"
                    )
            target = connection.execute(
                "SELECT * FROM actors WHERE id=?", (actor_id,)
            ).fetchone()
            self._record_actor_act(
                connection,
                acting,
                actor_id=actor_id,
                act="actors.revoke",
                reason=reason,
                facts=_actor_facts(target),
                authz=authz[min(scopes)],
                revoked_grants=[
                    grant.model_dump(mode="json", include={"act", "scope_id", "effect"})
                    for grant in grants
                ],
            )
            connection.commit()

    def ensure_permission_template(
        self,
        acting: Actor,
        *,
        name: str,
        rights: dict[str, GrantEffect],
        reason: str,
    ) -> PermissionTemplate:
        """Define a named set of rights, or verify the one on file.

        Kept as one role="permission-template" manifest, the record of who
        named it, when and why. Defining one hands nobody anything, so it is
        governed by who may grant at the root; giving it is an ordinary grant
        or mint of its ``at(scope)``. Converges creation, never content (ADR
        0015): other rights under a taken name refuse.
        """
        if re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) is None:
            raise ValueError(
                f"template name must be lowercase words joined by hyphens: {name!r}"
            )
        if not rights:
            raise ValueError("a permission template names at least one right")
        wanted = PermissionTemplate(name=name, rights=rights)
        held = self.authorize(acting, act="actors.grant", perform_only=True)
        with self.borrow() as connection:
            # A right sp does not know could never be given: refuse it when named, not when given.
            self._require_known_acts(connection, set(rights))
        subject = format_address("permission-template", name)
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            standing = self._permission_template(connection, name)
            if standing is not None:
                connection.rollback()
                if standing != wanted:
                    raise ValueError(
                        f"permission template {name!r} already names other rights; "
                        "a template is never revised, name a new one"
                    )
                return standing
            authz = self.authorize(
                acting,
                act="actors.grant",
                perform_only=True,
                connection=connection,
                held=held,
            )
            self._store_manifest(
                connection,
                subject=subject,
                role="permission-template",
                state={"name": name, "rights": dict(sorted(rights.items())), "reason": reason},
                materials=[],
                provenance=[],
                principal=acting.id,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            connection.commit()
        return wanted

    def permission_template(self, name: str) -> PermissionTemplate:
        with self.borrow() as connection:
            template = self._permission_template(connection, name)
        if template is None:
            raise LookupError(f"permission template is not defined: {name!r}")
        return template

    def permission_templates(self) -> list[PermissionTemplate]:
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM manifests WHERE role='permission-template' "
                "ORDER BY subject"
            ).fetchall()
        return [self._as_permission_template(self._manifest(row)) for row in rows]

    def _permission_template(
        self, connection: sqlite3.Connection, name: str
    ) -> PermissionTemplate | None:
        row = connection.execute(
            "SELECT * FROM manifests WHERE role='permission-template' AND subject=?",
            (format_address("permission-template", name),),
        ).fetchone()
        return None if row is None else self._as_permission_template(self._manifest(row))

    @staticmethod
    def _as_permission_template(manifest: Any) -> PermissionTemplate:
        return PermissionTemplate(
            name=manifest.state["name"], rights=manifest.state["rights"]
        )

    def ensure_act(self, acting: Actor, *, name: str, reason: str) -> HostAct:
        """Declare an act of the host's own, or verify the one on file.

        sp never performs a host act; it keeps it, grants it and answers
        ``may`` for it like one of its own. The declarer holds it at the root
        from the same transaction, so attenuation hands it on by the ordinary
        doors (a template given at a workspace included). Naming a new right is
        handing out authority at the root, so it is governed by ``actors.grant``
        there; and since it is the one grant sp writes to its own giver (a birth
        of authority, like the operator's bundle at init), only the root
        operator declares. Kept as one role="act" manifest; converges creation
        (ADR 0015).
        """
        if acting.sponsor is not None or acting.role != "operator":
            raise GateRefusal(
                "declaring an act is the root operator's: it is the one grant sp "
                "writes to its own giver"
            )
        if (
            re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*(\.[a-z0-9]+(-[a-z0-9]+)*)+", name) is None
            or name.split(".", 1)[0] in NATIVE_FAMILIES
        ):
            raise ValueError(
                f"a host act is dotted lowercase words under a family of the host's own, "
                f"never one of sp's ({', '.join(sorted(NATIVE_FAMILIES))}): {name!r}"
            )
        held = self.authorize(acting, act="actors.grant", perform_only=True)
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            standing = self._host_act(connection, name)
            if standing is not None:
                connection.rollback()
                return standing
            authz = self.authorize(
                acting,
                act="actors.grant",
                perform_only=True,
                connection=connection,
                held=held,
            )
            self._store_manifest(
                connection,
                subject=format_address("act", name),
                role="act",
                state={"name": name, "reason": reason},
                materials=[],
                provenance=[],
                principal=acting.id,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            connection.execute(
                "INSERT INTO grants (actor_id, act, scope_id, effect, expires_at, attributes) "
                "VALUES (?, ?, ?, 'perform', NULL, '{}') ON CONFLICT DO NOTHING",
                (acting.id, name, ROOT_SCOPE),
            )
            connection.commit()
        return HostAct(name=name, reason=reason)

    def host_acts(self) -> list[HostAct]:
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM manifests WHERE role='act' ORDER BY subject"
            ).fetchall()
        return [HostAct(**self._manifest(row).state) for row in rows]

    def _host_act(self, connection: sqlite3.Connection, name: str) -> HostAct | None:
        row = connection.execute(
            "SELECT * FROM manifests WHERE role='act' AND subject=?",
            (format_address("act", name),),
        ).fetchone()
        return None if row is None else HostAct(**self._manifest(row).state)

    def _require_known_acts(self, connection: sqlite3.Connection, acts: set[str]) -> None:
        unknown = sorted(act for act in acts if act not in ACTS and self._host_act(connection, act) is None)
        if unknown:
            raise ValueError(
                f"unknown act: {', '.join(unknown)}; a host's own act is declared first (acts.ensure)"
            )

    def rights(self, acting: Actor, *, scope: str) -> dict[str, GrantEffect]:
        """Every act ``acting`` may perform or propose at ``scope``, each as
        ``may`` answers it: what a screen draws its buttons from, in one read."""
        acts = sorted({grant.act for grant in self.permissions(acting.id)})
        return {
            act: effect
            for act in acts
            if (effect := self.may(acting, act=act, scope=scope)) is not None
        }

    def may(self, acting: Actor, *, act: str, scope: str) -> GrantEffect | None:
        """What ``acting`` may do with ``act`` at ``scope``, as the PDP that
        guards sp's own verbs answers it now: perform it, only propose it, or
        nothing (None). Read fresh each time, so a grant taken back answers at
        once; the human hand is applied as for sp's own acts."""
        response = self._evaluate(
            self._authorization_request(
                acting, act=act, subject="gate", resource_type="gate", scope=scope
            )
        )
        if response.decision:
            return "perform"
        return "propose" if response.context.get("reason") == "approval_required" else None

    def set_policy(
        self, acting: Actor, *, act: str, scope: str, four_eyes: bool, reason: str
    ) -> Policy:
        """Turn the four-eyes demand on or off for one act at one scope.

        With it on, whoever resolves a Decision for ``act`` at ``scope`` (or
        anywhere beneath it, unless a nearer policy says otherwise) must be
        someone other than the actor that proposed it. Changing the demand is
        itself a gated, human-hand act and leaves a chained role="policy"
        manifest, so what the gate demanded, when, and why reads back off the
        record. The version rises by one on every change; ``human_hand``
        stays exactly as it stood — this door speaks about four-eyes only.
        """
        with self.borrow() as connection:
            self._require_known_acts(connection, {act})
        held = self.authorize(
            acting,
            act="policies.set",
            subject=act,
            resource_type="policy",
            scope=scope,
            perform_only=True,
        )
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="policies.set",
                subject=act,
                resource_type="policy",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=held,
            )
            standing = connection.execute(
                "SELECT human_hand, version FROM act_policies "
                "WHERE act=? AND scope_id=?",
                (act, scope),
            ).fetchone()
            # A first policy at this scope keeps the human hand the nearest
            # policy above it demands: the nearest policy governs whole, so
            # a workspace's four-eyes must not drop the root's human hand.
            governing = standing or next(
                (
                    found
                    for node in _scope_chain(connection, scope)
                    if (
                        found := connection.execute(
                            "SELECT human_hand FROM act_policies "
                            "WHERE act=? AND scope_id=?",
                            (act, node),
                        ).fetchone()
                    )
                    is not None
                ),
                None,
            )
            human_hand = (
                bool(governing["human_hand"]) if governing is not None else False
            )
            version = str(
                int(
                    str(standing["version"])
                    if standing is not None
                    else POLICY_VERSION
                )
                + 1
            )
            connection.execute(
                "INSERT INTO act_policies "
                "(act, scope_id, human_hand, four_eyes, version) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (act, scope_id) DO UPDATE SET "
                "four_eyes=excluded.four_eyes, version=excluded.version",
                (act, scope, int(human_hand), int(four_eyes), version),
            )
            # The chain is per act AT this scope: the subject is the scope, so
            # several acts share it and only the same act's line continues.
            previous = next(
                (
                    str(row["id"])
                    for row in connection.execute(
                        "SELECT * FROM manifests WHERE role='policy' AND subject=? "
                        "ORDER BY created_at DESC, rowid DESC",
                        (scope,),
                    ).fetchall()
                    if self._manifest(row).state.get("act") == act
                ),
                None,
            )
            self._store_manifest(
                connection,
                subject=scope,
                role="policy",
                state={
                    "act": act,
                    "scope": scope,
                    "four_eyes": four_eyes,
                    "human_hand": human_hand,
                    "version": version,
                    "reason": reason,
                },
                materials=[],
                provenance=(
                    []
                    if previous is None
                    else [ProvenanceEdge(relation="parent", target=previous)]
                ),
                principal=acting.id,
                scope_id=scope,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=created_at,
                legacy_id=None,
            )
            connection.commit()
        return Policy(
            act=act,
            scope_id=scope,
            human_hand=human_hand,
            four_eyes=four_eyes,
            version=version,
        )

    def mint_actor(
        self,
        acting: Actor,
        *,
        name: str,
        kind: ActorKind,
        grants: list[Grant],
        expires_at: str | None = None,
        reason: str,
    ) -> IssuedActor:
        grants = _distinct_grants(grants)
        # Minted where its grants land: a workspace's admin adds people at that
        # workspace; an actor minted with no grants is the root's act.
        scopes = {item.scope_id for item in grants}
        held = self._authorize_at_scopes(acting, act="actors.mint", scopes=scopes)
        effective_grants = self.permissions(acting.id)
        excess = sorted(
            (item for item in grants if self._is_excess_grant(effective_grants, item)),
            key=lambda item: (item.act, item.scope_id, item.effect),
        )
        if excess:
            rendered = ", ".join(
                f"{item.act}:{item.effect}@{item.scope_id}" for item in excess
            )
            raise GateRefusal(
                f"actor {acting.id!r} requested excess grants: {rendered}"
            )
        _require_safe_actor_name(name)
        actor_id = format_address("actor", uuid4().hex)
        created_at = utc_now()
        token = _mint_api_key()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self._authorize_at_scopes(
                acting,
                act="actors.mint",
                scopes=scopes,
                connection=connection,
                held=held,
            )[min(scopes or {ROOT_SCOPE})]
            try:
                connection.execute(
                    "INSERT INTO actors (id, name, kind, role, sponsor, expires_at, created_at) VALUES (?, ?, ?, 'minted', ?, ?, ?)",
                    (actor_id, name, kind, acting.id, expires_at, created_at),
                )
                connection.execute(
                    "INSERT INTO actor_keys (token_hash, actor_id) VALUES (?, ?)",
                    (_token_hash(token), actor_id),
                )
                connection.executemany(
                    "INSERT INTO grants (actor_id, act, scope_id, effect, expires_at, attributes) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        (
                            actor_id,
                            item.act,
                            item.scope_id,
                            item.effect,
                            item.expires_at,
                            _canonical(item.attributes),
                        )
                        for item in grants
                    ),
                )
                self._record_actor_act(
                    connection,
                    acting,
                    actor_id=actor_id,
                    act="actors.mint",
                    reason=reason,
                    facts={
                        "id": actor_id,
                        "name": name,
                        "kind": kind,
                        "role": "minted",
                        "sponsor": acting.id,
                        "expires_at": expires_at,
                    },
                    authz=authz,
                    grants=[item.model_dump(mode="json") for item in grants],
                )
                connection.commit()
            except sqlite3.IntegrityError as error:
                connection.rollback()
                raise ValueError(
                    f"actor name is already registered: {name!r}"
                ) from error
        actor = Actor(
            id=actor_id,
            name=name,
            kind=kind,
            role="minted",
            sponsor=acting.id,
            expires_at=expires_at,
            created_at=created_at,
        )
        return IssuedActor(actor=actor, key=token)

    def renew_key(self, acting: Actor, *, actor_id: str, reason: str) -> IssuedActor:
        """Replace an actor's key; the old one signs nobody in from this commit on.

        Its holder holds the actor's grants, so each must be one ``acting`` could mint where it lands."""
        token = _mint_api_key()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM actors WHERE id=?", (actor_id,)
            ).fetchone()
            if row is None:
                raise LookupError(f"actor is not registered: {actor_id}")
            target = self._actor(connection, row)
            if target.sponsor is None and (
                acting.sponsor is not None or acting.role != "operator"
            ):
                raise GateRefusal(
                    "an actor with no Sponsor gets a new key from the root operator only"
                )
            grants = [
                Grant(
                    act=held["act"],
                    scope_id=held["scope_id"],
                    effect=held["effect"],
                    expires_at=held["expires_at"],
                )
                for held in connection.execute(
                    "SELECT act, scope_id, effect, expires_at FROM grants WHERE actor_id=? "
                    "AND (expires_at IS NULL OR expires_at > ?)",
                    (actor_id, utc_now()),
                ).fetchall()
            ]
            effective = self.permissions(acting.id)
            if any(self._is_excess_grant(effective, grant) for grant in grants):
                raise GateRefusal(
                    f"actor {acting.id!r} may not renew the key of {actor_id!r}: "
                    "it holds rights the acting actor does not"
                )
            scopes = {grant.scope_id for grant in grants}
            authz = self._authorize_at_scopes(
                acting, act="actors.mint", scopes=scopes, connection=connection
            )[min(scopes or {ROOT_SCOPE})]
            try:
                self._validate_credential(connection, target)
            except GateRefusal as error:
                raise ValueError(f"a new key would sign nobody in: {error}") from error
            connection.execute("DELETE FROM actor_keys WHERE actor_id=?", (actor_id,))
            connection.execute(
                "INSERT INTO actor_keys (token_hash, actor_id) VALUES (?, ?)",
                (_token_hash(token), actor_id),
            )
            self._record_actor_act(
                connection,
                acting,
                actor_id=actor_id,
                act="actors.renew-key",
                reason=reason,
                facts=_actor_facts(row),
                authz=authz,
            )
            connection.commit()
        return IssuedActor(actor=target, key=token)

    def revoke_actor(self, acting: Actor, *, actor_id: str, reason: str) -> Actor:
        held = self.authorize(acting, act="actors.revoke")
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting, act="actors.revoke", connection=connection, held=held
            )
            standing = connection.execute(
                "SELECT * FROM actors WHERE id=?", (actor_id,)
            ).fetchone()
            if standing is None:
                # A typo'd id is a missing subject (404), never a conflict.
                raise LookupError(f"actor is not registered: {actor_id}")
            if standing["revoked_at"] is not None:
                # Revocation happens once; a second one would state a fact
                # the record already carries under a different reason.
                raise ValueError(
                    f"actor is already revoked: {actor_id} "
                    f"at {standing['revoked_at']}"
                )
            revoked_at = utc_now()
            connection.execute(
                "UPDATE actors SET revoked_at=? WHERE id=?", (revoked_at, actor_id)
            )
            row = connection.execute(
                "SELECT * FROM actors WHERE id=?", (actor_id,)
            ).fetchone()
            self._record_actor_act(
                connection,
                acting,
                actor_id=actor_id,
                act="actors.revoke",
                reason=reason,
                facts=_actor_facts(row),
                authz=authz,
                revoked_at=revoked_at,
            )
            connection.commit()
            actor = self._actor(connection, row)
        return actor

    def lineage(self, actor_id: str) -> list[str]:
        with self.borrow() as connection:
            return self._lineage(connection, actor_id)

    def attribution(self, connection: sqlite3.Connection, acting: Actor) -> Json:
        return {
            "by": acting.id,
            "scope_id": ROOT_SCOPE,
            "under": self._lineage(connection, acting.id),
        }

    @staticmethod
    def _lineage(connection: sqlite3.Connection, actor_id: str) -> list[str]:
        result: list[str] = []
        current = actor_id
        while True:
            row = connection.execute(
                "SELECT sponsor FROM actors WHERE id=?", (current,)
            ).fetchone()
            if row is None or row["sponsor"] is None:
                return result
            current = str(row["sponsor"])
            result.append(current)

    def list_actors(self) -> list[Actor]:
        with self.borrow() as connection:
            return [
                self._actor(connection, row)
                for row in connection.execute(
                    "SELECT * FROM actors ORDER BY seq"
                ).fetchall()
            ]

    def set_actor_alias(
        self, acting: Actor, *, actor_id: str, system: str, alias: str, reason: str
    ) -> Actor:
        held = self.authorize(
            acting, act="actors.alias", subject=actor_id, resource_type="actor"
        )
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="actors.alias",
                subject=actor_id,
                resource_type="actor",
                connection=connection,
                held=held,
            )
            target = connection.execute(
                "SELECT * FROM actors WHERE id = ?", (actor_id,)
            ).fetchone()
            if target is None:
                raise ValueError(f"actor is not registered: {actor_id}")
            try:
                connection.execute(
                    "INSERT INTO actor_aliases (actor_id, system, alias) VALUES (?, ?, ?) "
                    "ON CONFLICT (actor_id, system) DO UPDATE SET alias = excluded.alias",
                    (actor_id, system, alias),
                )
            except sqlite3.IntegrityError as error:
                # Re-aliasing THIS actor is the upsert above; the alias
                # belonging to a DIFFERENT actor in the same system is a
                # conflict (UNIQUE (system, alias)) — a 409, never a crash.
                raise ValueError(
                    f"alias is already registered in {system!r}: {alias!r}"
                ) from error
            self._record_actor_act(
                connection,
                acting,
                actor_id=actor_id,
                act="actors.alias",
                reason=reason,
                facts=_actor_facts(target),
                authz=authz,
                alias={"system": system, "alias": alias},
            )
            connection.commit()
            actor = self._actor(connection, target)
        return actor

    @staticmethod
    def _actor(connection: sqlite3.Connection, row: sqlite3.Row) -> Actor:
        aliases = {
            item["system"]: item["alias"]
            for item in connection.execute(
                "SELECT system, alias FROM actor_aliases WHERE actor_id = ? ORDER BY system",
                (row["id"],),
            ).fetchall()
        }
        return Actor(
            id=row["id"],
            name=row["name"],
            kind=row["kind"],
            role=row["role"],
            sponsor=row["sponsor"],
            expires_at=row["expires_at"],
            revoked_at=row["revoked_at"],
            aliases=aliases,
            created_at=row["created_at"],
        )
