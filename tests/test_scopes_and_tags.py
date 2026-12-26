"""S1 falsifiers — the scope registry (V1), scope stamping (V2), named tags (V3).

V1/V2 run over a fresh minimal world; V3 rides the seeded handbook world whose
knowledge base already carries two real versions.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from projects.handbook_demo import demo_qa_space
import sp
from scripts.handbook_demo_loop import add_index, upload as run_upload
from sp import (
    ApprovalRequired,
    AuthorizationRefused,
    Conflict,
    Manifest,
    NotFound,
    RecordFilter,
    UploadProposal,
    init_gate,
)
from sp.records import Grant
from sp.local import (
    InProcessGate,
    InProcessGateServer,
    raw_api_key,
    session_credential,
)

from tests.test_slice4 import (
    World,
    memory_golden_handbook_world,
    memory_world,
)

__all__ = ["memory_golden_handbook_world", "memory_world"]

ROOT = "sp://scope/root"


@dataclass
class ScopedWorld:
    data_dir: Path
    maya: sp.Session
    maya_id: str
    process: InProcessGate
    sp_world: sp.World


@pytest.fixture
def scoped_world(tmp_path: Path, gate_server: InProcessGateServer) -> ScopedWorld:
    data_dir = tmp_path / "scoped"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    maya = sp_world.login(bootstrap.credential)
    world = ScopedWorld(
        data_dir=data_dir,
        maya=maya,
        maya_id=maya.me.actor.id,
        process=process,
        sp_world=sp_world,
    )
    try:
        yield world
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


def test_v1_scope_registry_create_rename_and_resolve(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya

    # scopes.create is a gated act; the record carries id, display path, parent.
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    assert beacon.id.startswith("sp://scope/")
    assert beacon.display_path == "/beacon"
    assert beacon.parent_id == ROOT
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    assert ops.display_path == "/beacon/ops"
    assert ops.parent_id == beacon.id

    # resolve("sp://scope/…") dereferences to the recorded scope fact.
    resolved = maya.resolve(ops.id)
    assert resolved.role == "scope"
    assert resolved.subject == ops.id
    assert resolved.state["segment"] == "ops"
    assert resolved.state["parent"] == beacon.id
    root_manifest = maya.resolve(ROOT)
    assert root_manifest.role == "scope"
    assert root_manifest.state["display_path"] == "/"

    # A grant and a parked decision join the beacon subtree before the rename.
    dan = maya.actors.add(
        reason="test: role-bundle actor", name="dan", kind="human", role="expert"
    )
    maya.grant(
        dan.actor.id,
        Grant(act="instances.create", scope_id=beacon.id, effect="perform"),
        reason="test: dan creates inside the Beacon scope",
    )
    noam = maya.actors.add(
        reason="test: role-bundle actor", name="noam", kind="agent", role="agent"
    )
    noam_gate = scoped_world.sp_world.login(noam.credential)
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    with pytest.raises(ApprovalRequired) as parked:
        noam_gate.instances.create(
            kind="knowledge-base",
            name="ops-kb",
            using="demo-qa",
            reason="agent proposes the Ops knowledge base",
            scope=ops.id,
        )
    decision_id = parked.value.decision.id
    before_decision = maya.decision(decision_id)
    assert before_decision.scope_id == ops.id
    before_grants = maya.permissions(dan.actor.id)
    before_query = maya.query(RecordFilter(scope=beacon.id))
    assert before_query.count > 0

    # V1 falsifier: renaming beacon changes no grant, record, or edge.
    renamed = maya.scopes.rename(
        scope=beacon.id, path="beacon-eu", reason="rebrand"
    )
    assert renamed.id == beacon.id
    assert renamed.display_path == "/beacon-eu"
    assert maya.permissions(dan.actor.id) == before_grants
    assert maya.decision(decision_id) == before_decision
    # Every record that joined before the rename still joins (the rename adds
    # its own scope record — a new fact, not a rewrite).
    after_query = maya.query(RecordFilter(scope=beacon.id))
    assert {row.id for row in before_query.records} <= {
        row.id for row in after_query.records
    }
    # Descendant display paths follow from the one edited field.
    assert {scope.id: scope.display_path for scope in maya.scopes.list()}[
        ops.id
    ] == "/beacon-eu/ops"
    # The rename itself is a recorded fact with who/why.
    rename_record = maya.resolve(beacon.id)
    assert rename_record.state["segment"] == "beacon-eu"
    assert rename_record.state["reason"] == "rebrand"
    assert rename_record.principal == scoped_world.maya_id

    # Creating a scope without authority at the parent refuses, naming the scope.
    dan_gate = scoped_world.sp_world.login(dan.credential)
    with pytest.raises(AuthorizationRefused, match="scopes.create"):
        dan_gate.scopes.create(
            parent=beacon.id, path="legal", reason="dan may not create scopes"
        )
    # Renaming is gated the same way (seeded to operator humans).
    with pytest.raises(AuthorizationRefused, match="scopes.rename"):
        dan_gate.scopes.rename(
            scope=beacon.id, path="dan-eu", reason="dan may not rename scopes"
        )


def test_v2_records_stamp_real_scopes_and_subtree_queries(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    atlas = maya.scopes.create(parent=ROOT, path="atlas", reason="onboard Atlas")

    # Runnables stamp a real scope id.
    runnable = maya.runnables.register(
        "demo-qa", space=demo_qa_space, scope=beacon.id
    )
    assert runnable.runnable.scope_id == beacon.id

    # Resolutions stamp the scope they were minted for.
    resolution = runnable.configure(scope=ops.id).resolution
    assert resolution.scope_id == ops.id

    # Instances and their version manifests stamp the scope.
    ops_kb = maya.instances.create(
        kind="knowledge-base",
        name="ops-kb",
        using="demo-qa",
        reason="the Ops knowledge base",
        scope=ops.id,
    )
    assert isinstance(ops_kb, Manifest)
    assert ops_kb.scope_id == ops.id
    ops_instance = maya.instances.select("knowledge-base/ops-kb").instance
    assert ops_instance.scope_id == ops.id
    atlas_kb = maya.instances.create(
        kind="knowledge-base",
        name="atlas-kb",
        using="demo-qa",
        reason="the Atlas knowledge base",
        scope=atlas.id,
    )
    assert isinstance(atlas_kb, Manifest)

    # Grants at a scope authorize the whole subtree beneath it — and nothing
    # beside it.
    dan = maya.actors.add(
        reason="test: delegated grants",
        name="dan",
        kind="human",
        grants=[
            Grant(act="instances.create", scope_id=beacon.id, effect="perform"),
            Grant(act="resolutions.mint", scope_id=beacon.id, effect="perform"),
        ],
    )
    dan_gate = scoped_world.sp_world.login(dan.credential)
    dan_kb = dan_gate.instances.create(
        kind="knowledge-base",
        name="ops-annex-kb",
        using="demo-qa",
        reason="dan creates inside his subtree",
        scope=ops.id,
    )
    assert isinstance(dan_kb, Manifest)
    with pytest.raises(AuthorizationRefused, match="instances.create") as refused:
        dan_gate.instances.create(
            kind="knowledge-base",
            name="atlas-annex-kb",
            using="demo-qa",
            reason="dan may not create at Atlas",
            scope=atlas.id,
        )
    assert atlas.id in str(refused.value)

    # A scope filter means the SUBTREE: ops records match at ops, beacon, root.
    ops_only = maya.query(RecordFilter(record="instance", scope=ops.id))
    assert {row.id for row in ops_only.records} == {
        "knowledge-base/ops-kb",
        "knowledge-base/ops-annex-kb",
    }
    subtree = maya.query(RecordFilter(record="instance", scope=beacon.id))
    assert {row.id for row in subtree.records} == {
        "knowledge-base/ops-kb",
        "knowledge-base/ops-annex-kb",
    }
    atlas_rows = maya.query(RecordFilter(record="instance", scope=atlas.id))
    assert {row.id for row in atlas_rows.records} == {"knowledge-base/atlas-kb"}
    everything = maya.query(RecordFilter(record="instance", scope=ROOT))
    assert {row.id for row in everything.records} == {
        "knowledge-base/ops-kb",
        "knowledge-base/ops-annex-kb",
        "knowledge-base/atlas-kb",
    }
    # Resolution manifests ride the same subtree grammar.
    ops_manifests = maya.query(
        RecordFilter(record="manifest", role="resolution", scope=beacon.id)
    )
    assert resolution.id in {row.id for row in ops_manifests.records}


def test_v2_query_refuses_an_unregistered_scope(
    scoped_world: ScopedWorld,
) -> None:
    """An unknown scope filter refuses loudly — silently returning an empty
    subtree would make a typo look like an empty world."""
    with pytest.raises(NotFound, match="scope is not registered"):
        scoped_world.maya.query(RecordFilter(scope="sp://scope/does-not-exist"))


def test_v2_instance_bound_decisions_live_at_the_instances_scope(
    scoped_world: ScopedWorld,
) -> None:
    """Golden admission and retirement decisions live at their test-set's
    scope: the decision row carries the scope, a grant AT that scope
    applies, and neither a sibling-workspace grant nor a workspace grant
    against a root instance leaks in. (The proposal is staged through the
    store seam — the public propose path reads its source trace from a
    real Phoenix, which is tier 1.)
    """
    from sp.records import AnswerTrace
    from sp.store import GateStore

    maya = scoped_world.maya
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    atlas = maya.scopes.create(parent=ROOT, path="atlas", reason="onboard Atlas")
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    resolution = maya.runnable("demo-qa", space=demo_qa_space).configure().resolution
    for name, scope in (("beacon-goldens", beacon.id), ("root-goldens", ROOT)):
        created = maya.instances.create(
            kind="test-set",
            name=name,
            using="demo-qa",
            reason="birth a regression set",
            scope=scope,
        )
        assert isinstance(created, Manifest)

    store = GateStore(scoped_world.data_dir)
    operator = store.actor_for_token(raw_api_key(maya))
    assert operator is not None

    def stage_proposal(instance: str) -> str:
        return store.propose_golden(
            operator,
            instance=instance,
            answer=AnswerTrace(
                trace_id="staged-trace",
                question="what is the price?",
                answer="the observed answer",
                resolution=resolution.id,
                content=[],
            ),
            expected_answer="Service credit 5 USD/seat by end of day",
            reason="stage one regression case",
        ).id

    dan = maya.actors.add(
        reason="test: delegated grants",
        name="dan",
        kind="human",
        grants=[
            Grant(
                act="test-sets.admit-golden",
                scope_id=beacon.id,
                effect="perform",
            ),
            Grant(
                act="test-sets.retire-golden",
                scope_id=beacon.id,
                effect="perform",
            ),
        ],
    )
    rivka = maya.actors.add(
        reason="test: delegated grants",
        name="rivka",
        kind="human",
        grants=[
            Grant(act="test-sets.admit-golden", scope_id=atlas.id, effect="perform")
        ],
    )
    dan_gate = scoped_world.sp_world.login(dan.credential)
    rivka_gate = scoped_world.sp_world.login(rivka.credential)

    # The decision row carries the instance's real scope.
    first = stage_proposal("beacon-goldens")
    assert maya.decision(first).scope_id == beacon.id

    # A sibling-workspace grant does not leak in.
    with pytest.raises(AuthorizationRefused, match="test-sets.admit-golden"):
        rivka_gate.instances.select("test-set/beacon-goldens").decide(
            first, option="approve", reason="rivka may not admit at Beacon"
        )

    # The expert granted AT the workspace scope admits there.
    admitted = dan_gate.instances.select("test-set/beacon-goldens").decide(
        first, option="approve", reason="dan admits at his workspace"
    )
    assert isinstance(admitted, Manifest)
    assert admitted.scope_id == beacon.id

    # His workspace grant does not cover the root test-set.
    root_proposal = stage_proposal("root-goldens")
    assert maya.decision(root_proposal).scope_id == ROOT
    with pytest.raises(AuthorizationRefused, match="test-sets.admit-golden"):
        dan_gate.instances.select("test-set/root-goldens").decide(
            root_proposal,
            option="approve",
            reason="a workspace grant must not cover root",
        )

    # Retirement rides the same scope.
    golden_id = maya.test_set(admitted.id).goldens[0].id
    retired = dan_gate.instances.select("test-set/beacon-goldens").retire_case(
        golden_id, reason="retire the staged case"
    )
    assert isinstance(retired, Manifest)
    retirements = [
        item for item in maya.decisions.list() if item.act == "test-sets.retire-golden"
    ]
    assert [item.scope_id for item in retirements] == [beacon.id]


def test_v2_upload_collision_decisions_live_at_the_kbs_scope(
    scoped_world: ScopedWorld,
) -> None:
    """The handbook same-title collision parks its decision at the
    knowledge base's scope, not at root (the propose_option_transition
    audit of the scope-stamp fix)."""
    from projects.handbook_demo import (
        HandbookSession,
        runbook_ingest_space,
        text_pdf_bytes,
    )
    from sp.local import InMemoryBridge

    maya = HandbookSession(scoped_world.sp_world, session_credential(scoped_world.maya))
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    maya.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    kb = maya.instances.create(
        kind="knowledge-base",
        name="beacon-kb",
        using="runbook-ingest",
        reason="the workspace knowledge base",
        scope=beacon.id,
    )
    assert isinstance(kb, Manifest)
    bridge = InMemoryBridge(project_name="upload-collision-scope")
    first = run_upload(
        maya.instances.select("knowledge-base/beacon-kb"),
        using="runbook-ingest",
        filename="sla runbook.pdf",
        content=text_pdf_bytes(["sla runbook. First edition."]),
        meta={"station": "Ops"},
        reason="ingest the first edition",
        bridge=bridge,
    )
    assert first.status == "applied"
    collided = run_upload(
        maya.instances.select("knowledge-base/beacon-kb"),
        using="runbook-ingest",
        filename="sla runbook.pdf",
        content=text_pdf_bytes(["sla runbook. Second edition."]),
        meta={"station": "Ops"},
        reason="ingest the same title again",
        bridge=bridge,
    )
    assert collided.status == "parked"
    assert collided.decision is not None
    assert maya.decision(collided.decision).scope_id == beacon.id


def test_v2_collision_candidates_are_minted_at_the_kbs_scope(
    scoped_world: ScopedWorld,
) -> None:
    """The parked collision's CANDIDATE manifests — not only its decision
    row — are authorized and stamped at the KB's scope: an uploader whose
    only instances.upload grant lives at the workspace scope uploads,
    parks, and applies the collision there (a root-evaluated authorization
    could not have let this actor act at all)."""
    from projects.handbook_demo import (
        HandbookSession,
        runbook_ingest_space,
        text_pdf_bytes,
    )
    from sp.local import InMemoryBridge

    maya = HandbookSession(scoped_world.sp_world, session_credential(scoped_world.maya))
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    maya.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    kb = maya.instances.create(
        kind="knowledge-base",
        name="beacon-kb",
        using="runbook-ingest",
        reason="the workspace knowledge base",
        scope=beacon.id,
    )
    assert isinstance(kb, Manifest)
    dan = maya.actors.add(
        reason="test: delegated grants",
        name="dan",
        kind="human",
        grants=[
            Grant(act="instances.upload", scope_id=beacon.id, effect="perform"),
            Grant(act="resolutions.mint", scope_id=ROOT, effect="perform"),
        ],
    )
    dan_gate = HandbookSession(scoped_world.sp_world, dan.credential)
    bridge = InMemoryBridge(project_name="collision-candidate-scope")
    first = run_upload(
        dan_gate.instances.select("knowledge-base/beacon-kb"),
        using="runbook-ingest",
        filename="sla runbook.pdf",
        content=text_pdf_bytes(["sla runbook. First edition."]),
        meta={"station": "Ops"},
        reason="ingest the first edition",
        bridge=bridge,
    )
    assert first.status == "applied"
    # The applied version manifest itself lives at the KB's scope.
    assert first.applied_version is not None
    applied = maya.resolve(first.applied_version)
    assert applied.scope_id == beacon.id
    assert applied.authorization_decision is not None

    collided = run_upload(
        dan_gate.instances.select("knowledge-base/beacon-kb"),
        using="runbook-ingest",
        filename="sla runbook.pdf",
        content=text_pdf_bytes(["sla runbook. Second edition."]),
        meta={"station": "Ops"},
        reason="ingest the same title again",
        bridge=bridge,
    )
    assert collided.status == "parked"
    assert collided.decision is not None
    decision = maya.decision(collided.decision)
    assert decision.scope_id == beacon.id
    assert isinstance(decision.proposal, UploadProposal)
    # Every candidate manifest carries the KB's scope and the receipt of
    # the authorization evaluated there.
    candidates = decision.proposal.option_targets
    assert set(candidates) == {"replace", "keep-both", "archive-old"}
    for target_id in candidates.values():
        candidate = maya.resolve(target_id)
        assert candidate.scope_id == beacon.id
        assert candidate.authorization_decision is not None

    # The workspace-granted owner applies through the same scope.
    resolved = dan_gate.instances.select("knowledge-base/beacon-kb").decide(
        collided.decision,
        option="replace",
        reason="replace with the second edition",
    )
    assert isinstance(resolved, Manifest)
    assert resolved.scope_id == beacon.id


def test_v2_index_and_seal_authorize_at_the_instances_scope(
    scoped_world: ScopedWorld,
) -> None:
    """add_index and seal_release are the same scope-authority class as the
    upload/decision paths: they must authorize at the target instance's /
    runnable's scope, not root. An actor granted the act ONLY at the
    workspace scope acts there; a root-evaluated authorization would refuse
    that actor entirely (subtree authority: a workspace grant does not reach
    up to root)."""
    from projects.handbook_demo import (
        HandbookSession,
        handbook_agent_space,
        page_index_space,
        runbook_ingest_space,
        text_pdf_bytes,
    )
    from sp.local import InMemoryBridge

    maya = HandbookSession(scoped_world.sp_world, session_credential(scoped_world.maya))
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    maya.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    maya.runnables.register("page-index", space=page_index_space, scope=sp.ROOT)
    maya.instances.create(
        kind="knowledge-base",
        name="beacon-kb",
        using="runbook-ingest",
        reason="the workspace knowledge base",
        scope=beacon.id,
    )
    # dan's ONLY index-class grants live at the workspace scope.
    dan = maya.actors.add(
        reason="test: delegated grants",
        name="dan",
        kind="human",
        grants=[
            Grant(act="instances.upload", scope_id=beacon.id, effect="perform"),
            Grant(act="instances.add-index", scope_id=beacon.id, effect="perform"),
            Grant(act="resolutions.mint", scope_id=ROOT, effect="perform"),
        ],
    )
    dan_gate = HandbookSession(scoped_world.sp_world, dan.credential)
    bridge = InMemoryBridge(project_name="index-scope")
    run_upload(
        dan_gate.instances.select("knowledge-base/beacon-kb"),
        using="runbook-ingest",
        filename="sla runbook.pdf",
        content=text_pdf_bytes(["sla runbook. First edition."]),
        meta={"station": "Ops"},
        reason="ingest the first edition",
        bridge=bridge,
    )
    # add_index authorizes at the KB's scope: dan (workspace-only grant) can
    # add an index. A root-evaluated check would 403 him.
    index = add_index(
        dan_gate.instances.select("knowledge-base/beacon-kb"),
        using="page-index",
        name="alternate",
        values={"embedder": "local-b"},
        reason="a second local index",
        bridge=bridge,
    )
    assert index.name == "alternate"

    # seal_release authorizes at the runnable's scope. A sealer granted
    # releases.seal ONLY at the workspace scope gets PAST authorization (and
    # fails later on release grounds); a root-evaluated check would refuse
    # with the human-operator message before reaching those grounds.
    maya.runnables.register(
        "beacon-agent", space=handbook_agent_space, scope=beacon.id
    )
    sealer = maya.actors.add(
        reason="test: delegated grants",
        name="rivka",
        kind="human",
        grants=[Grant(act="releases.seal", scope_id=beacon.id, effect="perform")],
    )
    sealer_gate = HandbookSession(scoped_world.sp_world, sealer.credential)
    with pytest.raises(Conflict) as sealed:
        sealer_gate.runnable("beacon-agent", space=handbook_agent_space).seal(
            profile="demo-workspace", reason="attempt the workspace seal"
        )
    # Past authorization: the failure is about the missing release, not the
    # human-operator refusal a root-scoped evaluation would have raised.
    assert "human operator" not in str(sealed.value)
    assert "profile instance is not registered" in str(sealed.value)


def test_v2_edited_and_retired_candidates_carry_their_gating_receipt(
    scoped_world: ScopedWorld,
) -> None:
    """The manifest an edited admission (and a retirement) produces
    carries the receipt of the authorization that actually gated it —
    evaluated at the test-set's scope for the applying actor: never the
    proposer's receipt, never None."""
    from sp.records import AnswerTrace
    from sp.store import GateStore

    maya = scoped_world.maya
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    resolution = maya.runnable("demo-qa", space=demo_qa_space).configure().resolution
    created = maya.instances.create(
        kind="test-set",
        name="beacon-goldens",
        using="demo-qa",
        reason="birth a regression set",
        scope=beacon.id,
    )
    assert isinstance(created, Manifest)
    store = GateStore(scoped_world.data_dir)
    operator = store.actor_for_token(raw_api_key(maya))
    assert operator is not None
    proposal = store.propose_golden(
        operator,
        instance="beacon-goldens",
        answer=AnswerTrace(
            trace_id="staged-trace",
            question="what is the price?",
            answer="the observed answer",
            resolution=resolution.id,
            content=[],
        ),
        expected_answer="Service credit 5 USD/seat by end of day",
        reason="stage one regression case",
    )
    dan = maya.actors.add(
        reason="test: delegated grants",
        name="dan",
        kind="human",
        grants=[
            Grant(
                act="test-sets.admit-golden",
                scope_id=beacon.id,
                effect="perform",
            ),
            Grant(
                act="test-sets.retire-golden",
                scope_id=beacon.id,
                effect="perform",
            ),
        ],
    )
    dan_gate = scoped_world.sp_world.login(dan.credential)

    # An EDITED apply mints a fresh candidate: it must carry the receipt
    # of dan's apply authorization, not the proposer's receipt.
    admitted = dan_gate.instances.select("test-set/beacon-goldens").decide(
        proposal.id,
        option="approve",
        reason="admit with a sharpened answer",
        edits={"expected_answer": "Service credit 5 USD/seat by end of day (standard)"},
    )
    assert isinstance(admitted, Manifest)
    assert admitted.scope_id == beacon.id
    resolved_decision = maya.decision(proposal.id)
    assert admitted.authorization_decision is not None
    assert (
        admitted.authorization_decision
        == resolved_decision.resolution_authorization_decision
    )
    assert (
        admitted.authorization_decision
        != resolved_decision.proposal_authorization_decision
    )

    # A retirement's candidate carries the receipt of the authorization
    # that gated the retire act, evaluated at the same scope.
    golden_id = maya.test_set(admitted.id).goldens[0].id
    retired = dan_gate.instances.select("test-set/beacon-goldens").retire_case(
        golden_id, reason="retire the staged case"
    )
    assert isinstance(retired, Manifest)
    retire_decision = next(
        item for item in maya.decisions.list() if item.act == "test-sets.retire-golden"
    )
    assert retired.authorization_decision is not None
    assert (
        retired.authorization_decision
        == retire_decision.proposal_authorization_decision
    )


def test_v3_named_tags_move_never_copy(memory_world: World) -> None:
    operator = memory_world.operator
    history = memory_world.expert.instances.select(
        "knowledge-base/handbook-kb"
    ).history()
    assert len(history) >= 2
    v1, v2 = history[0], history[1]

    # A tag move is a decision with who/why; two moves preserve both records.
    # The version RECORD is the ref (P9) — no address assembly at the call.
    first = operator.tags.move(
        v1,
        "approved",
        reason="first handbook approval",
    )
    assert first.status == "resolved"
    assert first.resolved_by is not None
    assert first.resolved_reason == "first handbook approval"
    assert (first.from_manifest, first.to_manifest) == (None, v1.id)
    # A str address in the one kind/name@selector grammar works the same.
    second = operator.tags.move(
        "knowledge-base/handbook-kb@v2",
        "approved",
        reason="second handbook approval",
    )
    assert (second.from_manifest, second.to_manifest) == (v1.id, v2.id)
    moves = [item for item in operator.decisions.list() if item.act == "tags.move"]
    assert [(item.from_manifest, item.to_manifest) for item in moves] == [
        (None, v1.id),
        (v1.id, v2.id),
    ]

    # kind/name@tag resolves through the tag record kind.
    assert operator.instances.select("knowledge-base/handbook-kb@approved").pin == v2.id
    # Resolving at each historical decision's time yields the version then
    # current — the tag moved, nothing was copied or rewritten.
    assert first.resolved_at is not None and second.resolved_at is not None
    assert (
        operator.instances.select(
            "knowledge-base/handbook-kb@approved", at=first.resolved_at
        ).pin
        == v1.id
    )
    assert (
        operator.instances.select(
            "knowledge-base/handbook-kb@approved", at=second.resolved_at
        ).pin
        == v2.id
    )

    # Moving a tag to where it already stands refuses — tags move, never copy.
    with pytest.raises(Conflict, match="already names"):
        operator.tags.move(
            "knowledge-base/handbook-kb@v2",
            "approved",
            reason="a no-op move must refuse",
        )
    # An unknown tag still refuses by name.
    with pytest.raises(NotFound, match="tag is not registered"):
        operator.instances.select("knowledge-base/handbook-kb@nightly")
    # A tag may not shadow the version selector grammar.
    with pytest.raises(Conflict, match="shadow a version selector"):
        operator.tags.move(
            "knowledge-base/handbook-kb@v2",
            "v7",
            reason="tags may not look like versions",
        )


def test_v4_scope_retire_is_soft_recorded_and_never_reborn(
    scoped_world: ScopedWorld,
) -> None:
    """A retired scope leaves the listing; its path can never be reborn."""
    maya = scoped_world.maya
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    assert ops.retired_at is None

    # No cascade: a parent with a live child refuses rather than sweeping it.
    with pytest.raises(Conflict, match="live children"):
        maya.scopes.retire(scope=beacon.id, reason="too early — ops is live")

    # A record stamped at the scope before the retirement, to prove reads stay.
    before = maya.query(RecordFilter(scope=ops.id))

    retired = maya.scopes.retire(scope=ops.id, reason="the Ops station closed")
    assert retired.id == ops.id
    assert retired.retired_at is not None

    # Off by default, present when asked for — never gone.
    assert ops.id not in {scope.id for scope in maya.scopes.list()}
    listed = {scope.id: scope for scope in maya.scopes.list(include_retired=True)}
    assert listed[ops.id].retired_at == retired.retired_at
    assert listed[ops.id].display_path == "/beacon/ops"

    # The segment stays taken: ensure does not resurrect it, it refuses.
    with pytest.raises(Conflict):
        maya.scopes.ensure(
            parent=beacon.id, path="ops", reason="the Ops station may not be reborn"
        )
    with pytest.raises(Conflict):
        maya.scopes.create(
            parent=beacon.id, path="ops", reason="nor born fresh under the path"
        )
    # Nor may a child be born beneath a retired parent.
    with pytest.raises(Conflict, match="parent scope is retired"):
        maya.scopes.create(
            parent=ops.id, path="routing", reason="a retired scope takes no children"
        )

    # The act is a chained scope manifest, like create and rename.
    record = maya.resolve(ops.id)
    assert record.role == "scope"
    assert record.subject == ops.id
    assert record.state["retired_at"] == retired.retired_at
    assert record.state["reason"] == "the Ops station closed"
    assert record.state["display_path"] == "/beacon/ops"
    assert record.principal == scoped_world.maya_id
    assert maya.verify_chain().valid

    # Append-only: records already stamped beneath the scope stay queryable.
    after = maya.query(RecordFilter(scope=ops.id))
    assert {row.id for row in before.records} <= {row.id for row in after.records}

    # Retiring twice refuses, and the root scope is never retirable.
    with pytest.raises(Conflict, match="already retired"):
        maya.scopes.retire(scope=ops.id, reason="a second retirement")
    with pytest.raises(Conflict, match="root scope cannot be retired"):
        maya.scopes.retire(scope=ROOT, reason="the root is not a station")

    # Now that its only child is retired, the parent may retire.
    parent_retired = maya.scopes.retire(
        scope=beacon.id, reason="Beacon offboarded"
    )
    assert parent_retired.retired_at is not None


def test_v4_scope_retire_refuses_an_actor_without_the_grant(
    scoped_world: ScopedWorld,
) -> None:
    """The falsifier: retire is a gated act, not a listing convenience."""
    maya = scoped_world.maya
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    dan = maya.actors.add(
        reason="test: role-bundle actor", name="dan", kind="human", role="expert"
    )
    dan_gate = scoped_world.sp_world.login(dan.credential)
    with pytest.raises(AuthorizationRefused, match="scopes.retire"):
        dan_gate.scopes.retire(
            scope=beacon.id, reason="dan may not retire scopes"
        )
    assert beacon.id in {scope.id for scope in maya.scopes.list()}
