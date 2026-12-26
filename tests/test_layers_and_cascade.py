"""S2 falsifiers — layer instances (V4), the mint-time cascade (V5), impact (V6)."""

from __future__ import annotations

from pathlib import Path

import pytest

from projects.handbook_demo import handbook_agent_space, demo_qa_space
from sp import AuthorizationRefused, Conflict, Manifest, SpError
from sp.local import raw_api_key
from sp.mint import mint_resolution

from tests.test_scopes_and_tags import ROOT, ScopedWorld, scoped_world
from tests.test_slice4 import (
    World,
    _prepare_handbook_world,
    memory_golden_handbook_world,
    memory_world,
)
from tests.test_slice5 import TARGET_VALUES, _ask_live, _mint_release_resolution

__all__ = ["memory_golden_handbook_world", "memory_world", "scoped_world"]

REPO = Path(__file__).resolve().parents[1]


def _workspace_world(world: ScopedWorld):
    maya = world.maya
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    billing = maya.scopes.create(
        parent=beacon.id, path="billing", reason="the billing station"
    )
    atlas = maya.scopes.create(parent=ROOT, path="atlas", reason="onboard Atlas")
    runnable = maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    return beacon, ops, billing, atlas, runnable


def test_v4_layer_is_a_registered_document_instance(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    beacon, ops, _billing, _atlas, _runnable = _workspace_world(scoped_world)

    # The layer kind is a seeded document-payload declaration.
    assert maya.kind("layer").family == "document-payload"

    # A layer is an ordinary registered instance: its version payload is the
    # frozen override document, attached to one scope node + one target space.
    version = maya.layers.create(
        name="beacon-config",
        scope=beacon.id,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="workspace-wide retrieval width",
    )
    assert version.role == "instance-version"
    assert version.kind == "layer"
    assert version.state["space"] == "demo-qa"
    assert version.version == 1
    assert version.scope_id == beacon.id
    handle = maya.instances.select("layer/beacon-config")
    assert handle.instance.scope_id == beacon.id
    assert handle.pin == version.id

    # A new override document is a new frozen version with parent provenance.
    second = maya.layers.set(
        scope=beacon.id,
        space="demo-qa",
        overrides={"top_k": 2},
        reason="narrow the width",
    )
    assert second.version == 2
    assert {edge.relation for edge in second.provenance} == {
        "birth-version",
        "parent",
    }
    assert maya.instances.select("layer/beacon-config").pin == second.id
    assert [item.id for item in handle.history()] == [version.id, second.id]

    # At most one layer per (node, space).
    with pytest.raises(Conflict, match="at most one layer"):
        maya.layers.create(
            name="beacon-config-duplicate",
            scope=beacon.id,
            space="demo-qa",
            overrides={},
            reason="a second layer for the same node and space must refuse",
        )
    # The same node may layer a different target space; the same space may
    # layer a different node.
    maya.runnables.register("demo-qa-alt", space=demo_qa_space, scope=ROOT)
    maya.layers.create(
        name="beacon-alt-config",
        scope=beacon.id,
        space="demo-qa-alt",
        overrides={},
        reason="another space at the same node",
    )
    maya.layers.create(
        name="ops-config",
        scope=ops.id,
        space="demo-qa",
        overrides={},
        reason="the same space at a deeper node",
    )
    # An unknown target space refuses loudly.
    with pytest.raises(Conflict, match="not a registered runnable"):
        maya.layers.create(
            name="mystery-layer",
            scope=beacon.id,
            space="no-such-space",
            overrides={},
            reason="an unknown space must refuse",
        )


def test_v4_synchronized_layer_births_cannot_both_win(
    scoped_world: ScopedWorld,
) -> None:
    """Two synchronized create_layer calls for one (node, space): exactly
    one wins, the loser refuses loudly, and exactly one layer exists —
    the uniqueness check and the writes are one atomic unit."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    maya = scoped_world.maya
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    barrier = threading.Barrier(2)

    def birth(name: str) -> Manifest:
        barrier.wait(timeout=10)
        return maya.layers.create(
            name=name,
            scope=ROOT,
            space="demo-qa",
            overrides={"top_k": 1},
            reason=f"synchronized birth {name}",
        )

    outcomes: list[tuple[str, object]] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(birth, name) for name in ("race-a", "race-b")]
        for future in futures:
            try:
                outcomes.append(("won", future.result()))
            except SpError as error:
                outcomes.append(("refused", error))
    assert sorted(kind for kind, _ in outcomes) == ["refused", "won"], outcomes
    refusal = next(item for kind, item in outcomes if kind == "refused")
    assert "at most one layer" in str(refusal)
    layers = [item for item in maya.instances.list() if item.kind == "layer"]
    assert len(layers) == 1
    assert len(maya.runnables["demo-qa"].overrides(scope=ROOT).layers) == 1


def test_v5_cascade_folds_at_mint_and_only_at_mint(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    beacon, ops, _billing, _atlas, runnable = _workspace_world(scoped_world)
    maya.layers.create(
        name="beacon-config",
        scope=beacon.id,
        space="demo-qa",
        overrides={"top_k": 3, "word_minimum_score": 1},
        reason="workspace defaults",
    )
    ops_v1 = maya.layers.create(
        name="ops-config",
        scope=ops.id,
        space="demo-qa",
        overrides={"top_k": 1},
        reason="the Ops team wants exactly one snippet",
    )

    # (a) The deeper (Ops) field beats the same workspace-layer field; (b) a
    # field no layer touches equals the base space default.
    minted = runnable.configure(scope=ops.id).resolution
    assert minted.submitted["top_k"] == 1
    assert minted.submitted["word_minimum_score"] == 1
    selected = {item.path: item.selected for item in minted.parameters}
    assert selected["top_k"] == 1
    assert selected["splitter"] == "words"  # untouched → base default
    workspace_pin = maya.instances.select("layer/beacon-config").pin
    assert [
        edge.target
        for edge in minted.provenance
        if edge.relation == "folded-layer"
    ] == [workspace_pin, ops_v1.id]
    assert minted.scope_id == ops.id

    # The fold read surface shows the same cascade.
    fold = maya.runnables["demo-qa"].overrides(scope=ops.id)
    assert fold.values == {"top_k": 1, "word_minimum_score": 1}
    assert fold.layers == [workspace_pin, ops_v1.id]

    # A caller value contradicting the cascade refuses loudly — whether the
    # owning layer is the deep one or a shallower one.
    with pytest.raises(Conflict, match="owned by the cascade"):
        runnable.configure(scope=ops.id, values={"top_k": 2}).resolution
    with pytest.raises(Conflict, match="owned by the cascade"):
        runnable.configure(scope=ops.id, values={"word_minimum_score": 0}).resolution
    # A caller value on a field no layer owns flows through as chosen.
    explicit = runnable.configure(scope=ops.id, values={"splitter": "words"}).resolution
    assert explicit.chosen["splitter"] == "words"

    # (c) The SAME call after ANY folded layer cuts a new version produces a
    # DIFFERENT resolution.
    ops_v2 = maya.layers.set(
        scope=ops.id,
        space="demo-qa",
        overrides={"top_k": 2},
        reason="the Ops team widens to two snippets",
    )
    reminted = runnable.configure(scope=ops.id).resolution
    assert reminted.id != minted.id
    assert [
        edge.target
        for edge in reminted.provenance
        if edge.relation == "folded-layer"
    ] == [workspace_pin, ops_v2.id]

    # A stale or missing fold claim refuses server-side — the fold happens at
    # mint, and the mint proves it.
    _value, draft = mint_resolution(
        demo_qa_space, runnable="demo-qa", values={"top_k": 2}
    )
    with pytest.raises(AuthorizationRefused, match="must fold its current cascade"):
        maya._mint_resolution(
            draft.model_dump(mode="json"), scope=ops.id, folded_layers=[ops_v1.id]
        )
    with pytest.raises(AuthorizationRefused, match="must fold its current cascade"):
        maya._mint_resolution(draft.model_dump(mode="json"), scope=ops.id)
    # A fold claim whose values were not actually minted refuses too.
    _value, forged = mint_resolution(
        demo_qa_space, runnable="demo-qa", values={"top_k": 1}
    )
    with pytest.raises(AuthorizationRefused, match="folded value"):
        maya._mint_resolution(
            forged.model_dump(mode="json"),
            scope=ops.id,
            folded_layers=[workspace_pin, ops_v2.id],
        )

    # A scope-less mint stays exactly what it was: base defaults, no fold.
    unscoped = runnable.configure().resolution
    assert unscoped.provenance == []
    assert {item.path: item.selected for item in unscoped.parameters}["top_k"] == 2


def test_v5_nothing_folds_at_serve_time_by_source() -> None:
    """The grep half of V5c: the cascade fold has exactly one server-side
    owner with two callers — the mint and the explicit fold read — and the
    serve path (releases, live deployments, the handbook client) contains
    no cascade reference at all."""
    store_source = "".join(
        path.read_text(encoding="utf-8")
        for path in sorted((REPO / "src" / "sp" / "store").glob("*.py"))
    )
    gate_source = (REPO / "src" / "sp" / "gate.py").read_text(encoding="utf-8")
    api_source = (REPO / "src" / "sp" / "api.py").read_text(encoding="utf-8")
    # One owner, one store-internal caller — and that caller is the mint.
    assert store_source.count("def fold_for_scope(") == 1
    assert store_source.count("self.fold_for_scope(") == 1
    mint_body = store_source.split("def mint_resolution(", 1)[1].split(
        "\n    def ", 1
    )[0]
    assert "self.fold_for_scope(" in mint_body
    # The service exposes the fold only as the explicit read endpoint.
    assert gate_source.count("fold_for_scope(") == 1
    # The client reads the fold through one public door, ``overrides``, and
    # folds only while drafting a mint (instance birth, configure).
    assert api_source.count('"/scopes/fold"') == 1
    assert api_source.count(".overrides(scope=") == 2
    # The serve path never folds: no handbook module references the
    # cascade — serving reads sealed resolutions and releases only.
    for serve_path in sorted(
        (REPO / "projects" / "handbook_demo").glob("*.py")
    ):
        source = serve_path.read_text(encoding="utf-8")
        assert "fold_for_scope" not in source, serve_path
        assert "folded_layers" not in source, serve_path


def test_v5_serve_path_reads_sealed_releases_after_a_layer_moves(
    memory_world: World,
) -> None:
    """The serve-path half of V5c: after a ship, a layer cutting a new
    version changes NOTHING served — live answers keep the sealed
    resolution; nothing folds at serve time.

    The evidence-validating public propose_live needs a real Phoenix
    (tier 1); the ship is staged through the store seam exactly as the
    delegation journey (W9/W17) stages it. Seal, set-live application,
    and both live asks run through the public surface.
    """
    from sp.store import GateStore

    world = memory_world
    _prepare_handbook_world(world)
    runnable = world.operator.runnable(
        "handbook-agent", space=handbook_agent_space
    )
    _mint_release_resolution(
        world, runnable, profile="demo-workspace", values=TARGET_VALUES
    )
    release = runnable.seal(
        profile="demo-workspace",
        values=TARGET_VALUES,
        reason="seal the serve-path candidate",
    )
    store = GateStore(world.data_dir)
    operator_actor = store.actor_for_token(raw_api_key(world.operator))
    assert operator_actor is not None
    ship = store.propose_deployment_transition(
        operator_actor,
        subject="demo-prod",
        to_manifest=release.id,
        evidence=["serve-path-evidence"],
        reason="stage the serve-path ship",
    )
    world.operator.decide(
        ship.id, option="set-live", reason="ship the sealed release"
    )
    before = _ask_live(world, runnable)
    assert before.resolution == release.state["resolution"]

    world.operator.layers.create(
        name="serving-overrides",
        scope=ROOT,
        space="handbook-agent",
        overrides={"retrieval_limit": 3},
        reason="a layer moves after the ship",
    )
    after = _ask_live(world, runnable)
    assert after.resolution == before.resolution
    assert after.answer == before.answer
    # The served resolution is the sealed scope-less mint: no folded-layer
    # provenance ever appears on it.
    served = world.operator.resolve(after.resolution)
    assert [
        edge for edge in served.provenance if edge.relation == "folded-layer"
    ] == []


def test_v6_impact_lists_only_what_folds_through_the_node(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    beacon, ops, billing, atlas, runnable = _workspace_world(scoped_world)
    maya.layers.create(
        name="ops-config",
        scope=ops.id,
        space="demo-qa",
        overrides={"top_k": 1},
        reason="the Ops layer",
    )
    ops_case_one = runnable.configure(scope=ops.id).resolution
    ops_case_two = runnable.configure(scope=ops.id, values={"word_minimum_score": 0}).resolution
    billing_case = runnable.configure(scope=billing.id).resolution
    atlas_case = runnable.configure(scope=atlas.id).resolution
    ops_kb = maya.instances.create(
        kind="knowledge-base",
        name="ops-kb",
        using="demo-qa",
        reason="an instance born through the Ops cascade",
        scope=ops.id,
    )
    assert isinstance(ops_kb, Manifest)

    report = maya.impact(ops.id)
    assert report.layers == ["layer/ops-config"]
    assert set(report.resolutions) >= {ops_case_one.id, ops_case_two.id}
    # Editing the Ops layer affects zero billing (and zero Atlas) cases.
    assert billing_case.id not in report.resolutions
    assert atlas_case.id not in report.resolutions
    assert report.count == len(report.resolutions)
    assert "knowledge-base/ops-kb" in report.instances

    # A node with no layers has no impact — "0 elsewhere".
    assert maya.impact(billing.id).count == 0
    assert maya.impact(atlas.id).count == 0
