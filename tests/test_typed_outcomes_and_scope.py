"""T05 contract witnesses — typed outcomes (P4) + explicit scope (P5).

Everything here speaks the public `sp` SDK against the in-process gate (the
one seam), except the raw-wire assertions that pin the KEPT AARP envelope
and the death of the `Decision | Manifest` response union.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

import sp
from projects.handbook_demo import demo_qa_space
from sp import init_gate
from sp.records import Decision
from sp.local import InProcessGate, InProcessGateServer, mutating_headers
from sp.store import GateStore


@dataclass
class WitnessWorld:
    data_dir: Path
    operator: sp.Session  # maya — perform authority everywhere
    bot: sp.Session  # ingest-bot — propose-only on instances.create
    powerless: sp.Session  # zero grants (grants=[] mint)
    process: InProcessGate
    sp_world: sp.World


@pytest.fixture
def world(tmp_path: Path, gate_server: InProcessGateServer) -> WitnessWorld:
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    operator = sp_world.login(bootstrap.credential)
    bot = operator.actors.add(
        name="ingest-bot", kind="agent", role="agent", reason="t05 propose-only bot"
    )
    powerless = operator.actors.add(
        name="zero", kind="agent", grants=[], reason="t05 powerless actor"
    )
    operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    current = WitnessWorld(
        data_dir=data_dir,
        operator=operator,
        bot=sp_world.login(bot.credential),
        powerless=sp_world.login(powerless.credential),
        process=process,
        sp_world=sp_world,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


# ---------------------------------------------------------------------------
# Item 1 (HARD): the one-cell target's decision block, verbatim shape.
# ---------------------------------------------------------------------------


def test_the_one_cell_decision_block_runs_verbatim(world: WitnessWorld) -> None:
    maya = world.operator
    bot = world.bot
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon", reason="t05 witness scope"
    ).id

    caught: sp.ApprovalRequired | None = None
    try:
        bot.instances.create(kind="knowledge-base", name="handbook-kb",
                             using="demo-qa", scope=beacon, reason="…")
    except sp.ApprovalRequired as pending:
        caught = pending
        maya.decide(pending.decision, option="create", reason="…")

    assert caught is not None, "propose-only create must park"
    # pending.decision is a typed Decision — id, act, subject readable as
    # attributes, zero dict spelunking.
    decision = caught.decision
    assert isinstance(decision, Decision)
    assert decision.id.startswith("sp://decision/")
    assert decision.act == "instances.create"  # record vocabulary NOT renamed
    assert decision.subject == "handbook-kb"
    assert decision.scope_id == beacon
    # decide() applied the exact pre-minted candidate (W1 preserved).
    applied = maya.instances.select("knowledge-base/handbook-kb")
    assert applied.pin == decision.to_manifest
    assert maya.decision(decision.id).status == "resolved"


# ---------------------------------------------------------------------------
# Item 2: propose() ALWAYS parks — even with perform authority. Nothing
# applies until decide().
# ---------------------------------------------------------------------------


def test_propose_parks_even_for_perform_authority(world: WitnessWorld) -> None:
    maya = world.operator
    decision = maya.instances.propose(
        kind="knowledge-base",
        name="deliberate-kb",
        using="demo-qa",
        reason="state intent, wait for a decision",
        scope=sp.ROOT,
    )
    assert isinstance(decision, Decision)
    assert decision.status == "pending"
    # The write did not happen: the instance is not born.
    assert "deliberate-kb" not in {item.name for item in maya.instances.list()}
    with pytest.raises(sp.NotFound):
        maya.instances.select("knowledge-base/deliberate-kb")
    # decide() applies the exact pre-minted candidate the Decision binds.
    applied = maya.decide(decision, option="create", reason="apply the intent")
    assert applied.id == decision.to_manifest
    assert maya.instances.select("knowledge-base/deliberate-kb").pin == applied.id


def test_propose_by_a_propose_only_actor_returns_the_decision(
    world: WitnessWorld,
) -> None:
    decision = world.bot.instances.propose(
        kind="knowledge-base",
        name="bot-proposed-kb",
        using="demo-qa",
        reason="bot states intent",
        scope=sp.ROOT,
    )
    assert decision.status == "pending"
    assert decision.proposed_by_kind == "agent"


# ---------------------------------------------------------------------------
# Item 3: create() returns Manifest, always — parking is the exception path,
# never a union return.
# ---------------------------------------------------------------------------


def test_create_returns_a_manifest_for_perform_authority(
    world: WitnessWorld,
) -> None:
    applied = world.operator.instances.create(
        kind="knowledge-base",
        name="direct-kb",
        using="demo-qa",
        reason="perform authority applies directly",
        scope=sp.ROOT,
    )
    assert isinstance(applied, sp.Manifest)
    assert applied.role == "instance-version"
    # The SAME call under a propose-only actor is the exception path.
    with pytest.raises(sp.ApprovalRequired):
        world.bot.instances.create(
            kind="knowledge-base",
            name="parked-kb",
            using="demo-qa",
            reason="propose-only parks",
            scope=sp.ROOT,
        )


# ---------------------------------------------------------------------------
# Item 4: one witness per taxonomy class, through the public SDK.
# ---------------------------------------------------------------------------


def test_wrong_key_is_an_authentication_error_at_login(
    world: WitnessWorld,
) -> None:
    with pytest.raises(sp.AuthenticationError):
        world.sp_world.login(sp.Credential("sp_ak_not-a-real-key"))


def test_unauthorized_write_is_an_authorization_refusal(
    world: WitnessWorld,
) -> None:
    with pytest.raises(sp.AuthorizationRefused) as refused:
        world.powerless.instances.create(
            kind="knowledge-base",
            name="never-kb",
            using="demo-qa",
            reason="powerless actor writes",
            scope=sp.ROOT,
        )
    # Typed attributes; no context subscripting needed to act.
    assert refused.value.act == "instances.create" or "instances.create" in str(
        refused.value
    )


def test_stale_decision_is_a_stale_subject(world: WitnessWorld) -> None:
    maya = world.operator
    parked = maya.instances.propose(
        kind="knowledge-base",
        name="raced-kb",
        using="demo-qa",
        reason="park a birth",
        scope=sp.ROOT,
    )
    # The subject moves before the decision applies: a direct create wins.
    maya.instances.create(
        kind="knowledge-base",
        name="raced-kb",
        using="demo-qa",
        reason="the race winner",
        scope=sp.ROOT,
    )
    with pytest.raises(sp.StaleSubject) as stale:
        maya.decide(parked, option="create", reason="apply against a moved subject")
    assert stale.value.current is not None  # typed attribute names the mover
    assert "stale" in str(stale.value)


def test_missing_record_is_not_found(world: WitnessWorld) -> None:
    with pytest.raises(sp.NotFound):
        world.operator.instances.select("knowledge-base/does-not-exist")


def test_conflicting_write_is_a_conflict(world: WitnessWorld) -> None:
    for _ in range(1):
        world.operator.instances.create(
            kind="knowledge-base",
            name="dup-kb",
            using="demo-qa",
            reason="first write",
            scope=sp.ROOT,
        )
    with pytest.raises(sp.Conflict, match="already registered"):
        world.operator.instances.create(
            kind="knowledge-base",
            name="dup-kb",
            using="demo-qa",
            reason="second write conflicts",
            scope=sp.ROOT,
        )


def test_lost_birth_race_is_the_same_conflict(
    world: WitnessWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name taken AFTER the pre-check refuses like one taken before it.

    `create_instance` stages the birth (and its "is this name taken?" check)
    on its own connection, then inserts the row in a second transaction. A
    concurrent create that commits inside that window used to leave the loser
    hitting UNIQUE (kind, name) raw — a 500. Both orderings are one Conflict.
    """
    original = GateStore._stage_instance_birth
    raced_through_the_insert = False

    def stage_then_lose_the_race(self: GateStore, acting: object, **kwargs: object):
        birth, target, proposal = original(self, acting, **kwargs)
        if kwargs["name"] == "raced-birth-kb":
            # The winner commits between our pre-check and our INSERT.
            nonlocal raced_through_the_insert
            with self.borrow() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._register_instance(
                    connection,
                    name=str(kwargs["name"]),
                    kind=str(kwargs["kind"]),
                    birth_manifest=target.id,
                    current_manifest=target.id,
                    scope_id=str(kwargs["scope"]),
                    created_at="2026-08-10T00:00:00Z",
                )
                connection.commit()
            raced_through_the_insert = True
        return birth, target, proposal

    monkeypatch.setattr(
        GateStore, "_stage_instance_birth", stage_then_lose_the_race
    )
    # sp raises Conflict on 409 alone — a 500 arrives as a bare SpError.
    with pytest.raises(
        sp.Conflict,
        match="instance is already registered: knowledge-base/raced-birth-kb",
    ):
        world.operator.instances.create(
            kind="knowledge-base",
            name="raced-birth-kb",
            using="demo-qa",
            reason="the race loser",
            scope=sp.ROOT,
        )
    # The refusal came from the INSERT, not from a pre-check that saw the row.
    assert raced_through_the_insert


def test_duplicate_runnable_registration_is_a_conflict(world: WitnessWorld) -> None:
    # The fixture already registered demo-qa; the name is registered once.
    with pytest.raises(sp.Conflict, match="runnable is already registered"):
        world.operator.runnables.register(
            "demo-qa", space=demo_qa_space, scope=sp.ROOT
        )


def test_alias_taken_by_another_actor_is_a_conflict(world: WitnessWorld) -> None:
    maya = world.operator
    first = maya.actors.add(
        name="alias-holder", kind="agent", role="agent", reason="t05 alias holder"
    )
    second = maya.actors.add(
        name="alias-rival", kind="agent", role="agent", reason="t05 alias rival"
    )
    maya.set_actor_alias(
        first.actor.id, system="slack", alias="U0LOSER", reason="t05 alias claim"
    )
    # Re-aliasing the SAME actor is the upsert, not a conflict.
    maya.set_actor_alias(
        first.actor.id, system="slack", alias="U0LOSER", reason="t05 alias re-claim"
    )
    with pytest.raises(sp.Conflict, match="alias is already registered"):
        maya.set_actor_alias(
            second.actor.id,
            system="slack",
            alias="U0LOSER",
            reason="t05 alias rivalry",
        )


# ---------------------------------------------------------------------------
# Item 5 (HARD falsifier): every taxonomy class constructs and reprs cleanly
# with all optional fields absent — the context=None crash class is dead.
# ---------------------------------------------------------------------------


def test_every_taxonomy_class_survives_bare_construction() -> None:
    minimal_decision = Decision(
        id="sp://decision/x",
        act="instances.create",
        subject="kb",
        proposal={},
        status="pending",
        proposed_by="sp://actor/a",
        proposed_by_kind="agent",
        reason="r",
        created_at="now",
    )
    bare = [
        sp.SpError("boom"),
        sp.AuthenticationError("boom"),
        sp.AuthorizationRefused("boom"),
        sp.ApprovalRequired("boom", decision=minimal_decision),
        sp.StaleSubject("boom"),
        sp.NotFound("boom"),
        sp.Conflict("boom"),
    ]
    for error in bare:
        assert repr(error)
        assert str(error) == "boom"
        assert error.context is None
    refusal = sp.AuthorizationRefused("boom")
    assert (refusal.actor, refusal.act, refusal.scope, refusal.missing) == (
        None,
        None,
        None,
        None,
    )
    stale = sp.StaleSubject("boom")
    assert (stale.current, stale.pinned) == (None, None)
    assert all(isinstance(error, sp.SpError) for error in bare)


def test_gate_error_is_gone_from_the_public_surface() -> None:
    assert not hasattr(sp, "Gate" + "Error")
    assert not hasattr(sp.Session, "apply_" + "decision")
    assert hasattr(sp.Session, "decide")
    assert hasattr(sp.InstanceHandle, "decide")


# ---------------------------------------------------------------------------
# Item 6: the wire — the AARP refusal envelope is KEPT; the Decision|Manifest
# response union is dead (a create returns a Manifest body, a proposal
# returns a Decision body, a park is a 403 envelope).
# ---------------------------------------------------------------------------


def _draft_payload(session: sp.Session, *, name: str) -> dict[str, object]:
    operation = session.runnables["demo-qa"]
    from sp.mint import mint_resolution

    _runtime, draft = mint_resolution(
        operation.space, runnable="demo-qa", values=None
    )
    return {
        "name": name,
        "kind": "knowledge-base",
        "resolution": draft.model_dump(mode="json"),
        "reason": "wire witness",
        "scope": sp.ROOT,
        "folded_layers": [],
    }


def test_wire_park_speaks_the_kept_aarp_envelope(world: WitnessWorld) -> None:
    response = httpx.post(
        f"{world.process.url}/instances",
        headers=mutating_headers(world.bot),
        json=_draft_payload(world.bot, name="wire-parked"),
        timeout=10.0,
    )
    assert response.status_code == 403
    body = response.json()
    assert set(body) == {"decision", "context"}
    assert body["decision"] is False
    assert body["context"]["reason"] == "approval_required"
    access_request = body["context"]["access_request"]
    assert access_request["id"].startswith("sp://decision/")
    assert access_request["expires_at"] is None


def test_wire_create_returns_a_manifest_body_never_a_union(
    world: WitnessWorld,
) -> None:
    response = httpx.post(
        f"{world.process.url}/instances",
        headers=mutating_headers(world.operator),
        json=_draft_payload(world.operator, name="wire-applied"),
        timeout=10.0,
    )
    assert response.status_code == 200
    body = response.json()
    # Manifest shape — not a Decision: no decision-status field rides a
    # create response any more.
    assert body["role"] == "instance-version"
    assert "status" not in body
    assert "proposal" not in body


def test_wire_proposals_route_returns_a_decision_body(
    world: WitnessWorld,
) -> None:
    response = httpx.post(
        f"{world.process.url}/instances/proposals",
        headers=mutating_headers(world.operator),
        json=_draft_payload(world.operator, name="wire-proposed"),
        timeout=10.0,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending"
    assert body["act"] == "instances.create"


def test_wire_omitted_scope_is_a_422_and_writes_nothing(
    world: WitnessWorld,
) -> None:
    payload = _draft_payload(world.operator, name="wire-scopeless")
    del payload["scope"]
    before = world.operator.query(sp.RecordFilter()).count
    response = httpx.post(
        f"{world.process.url}/instances",
        headers=mutating_headers(world.operator),
        json=payload,
        timeout=10.0,
    )
    assert response.status_code == 422  # required field, refused pre-write
    assert world.operator.query(sp.RecordFilter()).count == before


# ---------------------------------------------------------------------------
# Item 8: scope= is required on writes; omission raises BEFORE any record is
# written; root is only the explicit sp.ROOT.
# ---------------------------------------------------------------------------


def test_omitting_scope_raises_before_any_record_is_written(
    world: WitnessWorld,
) -> None:
    maya = world.operator
    instances_before = {item.name for item in maya.instances.list()}
    records_before = maya.query(sp.RecordFilter()).count
    with pytest.raises(TypeError, match="scope"):
        maya.instances.create(
            kind="knowledge-base",
            name="scopeless-kb",
            using="demo-qa",
            reason="forgot the blast radius",
        )
    with pytest.raises(TypeError, match="scope"):
        maya.instances.propose(
            kind="knowledge-base",
            name="scopeless-kb",
            using="demo-qa",
            reason="forgot it again",
        )
    # runnables.register deliberately has no scope requirement: a runnable
    # name is a phone-book entry authorized at the registry root (the T04
    # one-cell registers without scope=); instance writes keep the law.
    assert {item.name for item in maya.instances.list()} == instances_before
    assert maya.query(sp.RecordFilter()).count == records_before


def test_root_is_reachable_only_as_the_exported_constant() -> None:
    assert sp.ROOT == "sp://scope/root"


# ---------------------------------------------------------------------------
# Item 9: session.at(scope) — immutable scoped views.
# ---------------------------------------------------------------------------


def test_at_scope_carries_the_scope_through_namespaced_writes(
    world: WitnessWorld,
) -> None:
    maya = world.operator
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon-view", reason="t05 view scope"
    ).id
    sch = maya.at(beacon)
    created = sch.instances.create(
        kind="knowledge-base",
        name="view-kb",
        using="demo-qa",
        reason="the view carries the scope",
    )
    assert created.scope_id == beacon
    layer = sch.layers.create(
        name="beacon-view-config",
        space="demo-qa",
        overrides={"top_k": 1},
        reason="the view carries the scope for layers too",
    )
    assert layer.scope_id == beacon
    updated = sch.layers.set(
        space="demo-qa",
        overrides={"top_k": 2},
        reason="and for layer updates",
    )
    assert updated.scope_id == beacon


def test_the_view_is_frozen_and_never_rebinds(world: WitnessWorld) -> None:
    maya = world.operator
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon-frozen", reason="t05 frozen scope"
    ).id
    sch = maya.at(beacon)
    assert sch.scope == beacon
    with pytest.raises(AttributeError, match="frozen"):
        sch.scope = sp.ROOT  # type: ignore[misc]
    with pytest.raises(RuntimeError, match="never rebinds"):
        sch.at(sp.ROOT)
    # Repeating scope= through a bound view refuses — the view carries it.
    with pytest.raises(TypeError, match="already carries"):
        sch.instances.create(
            kind="knowledge-base",
            name="double-scoped",
            using="demo-qa",
            reason="scope repeated through a view",
            scope=beacon,
        )


def test_the_base_session_is_unchanged_by_a_view(world: WitnessWorld) -> None:
    maya = world.operator
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon-base", reason="t05 base scope"
    ).id
    maya.at(beacon)  # taking a view must not rebind the base session
    with pytest.raises(TypeError, match="scope"):
        maya.instances.create(
            kind="knowledge-base",
            name="base-kb",
            using="demo-qa",
            reason="the base still requires scope",
        )
    landed = maya.instances.create(
        kind="knowledge-base",
        name="base-kb",
        using="demo-qa",
        reason="explicit scope on the base",
        scope=sp.ROOT,
    )
    assert landed.scope_id == sp.ROOT
