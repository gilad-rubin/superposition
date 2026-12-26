"""Slice D falsifiers: the query seam, kind manifests, explore, typed pending."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from projects.handbook_demo import (
    demo_qa_space,
    kb_retrieval_space,
    load_serving_profile,
    page_index_space,
    split_serving_profile,
    synthetic_2026_pdf,
)
import sp
from scripts.handbook_demo_loop import add_index, upload as run_upload
from sp import ApprovalRequired, Conflict, Manifest, init_gate
from sp.records import (
    DecisionSchema,
    DecisionOptionSchema,
    KindColumn,
    KindManifest,
    RecordFilter,
)
from sp.local import InProcessGateServer

from tests.test_slice4 import (  # noqa: F401 — pytest fixtures
    World,
    memory_golden_handbook_world,
    memory_world,
)


def _operator(
    tmp_path: Path, gate_server: InProcessGateServer, *, name: str
) -> tuple[sp.Session, Any, sp.World]:
    data_dir = tmp_path / name
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    return world.login(bootstrap.credential), server, world


def test_w12_query_counts_match_a_hand_counted_fixture(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    gate, server, world = _operator(tmp_path, gate_server, name="query")
    try:
        gate.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)

        # Fixture: two knowledge bases, one product variant, one test set.
        kb_one = gate.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="kb-one",
            using="demo-qa",
            reason="kb one",
        )
        kb_two = gate.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="kb-two",
            using="demo-qa",
            reason="kb two",
        )
        variant = gate.instances.create(
            scope=sp.ROOT,
            kind="product-variant",
            name="variant",
            using="demo-qa",
            reason="variant",
        )
        goldens = gate.instances.create(
            scope=sp.ROOT,
            kind="test-set",
            name="goldens",
            using="demo-qa",
            reason="goldens",
        )
        for born in (kb_one, kb_two, variant, goldens):
            assert isinstance(born, Manifest)

        # The sanctioned resolve seam accepts an instance address and returns
        # the current immutable version, so clients never need a parallel
        # per-instance selection endpoint just to render version state.
        assert gate.resolve("knowledge-base/kb-one") == kb_one
        resolved_kb = gate.resolve("knowledge-base/kb-one")
        assert resolved_kb.state["documents"] == 0
        assert resolved_kb.state["status"] == "empty"
        assert {
            column.name for column in gate.kind("knowledge-base").columns
        } <= resolved_kb.state.keys()

        # Every instance list surface comes from one grammar.
        assert gate.query(RecordFilter(record="instance")).count == 4
        assert (
            gate.query(RecordFilter(record="instance", kind="knowledge-base")).count
            == 2
        )
        assert (
            gate.query(RecordFilter(record="instance", kind="product-variant")).count
            == 1
        )
        assert gate.query(RecordFilter(record="instance", kind="test-set")).count == 1
        assert gate.query(RecordFilter(record="instance", kind="missing")).count == 0

        # Sidebar-style counts: the same grammar counts records by role and status.
        instance_versions = gate.query(
            RecordFilter(record="manifest", role="instance-version")
        )
        assert instance_versions.count == 4
        resolutions = gate.query(RecordFilter(record="manifest", role="resolution"))
        assert resolutions.count >= 1

        # No decisions parked yet.
        assert gate.query(RecordFilter(record="decision")).count == 0
        assert gate.query(RecordFilter(record="decision", status="pending")).count == 0

        agent_registration = gate.actors.add(
            name="query-agent", kind="agent", role="agent", reason="slice-d agent"
        )
        agent = world.login(agent_registration.credential)
        with pytest.raises(ApprovalRequired) as parked:
            agent.instances.create(
                scope=sp.ROOT,
                kind="test-set",
                name="query-proposal",
                using="demo-qa",
                reason="give the decision plane a kind",
            )
        decision_id = parked.value.decision.id
        decision_rows = gate.query(
            RecordFilter(record="decision", kind="test-set", status="pending")
        )
        assert decision_rows.count == 1
        assert decision_rows.records[0].id == decision_id

        # A count which links to Pending must select the same actor-actionable
        # set as pending(), not every unresolved decision in the database.
        actionable = RecordFilter(
            record="decision",
            status="pending",
            actionable_by_viewer=True,
        )
        assert gate.query(actionable).count == len(gate.pending()) == 1
        assert agent.query(actionable).count == len(agent.pending()) == 0

        # Rows carry the discriminator and the domain kind honestly.
        kb_rows = gate.query(
            RecordFilter(record="instance", kind="knowledge-base")
        ).records
        assert {row.subject for row in kb_rows} == {"kb-one", "kb-two"}
        assert all(row.record == "instance" for row in kb_rows)
        assert all(row.kind == "knowledge-base" for row in kb_rows)

        # A subject filter narrows to one instance-version manifest.
        one = gate.query(
            RecordFilter(record="manifest", role="instance-version", subject="kb-one")
        )
        assert one.count == 1
        assert one.records[0].id == kb_one.id
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)


def test_w13_kind_manifests_are_seeded_declarations(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    gate, server, world = _operator(tmp_path, gate_server, name="kinds")
    try:
        # The seeded kinds carry family + door (layer arrived with wave 0013).
        knowledge_base = gate.kind("knowledge-base")
        assert knowledge_base.family == "state-backed"
        # Born-first (ADR 0013): the manifest points at the creation operation
        # the Host registers at boot.
        assert knowledge_base.creation_operation == "create-knowledge-base"
        assert gate.kind("product-variant").family == "config-backed"
        assert gate.kind("test-set").family == "document-payload"
        assert gate.kind("layer").family == "document-payload"
        assert {
            row.subject
            for row in gate.query(
                RecordFilter(record="manifest", role="kind-manifest")
            ).records
        } == {"knowledge-base", "layer", "product-variant", "test-set"}

        # A project registers a new kind; the manifest minted is a declaration.
        declaration = KindManifest(
            kind="journal",
            family="config-backed",
            columns=[
                KindColumn(name="title", label="Title", type="text"),
                KindColumn(name="entries", label="Entries", type="number"),
            ],
            lifecycle=["draft", "published"],
            actions=["instances.create"],
            decision_schemas=[
                # G7: hand-authored and graph-derived fit the same shape.
                DecisionSchema(
                    act="test-sets.retire-golden",
                    options=[
                        DecisionOptionSchema(
                            name="retire", label="Retire", effect="drop the case"
                        ),
                    ],
                    source="authored",
                ),
                DecisionSchema(
                    act="instances.upload",
                    options=[
                        DecisionOptionSchema(
                            name="replace", label="Replace", effect="supersede"
                        ),
                    ],
                    source="graph",
                ),
            ],
            outcome_vocabulary=["Cited", "Uncited", "No source", "Error"],
            creation_operation=None,
        )
        minted = gate.register_kind(declaration)
        assert isinstance(minted, Manifest)
        assert minted.role == "kind-manifest"
        assert minted.subject == "journal"
        assert gate.kind("journal") == declaration
        with pytest.raises(Conflict, match="kind is already registered: 'journal'"):
            gate.register_kind(
                declaration.model_copy(update={"lifecycle": ["incompatible"]})
            )

        # An instance of a registered kind is accepted; an unknown kind refuses.
        gate.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
        with pytest.raises(Conflict, match="kind is not registered"):
            gate.instances.create(
                scope=sp.ROOT,
                kind="unregistered",
                name="x",
                using="demo-qa",
                reason="r",
            )

        # A manifest smuggling a callable is refused at registration, named.
        with pytest.raises(
            (Conflict, ValueError), match=r"columns\[0\].render carries behavior"
        ):
            gate.register_kind(
                {
                    "kind": "bad",
                    "family": "config-backed",
                    "columns": [
                        {
                            "name": "c",
                            "label": "C",
                            "type": "text",
                            "render": (lambda row: row),
                        }
                    ],
                    "lifecycle": [],
                    "actions": [],
                    "decision_schemas": [],
                    "outcome_vocabulary": [],
                    "creation_operation": None,
                }
            )
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)


def _reachable_by_path(exploration) -> dict[str, object]:
    return {parameter.path: parameter for parameter in exploration.parameters}


def test_w14_a_second_index_widens_the_reachable_set(
    memory_world: World,  # noqa: F811
) -> None:
    world = memory_world
    world.operator.runnables.register(
        "kb-retrieval", space=kb_retrieval_space, scope=sp.ROOT
    )
    world.operator.runnables.register(
        "page-index", space=page_index_space, scope=sp.ROOT
    )
    address = "knowledge-base/handbook-kb"
    kind_manifest_before = world.operator.kind("knowledge-base")

    before = world.operator.explore(runnable="kb-retrieval", instance=address)
    assert before.instance == address
    assert before.version.startswith("sp://manifest/")
    params_before = _reachable_by_path(before)

    # The full strategy vocabulary is always shown; only "single" is reachable
    # with one index, so "hybrid" renders disabled rather than missing.
    strategy = params_before["strategy"]
    assert strategy.options == ["single", "hybrid"]
    assert strategy.reachable == ["single"]
    assert params_before["index"].reachable == ["default"]
    # Ungated numeric bounds ride the same event, reachable unrestricted.
    limit = params_before["limit"]
    assert limit.minimum == 1 and limit.maximum == 20
    assert limit.reachable is None

    # Add a second index — no manifest edit anywhere.
    add_index(
        world.operator.instances.select(address),
        using="page-index",
        name="alternate",
        values={"embedder": "local-b"},
        reason="prepare a second local index",
        bridge=world.bridge,
    )

    after = world.operator.explore(runnable="kb-retrieval", instance=address)
    # Same version pin: the instance did not move; only its bindings widened.
    assert after.version == before.version
    assert world.operator.kind("knowledge-base") == kind_manifest_before
    params_after = _reachable_by_path(after)
    assert params_after["index"].reachable == ["alternate", "default"]
    assert params_after["strategy"].reachable == ["single", "hybrid"]
    assert params_after["strategy"].options == ["single", "hybrid"]


def test_w15_pending_projects_typed_items_with_option_effects(
    memory_world: World,  # noqa: F811
) -> None:
    world = memory_world

    # A different kind may declare the same act with different effects. The
    # pending projection must bind by the Decision's kind, not whichever schema
    # sorts first in the registry.
    world.operator.register_kind(
        KindManifest(
            kind="aaa-shadow",
            family="config-backed",
            decision_schemas=[
                DecisionSchema(
                    act="instances.upload",
                    options=[
                        DecisionOptionSchema(
                            name="replace",
                            label="Wrong replacement",
                            effect="wrong kind effect",
                        )
                    ],
                )
            ],
        )
    )

    # (a) A same-title upload parks a schema-backed decision; its options carry
    # the effects declared by the knowledge-base kind manifest.
    parked = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="Support Ops - SLA credits and escalation.pdf",
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="propose the 2026 SLA edition",
        bridge=world.bridge,
    )
    assert parked.status == "parked"

    items = world.operator.pending()
    upload_item = next(item for item in items if item.act == "instances.upload")
    assert upload_item.decision == parked.decision
    assert upload_item.subject == "handbook-kb"
    assert "collision" in upload_item.sentence
    assert [option.name for option in upload_item.options] == [
        "replace",
        "keep-both",
        "archive-old",
    ]
    replace = next(o for o in upload_item.options if o.name == "replace")
    assert replace.effect == "supersede the colliding document"
    assert upload_item.binding_status == "exact"

    # (b) An agent-proposed create is modeled by no decision schema, yet the item
    # surfaces with its raw proposal payload — never dropped.
    with pytest.raises(ApprovalRequired) as park_envelope:
        world.agent.instances.create(
            scope=sp.ROOT,
            kind="test-set",
            name="agent-proposed-set",
            using="handbook-agent",
            values=split_serving_profile(load_serving_profile())[1],
            uses={"kb": world.expert.instances.select("knowledge-base/handbook-kb")},
            reason="agent proposes a curated set",
        )
    proposal = world.operator.decision(park_envelope.value.decision.id)
    operator_items = world.operator.pending()
    create_item = next(item for item in operator_items if item.decision == proposal.id)
    assert create_item.act == "instances.create"
    # A known act arrives TYPED; the payload round-trips the exact proposal.
    assert create_item.payload.model_dump(mode="json") == proposal.proposal.model_dump(
        mode="json"
    )
    assert [option.name for option in create_item.options] == ["create"]
    assert create_item.options[0].effect is None  # no schema, no invented effect
    assert create_item.sentence == "Create test-set/agent-proposed-set."


def test_w2_approval_required_names_the_real_parked_decision_on_the_wire(
    memory_world: World,  # noqa: F811
) -> None:
    world = memory_world

    with pytest.raises(ApprovalRequired) as parked:
        world.agent.instances.create(
            scope=sp.ROOT,
            kind="test-set",
            name="wire-parked-set",
            using="handbook-agent",
            values=split_serving_profile(load_serving_profile())[1],
            uses={"kb": world.expert.instances.select("knowledge-base/handbook-kb")},
            reason="exercise the AARP park envelope",
        )

    assert parked.value.context is not None
    access_request = parked.value.context["access_request"]
    assert parked.value.context["reason"] == "approval_required"
    assert access_request["expires_at"] is None

    decision = world.operator.decision(access_request["id"])
    assert decision.id == access_request["id"]
    assert decision.status == "pending"
    assert decision.act == "instances.create"
    assert decision.subject == "wire-parked-set"
