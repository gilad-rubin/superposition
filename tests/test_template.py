"""S5 falsifier — a scope subtree template instantiates a variant, never content (V10)."""

from __future__ import annotations

import pytest

from projects.handbook_demo import demo_qa_space
from sp import Conflict, Manifest, RecordFilter

from tests.historical import record_tag_move
from tests.test_scopes_and_tags import ROOT, ScopedWorld, scoped_world

__all__ = ["scoped_world"]


def _world_snapshot(maya) -> tuple:
    """Every public record surface a refused instantiation must not touch."""
    return (
        {item.id for item in maya.scopes.list()},
        {(item.kind, item.name) for item in maya.instances.list()},
        {edge.id for edge in maya.edges.list()},
        {item.id for item in maya.decisions.list()},
        maya.query(RecordFilter()).count,
    )


def test_v10_duplicate_rename_collisions_refuse_before_any_write(
    scoped_world: ScopedWorld,
) -> None:
    """Two template entries renaming to the SAME target refuse in
    preflight — a 4xx naming the colliding name, zero writes, never a
    500. ("beacon-config" renames by segment replacement to
    "atlas-config"; "config" carries no segment and gets prefixed to
    "atlas-config" too.)"""
    maya = scoped_world.maya
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    maya.layers.create(
        name="beacon-config",
        scope=beacon.id,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="the workspace layer",
    )
    maya.layers.create(
        name="config",
        scope=ops.id,
        space="demo-qa",
        overrides={"top_k": 1},
        reason="the station layer",
    )
    template = maya.scopes.template(
        scope=beacon.id, reason="materialize the shape"
    )

    before = _world_snapshot(maya)
    with pytest.raises(Conflict, match="atlas-config") as refusal:
        maya.scopes.instantiate(
            template=template.id,
            parent=ROOT,
            path="atlas",
            reason="duplicate renames must refuse before any write",
        )
    assert "gate returned 409" in str(refusal.value)
    assert _world_snapshot(maya) == before


def test_v10_refused_instantiation_leaves_no_partial_variant(
    scoped_world: ScopedWorld,
) -> None:
    """A deterministic instantiation refusal (an in-subtree TRACK edge)
    fires before the first write: no scope, instance, edge, decision, or
    manifest of the would-be variant survives — zero orphans."""
    maya = scoped_world.maya
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    maya.layers.create(
        name="beacon-config",
        scope=beacon.id,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="workspace instruction",
    )
    record_tag_move(scoped_world.data_dir, "layer/beacon-config@v1", "stable")
    maya.edges.track(
        scope=ops.id,
        target="layer/beacon-config@stable",
        reason="the Ops team tracks the workspace instruction",
    )
    kb = maya.instances.create(
        kind="knowledge-base",
        name="beacon-kb",
        using="demo-qa",
        reason="the workspace knowledge base",
        scope=beacon.id,
    )
    assert isinstance(kb, Manifest)
    template = maya.scopes.template(
        scope=beacon.id, reason="materialize the shape"
    )

    before = _world_snapshot(maya)
    with pytest.raises(Conflict, match="in-subtree tag"):
        maya.scopes.instantiate(
            template=template.id,
            parent=ROOT,
            path="atlas",
            reason="a refused instantiation must leave nothing behind",
        )
    assert _world_snapshot(maya) == before


def test_v10_template_captures_structure_edges_and_seeds_never_content(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    maya.layers.create(
        name="base-config",
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="the shared base",
    )
    record_tag_move(scoped_world.data_dir, "layer/base-config@v1", "prod")
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    beacon_layer = maya.layers.create(
        name="beacon-config",
        scope=beacon.id,
        space="demo-qa",
        overrides={"word_minimum_score": 0},
        reason="workspace instruction",
    )
    maya.edges.track(
        scope=beacon.id,
        target="layer/base-config@prod",
        reason="shared config tracks the base",
    )
    # An in-subtree pin: the Ops pins the workspace layer's exact version.
    maya.edges.pin(
        scope=ops.id,
        target="layer/beacon-config@v1",
        reason="the Ops team freezes the workspace instruction",
    )
    kb = maya.instances.create(
        kind="knowledge-base",
        name="beacon-kb",
        using="demo-qa",
        reason="the workspace knowledge base",
        scope=beacon.id,
    )
    assert isinstance(kb, Manifest)

    # The template captures structure, kind set, edges, and seeded values —
    # never content, documents, history, or actors.
    template = maya.scopes.template(
        scope=beacon.id, reason="materialize the Beacon shape"
    )
    assert template.role == "scope-template"
    assert set(template.state.keys()) == {
        "scope",
        "segment",
        "scopes",
        "instances",
        "layers",
        "edges",
        "reason",
    }
    assert [entry.path for entry in template.scopes] == ["ops"]
    assert [(entry.kind, entry.name, entry.path) for entry in template.instances] == [
        ("knowledge-base", "beacon-kb", "")
    ]
    assert [
        (entry.name, entry.path, entry.overrides) for entry in template.layers
    ] == [("beacon-config", "", {"word_minimum_score": 0})]
    assert [
        (entry.target_name, entry.mode, entry.path) for entry in template.edges
    ] == [("base-config", "track", ""), ("beacon-config", "pin", "ops")]

    # Instantiating creates the new variant scope in one verb, with
    # seeded-from provenance everywhere.
    atlas = maya.scopes.instantiate(
        template=template.id, parent=ROOT, path="atlas", reason="Atlas is born"
    )
    assert atlas.display_path == "/atlas"
    scope_paths = {item.display_path for item in maya.scopes.list()}
    assert {"/atlas", "/atlas/ops"} <= scope_paths
    atlas_record = maya.resolve(atlas.id)
    assert [
        edge.target
        for edge in atlas_record.provenance
        if edge.relation == "seeded-from"
    ] == [template.id]

    # The cloned layer seeds the values and remembers where it came from.
    cloned_layer = maya.instances.select("layer/atlas-config")
    assert cloned_layer.instance.scope_id == atlas.id
    assert [
        edge.target
        for edge in cloned_layer.version.provenance
        if edge.relation == "seeded-from"
    ] == [beacon_layer.id]
    fold = maya.runnables["demo-qa"].overrides(scope=atlas.id)
    assert fold.values == {"top_k": 3, "word_minimum_score": 0}

    # Edges carried their modes: the track edge points at the same shared
    # base; the in-subtree pin repointed to the CLONE, not the source.
    atlas_edges = maya.edges.list(atlas.id)
    assert [(e.target, e.mode, e.selector) for e in atlas_edges] == [
        ("sp://layer/base-config", "track", "prod")
    ]
    ops_scope_id = next(
        item.id for item in maya.scopes.list() if item.display_path == "/atlas/ops"
    )
    ops_edges = maya.edges.list(ops_scope_id)
    assert [(e.target, e.mode) for e in ops_edges] == [
        ("sp://layer/atlas-config", "pin")
    ]
    assert ops_edges[0].selector == cloned_layer.pin

    # The KB is born EMPTY-but-queryable: one birth version, no run, no
    # copied content — its provenance is the template, not a resolution.
    atlas_kb = maya.instances.select("knowledge-base/atlas-kb")
    assert atlas_kb.instance.scope_id == atlas.id
    history = atlas_kb.history()
    assert len(history) == 1
    assert [
        (edge.relation, edge.target) for edge in history[0].provenance
    ] == [("seeded-from", template.id)]

    # Upstream keeps moving; the seeded variant hears nothing (seed = no edge
    # back to the source workspace).
    maya.layers.set(
        scope=beacon.id,
        space="demo-qa",
        overrides={"word_minimum_score": 1},
        reason="Beacon changes its mind",
    )
    assert maya.runnables["demo-qa"].overrides(scope=atlas.id).values == {
        "top_k": 3,
        "word_minimum_score": 0,
    }

    # A second instantiation under the same segment refuses loudly.
    with pytest.raises(Conflict, match="already"):
        maya.scopes.instantiate(
            template=template.id,
            parent=ROOT,
            path="atlas",
            reason="a duplicate variant must refuse",
        )
