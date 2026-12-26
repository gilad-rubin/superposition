"""V11 — the two-workspace journey, narrated as beats over one world (ADR 0003).

The six acceptance stories of PRD 0013, with Beacon / Atlas /
Dan / base-v7→v8 as the fixture names. S1–S5's falsifiers prove the wave's
mechanics in isolation; this journey tells the variants story end to end:
deterministic, keyless, green from a fresh world.

Beat order: Atlas's birth (story 4) is told first because stories 1–3
assert against the living two-workspace world — "0 atlas" needs an Atlas.
All six stories are present, labeled with their story numbers.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

import pytest
from hypster import HP
from sp import UpgradeProposal

from projects.handbook_demo import (
    HandbookSession,
    page_index_space,
    runbook_ingest_space,
    text_pdf_bytes,
)
import sp
from scripts.handbook_demo_loop import upload as run_upload
from sp import AuthorizationRefused, Manifest, init_gate
from sp.records import Grant
from sp.local import InMemoryBridge, InProcessGate, InProcessGateServer

ROOT = "sp://scope/root"

BEACON_DOCUMENTS = (
    "Ops routing runbook",
    "incident pathway",
    "outage report pathway",
    "repeat outage pathway",
)


@dataclass(frozen=True)
class RoutingPolicy:
    """The inert runtime a routing resolution constructs (journey-owned)."""

    instruction: str
    top_k: int
    escalation_threshold: int
    shift: str

    input_signature: ClassVar[dict[str, str]] = {"question": "str"}


def routing_space(hp: HP) -> RoutingPolicy:
    """The shared routing configuration space both workspaces resolve."""
    return RoutingPolicy(
        instruction=hp.text("follow the base runbook", name="instruction"),
        top_k=hp.int(5, name="top_k", min=1, max=5),
        escalation_threshold=hp.int(0, name="escalation_threshold", min=0, max=10),
        shift=hp.select(
            ["day", "night"], name="shift", default="day", options_only=True
        ),
    )


@dataclass
class JourneyWorld:
    data_dir: Path
    maya: HandbookSession
    maya_id: str
    process: InProcessGate
    bridge: InMemoryBridge
    sp_world: sp.World


@pytest.fixture
def journey_world(tmp_path: Path, gate_server: InProcessGateServer) -> JourneyWorld:
    data_dir = tmp_path / "two-workspace"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    maya = HandbookSession(sp_world, bootstrap.credential)
    world = JourneyWorld(
        data_dir=data_dir,
        maya=maya,
        maya_id=maya.me.actor.id,
        process=process,
        bridge=InMemoryBridge(project_name="two-workspace-journey"),
        sp_world=sp_world,
    )
    try:
        yield world
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


def _selected(manifest: Manifest) -> dict[str, object]:
    return {item.path: item.selected for item in manifest.parameters}


def _folded(manifest: Manifest) -> list[str]:
    return [
        edge.target for edge in manifest.provenance if edge.relation == "folded-layer"
    ]


def test_v11_two_workspace_journey(journey_world: JourneyWorld) -> None:
    maya = journey_world.maya
    bridge = journey_world.bridge

    # ------------------------------------------------------------------
    # The Beacon world: one workspace, two stations, a shared base that
    # has lived through seven versions, and a KB holding four documents.
    # ------------------------------------------------------------------
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    billing = maya.scopes.create(
        parent=beacon.id, path="billing", reason="the billing station"
    )
    maya_routing = maya.runnables.register("routing", space=routing_space, scope=sp.ROOT)
    maya.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )

    maya.layers.create(
        name="base-config",
        scope=ROOT,
        space="routing",
        overrides={"top_k": 5},
        reason="the shared base is born",
    )
    for width in (4, 5, 4, 5, 4):
        maya.layers.set(
            scope=ROOT,
            space="routing",
            overrides={"top_k": width},
            reason="the base evolves",
        )
    base_v7 = maya.layers.set(
        scope=ROOT,
        space="routing",
        overrides={"top_k": 3},
        reason="the seventh base version",
    )
    assert base_v7.version == 7
    maya.tags.move(base_v7, "prod", reason="release v7")

    beacon_v1 = maya.layers.create(
        name="beacon-config",
        scope=beacon.id,
        space="routing",
        overrides={"instruction": "cite the runbook name"},
        reason="the workspace-wide instruction",
    )
    ops_v1 = maya.layers.create(
        name="ops-config",
        scope=ops.id,
        space="routing",
        overrides={"escalation_threshold": 1},
        reason="the Ops routing layer",
    )
    assert ops_v1.version == 1
    maya.edges.track(
        scope=beacon.id,
        target="layer/base-config@prod",
        reason="shared config tracks the base",
    )

    beacon_kb = maya.instances.create(
        kind="knowledge-base",
        name="beacon-kb",
        using="runbook-ingest",
        reason="the Beacon knowledge base",
        scope=beacon.id,
    )
    assert isinstance(beacon_kb, Manifest)
    for title in BEACON_DOCUMENTS:
        upload = run_upload(
            maya.instances.select("knowledge-base/beacon-kb"),
            using="runbook-ingest",
            filename=f"{title}.pdf",
            content=text_pdf_bytes(
                [f"{title}. Beacon support guidance for the {title}."]
            ),
            meta={"station": "Ops"},
            reason=f"ingest the {title}",
            bridge=bridge,
        )
        assert upload.status == "applied"
    assert len(maya.list_documents("beacon-kb")) == len(BEACON_DOCUMENTS)

    # Dan — Beacon's Ops expert: he may edit the Ops routing layer and mint
    # inside the Beacon subtree, nothing anywhere else.
    dan_reg = maya.actors.add(
        reason="two-workspace journey",
        name="dan",
        kind="human",
        grants=[
            Grant(act="layers.set", scope_id=ops.id, effect="perform"),
            Grant(act="resolutions.mint", scope_id=beacon.id, effect="perform"),
        ],
    )
    dan = HandbookSession(journey_world.sp_world, dan_reg.credential)
    dan_routing = dan.runnable("routing", space=routing_space)

    # ------------------------------------------------------------------
    # Story 4 — Atlas is born from the Beacon template: structure +
    # edges + seeded values, zero content; its KB births empty-queryable.
    # ------------------------------------------------------------------
    template = maya.scopes.template(
        scope=beacon.id, reason="materialize the Beacon shape"
    )
    assert template.role == "scope-template"
    assert [entry.path for entry in template.scopes] == ["billing", "ops"]
    assert [(entry.kind, entry.name, entry.path) for entry in template.instances] == [
        ("knowledge-base", "beacon-kb", "")
    ]
    assert [(entry.name, entry.path, entry.overrides) for entry in template.layers] == [
        ("beacon-config", "", {"instruction": "cite the runbook name"}),
        ("ops-config", "ops", {"escalation_threshold": 1}),
    ]
    assert [
        (entry.target_name, entry.mode, entry.path) for entry in template.edges
    ] == [("base-config", "track", "")]
    # NEVER content: none of the four retained documents leaks into the
    # template — the state carries structure, kinds, edges, and seeds only.
    template_text = json.dumps(template.state)
    for title in BEACON_DOCUMENTS:
        assert title not in template_text

    atlas = maya.scopes.instantiate(
        template=template.id, parent=ROOT, path="atlas", reason="Atlas is born"
    )
    assert atlas.display_path == "/atlas"
    scope_paths = {item.display_path: item.id for item in maya.scopes.list()}
    assert {"/atlas", "/atlas/ops", "/atlas/billing"} <= set(scope_paths)
    assert [
        edge.target
        for edge in maya.resolve(atlas.id).provenance
        if edge.relation == "seeded-from"
    ] == [template.id]

    # Seeded values with provenance: the cloned workspace layer remembers
    # exactly which Beacon version seeded it.
    atlas_config = maya.instances.select("layer/atlas-config")
    assert atlas_config.instance.scope_id == atlas.id
    assert [
        edge.target
        for edge in atlas_config.version.provenance
        if edge.relation == "seeded-from"
    ] == [beacon_v1.id]
    assert (
        maya.instances.select("layer/atlas-ops-config").instance.scope_id
        == (scope_paths["/atlas/ops"])
    )
    fold_atlas_at_birth = maya.runnables["routing"].overrides(scope=atlas.id)
    assert fold_atlas_at_birth.values == {
        "top_k": 3,
        "instruction": "cite the runbook name",
    }

    # Edges carried their modes: Atlas starts by tracking the same base.
    atlas_edges = maya.edges.list(atlas.id)
    assert [(e.target, e.mode, e.selector) for e in atlas_edges] == [
        ("sp://layer/base-config", "track", "prod")
    ]
    cloned_edge_id = atlas_edges[0].id

    # The KB is born EMPTY-but-queryable: the source held four documents,
    # the clone answers the same queries with zero — one birth version,
    # no uploads, provenance = the template, not a run.
    assert maya.list_documents("atlas-kb") == []
    assert maya.list_uploads("atlas-kb") == []
    atlas_kb = maya.instances.select("knowledge-base/atlas-kb")
    assert atlas_kb.instance.scope_id == atlas.id
    history = atlas_kb.history()
    assert len(history) == 1
    assert [(e.relation, e.target) for e in history[0].provenance] == [
        ("seeded-from", template.id)
    ]

    # Atlas's owner arrives: rivka holds Atlas's edges, layers, and mints.
    rivka_reg = maya.actors.add(
        reason="two-workspace journey",
        name="rivka",
        kind="human",
        grants=[
            Grant(act="edges.create", scope_id=atlas.id, effect="perform"),
            Grant(act="edges.repoint", scope_id=atlas.id, effect="perform"),
            Grant(act="edges.upgrade", scope_id=atlas.id, effect="perform"),
            Grant(act="layers.create", scope_id=atlas.id, effect="perform"),
            Grant(act="resolutions.mint", scope_id=atlas.id, effect="perform"),
        ],
    )
    rivka = HandbookSession(journey_world.sp_world, rivka_reg.credential)
    rivka_routing = rivka.runnable("routing", space=routing_space)

    # ------------------------------------------------------------------
    # Story 1 — Dan changes the Ops routing layer: a recorded act at
    # beacon/ops, cascade changes only under that node, impact says
    # "2 Ops cases · 0 billing · 0 atlas", live serving unchanged
    # until Beacon's next ship.
    # ------------------------------------------------------------------
    ops_case_one = dan_routing.configure(scope=ops.id).resolution
    ops_case_two = dan_routing.configure(
        scope=ops.id, values={"shift": "night"}
    ).resolution
    billing_case = maya_routing.configure(scope=billing.id).resolution
    atlas_case = rivka_routing.configure(scope=atlas.id).resolution
    fold_billing_before = maya.runnables["routing"].overrides(scope=billing.id)
    fold_atlas_before = maya.runnables["routing"].overrides(scope=atlas.id)
    served_before = maya.resolve(ops_case_one.id)

    ops_v2 = dan.layers.set(
        scope=ops.id,
        space="routing",
        overrides={"escalation_threshold": 2},
        reason="Dan raises the Ops escalation bar",
    )
    assert ops_v2.version == 2
    assert ops_v2.principal == dan_reg.actor.id
    assert ops_v2.scope_id == ops.id
    assert ops_v2.authorization_decision is not None

    # The cascade changes only under beacon/ops.
    assert maya.runnables["routing"].overrides(scope=ops.id).values["escalation_threshold"] == 2
    assert maya.runnables["routing"].overrides(scope=billing.id) == (fold_billing_before)
    assert maya.runnables["routing"].overrides(scope=atlas.id) == fold_atlas_before

    # Impact: 2 Ops cases · 0 billing · 0 atlas.
    report = maya.impact(ops.id)
    assert report.layers == ["layer/ops-config"]
    assert {ops_case_one.id, ops_case_two.id} <= set(report.resolutions)
    assert billing_case.id not in report.resolutions
    assert atlas_case.id not in report.resolutions
    assert report.count == 2

    # Live serving is unchanged until Beacon's next ship: what was
    # minted is sealed — the layer edit reaches only the NEXT draft.
    assert maya.resolve(ops_case_one.id) == served_before
    next_draft = dan_routing.configure(scope=ops.id).resolution
    assert next_draft.id != ops_case_one.id
    assert next_draft.submitted["escalation_threshold"] == 2
    assert ops_v2.id in _folded(next_draft)

    # ------------------------------------------------------------------
    # Story 2 — a Beacon-wide instruction: every Beacon station's
    # next draft inherits; Atlas is untouched.
    # ------------------------------------------------------------------
    beacon_v2 = maya.layers.set(
        scope=beacon.id,
        space="routing",
        overrides={"instruction": "flag pre-2024 prices for review"},
        reason="a Beacon-wide instruction",
    )
    ops_draft = dan_routing.configure(scope=ops.id).resolution
    billing_draft = maya_routing.configure(scope=billing.id).resolution
    for draft in (ops_draft, billing_draft):
        assert draft.submitted["instruction"] == "flag pre-2024 prices for review"
        assert beacon_v2.id in _folded(draft)
    assert maya.runnables["routing"].overrides(scope=atlas.id) == fold_atlas_before
    atlas_draft = rivka_routing.configure(scope=atlas.id).resolution
    assert atlas_draft.submitted["instruction"] == "cite the runbook name"

    # ------------------------------------------------------------------
    # Story 3 — base v7→v8: Beacon (tracking) inherits into its next
    # draft; Atlas (pinned v7) receives a parked upgrade suggestion its
    # owner decides.
    # ------------------------------------------------------------------
    # Atlas opts out of automatic movement: the per-edge opt-out is
    # edges.repoint (P9) — the SAME edge row now pins; the mode change is
    # its own transition record under rivka's authorship, never an
    # overwrite of the cloned edge's original authorship.
    repointed = rivka.edges.repoint(
        scope=atlas.id,
        target="layer/base-config@v7",
        reason="Atlas opts out of automatic movement",
    )
    assert repointed.proposal["edge"] == cloned_edge_id
    assert (repointed.proposal["from_mode"], repointed.proposal["to_mode"]) == (
        "track",
        "pin",
    )
    assert repointed.proposal["to_selector"] == base_v7.id
    assert [(e.id, e.mode, e.selector) for e in maya.edges.list(atlas.id)] == [
        (cloned_edge_id, "pin", base_v7.id)
    ]

    base_v8 = maya.layers.set(
        scope=ROOT,
        space="routing",
        overrides={"top_k": 2},
        reason="the base narrows",
    )
    assert base_v8.version == 8
    maya.tags.move(base_v8, "prod", reason="release v8")

    # Beacon inherits into its next draft — the tag it tracks moved.
    beacon_next = maya_routing.configure(scope=billing.id).resolution
    assert beacon_next.submitted["top_k"] == 2
    assert base_v8.id in _folded(beacon_next)

    # Atlas still folds the pinned v7, and its owner holds one parked
    # upgrade suggestion naming both versions and the diff of full pins.
    atlas_next = rivka_routing.configure(
        scope=atlas.id, values={"shift": "night"}
    ).resolution
    assert atlas_next.submitted["top_k"] == 3
    assert base_v7.id in _folded(atlas_next)
    suggestions = [
        item
        for item in maya.decisions.list()
        if item.act == "edges.upgrade" and item.status == "pending"
    ]
    assert len(suggestions) == 1
    suggestion = suggestions[0]
    assert suggestion.scope_id == atlas.id
    assert isinstance(suggestion.proposal, UpgradeProposal)
    assert suggestion.proposal.from_version == base_v7.id
    assert suggestion.proposal.to_version == base_v8.id
    assert suggestion.proposal.diff == {"top_k": {"from": 3, "to": 2}}
    assert suggestion.id in {item.decision for item in rivka.pending()}
    kept = rivka.decide(
        suggestion.id, option="keep", reason="Atlas validates before adopting v8"
    )
    assert kept.id == base_v7.id
    assert maya.decision(suggestion.id).status == "resolved"
    assert [(e.mode, e.selector) for e in maya.edges.list(atlas.id)] == [
        ("pin", base_v7.id)
    ]

    # ------------------------------------------------------------------
    # Story 5 — a variant needs different door behavior: Atlas chooses
    # config-space BRANCH values through its layer; a genuinely different
    # flow is a NEW registered operation — a visible fork on the record.
    # ------------------------------------------------------------------
    door_layer = rivka.layers.create(
        name="atlas-door",
        scope=atlas.id,
        space="runbook-ingest",
        overrides={"embedder": "local-b"},
        reason="Atlas chooses the alternate intake embedding",
    )
    atlas_door = (
        rivka.runnable("runbook-ingest", space=runbook_ingest_space)
        .configure(scope=atlas.id)
        .resolution
    )
    assert _selected(atlas_door)["embedder"] == "local-b"
    assert _selected(atlas_door)["embedding.seed"] == "handbook-local-b"
    assert _selected(atlas_door)["embedding.dimensions"] == 768
    assert _folded(atlas_door) == [door_layer.id]
    beacon_door = (
        maya.runnable("runbook-ingest", space=runbook_ingest_space)
        .configure(scope=beacon.id)
        .resolution
    )
    assert _selected(beacon_door)["embedder"] == "local-a"
    assert _selected(beacon_door)["embedding.seed"] == "handbook-local-a"
    assert _selected(beacon_door)["embedding.dimensions"] == 512

    # The fork is visible: a different flow never hides inside a branch —
    # it is registered, named, scoped, and listable (ADR 0006 §6).
    fork = maya.runnables.register(
        "atlas-intake", space=page_index_space, scope=atlas.id
    )
    assert fork.runnable.scope_id == atlas.id
    registry = {item.name: item.space_ref for item in maya.runnables.list()}
    assert "atlas-intake" in registry
    assert registry["atlas-intake"] != registry["runbook-ingest"]

    # ------------------------------------------------------------------
    # Story 6 — an ephemeral playground resolution cannot be tracked:
    # no name → no edge; the refusal names the rule.
    # ------------------------------------------------------------------
    playground = rivka_routing.configure(
        scope=atlas.id, values={"escalation_threshold": 9}
    ).resolution
    assert playground.id.startswith("sp://manifest/")
    with pytest.raises(AuthorizationRefused, match="no name → no edge"):
        rivka.edges.track(
            scope=atlas.id,
            target=playground.id,
            reason="a playground resolution cannot be tracked",
        )
