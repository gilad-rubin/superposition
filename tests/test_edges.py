"""S3 falsifiers — Track/Pin/Seed edges (V7) and the no-name-no-edge rule (V8)."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing

import httpx
import pytest

from projects.handbook_demo import demo_qa_space
from sp import AuthorizationRefused, Conflict, UpgradeProposal
from sp.local import mutating_headers
from sp.records import Grant

from tests.historical import record_tag_move, record_track_edge
from tests.test_scopes_and_tags import ROOT, ScopedWorld, scoped_world

__all__ = ["scoped_world"]


def _selected(manifest, path: str):
    return {item.path: item.selected for item in manifest.parameters}[path]


def _folded_targets(manifest) -> list[str]:
    return [
        edge.target
        for edge in manifest.provenance
        if edge.relation == "folded-layer"
    ]


def test_v7_track_follows_the_tag_pin_parks_a_suggestion(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    atlas = maya.scopes.create(parent=ROOT, path="atlas", reason="onboard Atlas")
    runnable = maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    base_v1 = maya.layers.create(
        name="base-config",
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="the shared base configuration",
    )
    record_tag_move(scoped_world.data_dir, "layer/base-config@v1", "prod")
    rivka = maya.actors.add(reason="test: delegated grants",
        name="rivka",
        kind="human",
        grants=[
            Grant(act="edges.upgrade", scope_id=atlas.id, effect="perform"),
            Grant(act="resolutions.mint", scope_id=atlas.id, effect="perform"),
        ],
    )

    # Beacon TRACKS the tag; Atlas PINS the exact version.
    record_track_edge(
        scoped_world.data_dir, scope=beacon.id, address="layer/base-config@prod"
    )
    pin = maya.edges.pin(
        scope=atlas.id,
        target="layer/base-config@v1",
        reason="Atlas opts out of automatic movement",
    )
    assert pin.selector == base_v1.id

    tracked_before = runnable.configure(scope=beacon.id).resolution
    pinned_before = runnable.configure(scope=atlas.id).resolution
    assert _selected(tracked_before, "top_k") == 3
    assert _selected(pinned_before, "top_k") == 3

    # The base cuts v2. The pin parks an upgrade suggestion AT THE PINNING
    # SCOPE; the track edge does not move until the TAG moves.
    base_v2 = maya.layers.set(
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 2},
        reason="the base narrows",
    )
    still_tagged = runnable.configure(
        scope=beacon.id, values={"word_minimum_score": 0}
    ).resolution
    assert _folded_targets(still_tagged) == [base_v1.id]
    suggestions = [
        item for item in maya.decisions.list() if item.act == "edges.upgrade"
    ]
    assert len(suggestions) == 1
    suggestion = suggestions[0]
    assert isinstance(suggestion.proposal, UpgradeProposal)
    assert suggestion.status == "pending"
    assert suggestion.scope_id == atlas.id
    # The suggestion names both versions and the diff of full pins.
    assert suggestion.proposal.from_version == base_v1.id
    assert suggestion.proposal.to_version == base_v2.id
    assert suggestion.proposal.diff == {"top_k": {"from": 3, "to": 2}}

    # The tag stands on v2: the NEXT beacon mint folds the new version — and
    # only the next mint; the earlier resolution is frozen.
    record_tag_move(scoped_world.data_dir, "layer/base-config@v2", "prod")
    tracked_after = runnable.configure(scope=beacon.id).resolution
    assert _folded_targets(tracked_after) == [base_v2.id]
    assert _selected(tracked_after, "top_k") == 2
    assert _folded_targets(maya.resolve(tracked_before.id)) == [base_v1.id]

    # Atlas's pin still folds v1 until its owner decides the suggestion.
    rivka_gate = scoped_world.sp_world.login(rivka.credential)
    assert _folded_targets(rivka_gate.runnable(
        "demo-qa", space=demo_qa_space
    ).configure(scope=atlas.id).resolution) == [base_v1.id]
    pending = rivka_gate.pending()
    assert [item.decision for item in pending] == [suggestion.id]
    assert {option.name for option in pending[0].options} == {"upgrade", "keep"}

    # The owner keeps the pin: nothing moves, the decision resolves.
    kept = rivka_gate.decide(
        suggestion.id, option="keep", reason="Atlas stays on v1 for now"
    )
    assert kept.id == base_v1.id
    assert maya.decision(suggestion.id).status == "resolved"
    assert [edge.selector for edge in maya.edges.list(atlas.id)] == [base_v1.id]

    # A further base release parks a fresh suggestion; upgrading repoints the
    # pin, and the next Atlas mint folds the new version.
    base_v3 = maya.layers.set(
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 1},
        reason="the base narrows again",
    )
    fresh = [
        item
        for item in maya.decisions.list()
        if item.act == "edges.upgrade" and item.status == "pending"
    ]
    assert len(fresh) == 1
    assert isinstance(fresh[0].proposal, UpgradeProposal)
    assert fresh[0].proposal.from_version == base_v1.id
    assert fresh[0].proposal.to_version == base_v3.id
    upgraded = rivka_gate.decide(
        fresh[0].id, option="upgrade", reason="Atlas adopts the new base"
    )
    assert upgraded.id == base_v3.id
    assert [edge.selector for edge in maya.edges.list(atlas.id)] == [base_v3.id]
    atlas_after = rivka_gate.runnable("demo-qa", space=demo_qa_space).configure(
        scope=atlas.id
    ).resolution
    assert _folded_targets(atlas_after) == [base_v3.id]
    assert _selected(atlas_after, "top_k") == 1


def test_v7_track_pin_are_create_only_and_repoint_preserves_authorship(
    scoped_world: ScopedWorld,
) -> None:
    """P9: an edge is created once; a mode change is edges.repoint — its own
    transition record. The original row's identity and authorship stay
    byte-identical under another actor's repoint (user story 19)."""
    maya = scoped_world.maya
    atlas = maya.scopes.create(parent=ROOT, path="atlas", reason="onboard Atlas")
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    base_v1 = maya.layers.create(
        name="base-config",
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="the shared base configuration",
    )
    record_tag_move(scoped_world.data_dir, "layer/base-config@v1", "prod")
    rivka = maya.actors.add(
        reason="test: the repointing owner",
        name="rivka",
        kind="human",
        grants=[Grant(act="edges.repoint", scope_id=atlas.id, effect="perform")],
    )

    tracked = record_track_edge(
        scoped_world.data_dir, scope=atlas.id, address="layer/base-config@prod"
    )

    def raw_edge_row() -> sqlite3.Row:
        with closing(
            sqlite3.connect(scoped_world.data_dir / "gate.db")
        ) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute("SELECT * FROM edges").fetchall()
        assert len(rows) == 1
        return rows[0]

    # CREATE-ONLY: a second edge to the same target refuses toward repoint —
    # whatever the mode. The refusal names the existing edge.
    with pytest.raises(Conflict, match="edges.repoint") as duplicate:
        maya.edges.pin(
            scope=atlas.id,
            target="layer/base-config@v1",
            reason="a mode change may not ride the create verb",
        )
    assert tracked in str(duplicate.value)

    before = raw_edge_row()

    # Actor B repoints actor A's edge: track@prod → pin@v1.
    rivka_gate = scoped_world.sp_world.login(rivka.credential)
    transition = rivka_gate.edges.repoint(
        scope=atlas.id,
        target="layer/base-config@v1",
        reason="Atlas opts out of automatic movement",
    )

    # The transition is its OWN resolved record carrying B's authorship,
    # the reason, and the from/to modes.
    assert transition.act == "edges.repoint"
    assert transition.status == "resolved"
    assert transition.proposed_by == rivka.actor.id
    assert transition.resolved_by == rivka.actor.id
    assert transition.reason == "Atlas opts out of automatic movement"
    assert transition.proposal["edge"] == tracked
    assert transition.proposal["from_mode"] == "track"
    assert transition.proposal["to_mode"] == "pin"
    assert transition.proposal["from_selector"] == "prod"
    assert transition.proposal["to_selector"] == base_v1.id
    # prod named v1, so the dereferenced version is unchanged by this flip.
    assert (transition.from_manifest, transition.to_manifest) == (
        base_v1.id,
        base_v1.id,
    )

    # The ROW: mode and selector moved; every other column — id, target,
    # authorship, created_at — is byte-identical to the pre-repoint row.
    after = raw_edge_row()
    assert (after["mode"], after["selector"]) == ("pin", base_v1.id)

    immutable_columns = (
        "id",
        "scope_id",
        "target_kind",
        "target_name",
        "created_by",
        "created_at",
    )
    assert tuple(after[column] for column in immutable_columns) == tuple(
        before[column] for column in immutable_columns
    )
    assert after["created_by"] == scoped_world.maya_id  # A's authorship survives

    # History shows both: one edge row (A's creation), one transition (B's).
    assert [(e.id, e.mode, e.selector) for e in maya.edges.list(atlas.id)] == [
        (tracked, "pin", base_v1.id)
    ]
    repoints = [
        item for item in maya.decisions.list() if item.act == "edges.repoint"
    ]
    assert [item.id for item in repoints] == [transition.id]

    # A no-op repoint refuses — same mode, same selector is not an act.
    with pytest.raises(Conflict, match="a repoint states a new mode or selector"):
        rivka_gate.edges.repoint(
            scope=atlas.id,
            target="layer/base-config@v1",
            reason="a no-op repoint must refuse",
        )

    # Opting back in (pin → track) is another repoint; identity still holds.
    reopened = rivka_gate.edges.repoint(
        scope=atlas.id,
        target="layer/base-config@prod",
        reason="Atlas opts back into the stream",
    )
    assert (reopened.proposal["from_mode"], reopened.proposal["to_mode"]) == (
        "pin",
        "track",
    )
    reopened_row = raw_edge_row()
    assert tuple(reopened_row[column] for column in immutable_columns) == tuple(
        before[column] for column in immutable_columns
    )

    # Repointing where no edge exists refuses toward the create verbs.
    with pytest.raises(Conflict, match="create one with edges.pin"):
        maya.edges.repoint(
            scope=ROOT,
            target="layer/base-config@prod",
            reason="no edge exists at the root",
        )


def test_p9_layers_set_receipt_names_the_minted_version(
    scoped_world: ScopedWorld,
) -> None:
    """P9: the layers.set receipt NAMES what was born — kind, instance,
    version — and feeds edges.pin directly (no address reassembly)."""
    maya = scoped_world.maya
    atlas = maya.scopes.create(parent=ROOT, path="atlas", reason="onboard Atlas")
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    maya.layers.create(
        name="base-config",
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="the shared base",
    )
    receipt = maya.layers.set(
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 2},
        reason="the base narrows",
    )
    assert receipt.kind == "layer"
    assert receipt.instance == "base-config"
    assert receipt.version == 2
    pinned = maya.edges.pin(scope=atlas.id, target=receipt, reason="Atlas pins v2")
    assert pinned.selector == receipt.id
    assert maya.instances.select(receipt).pin == receipt.id


def test_p9_repoint_waits_for_the_pending_upgrade_decision(
    scoped_world: ScopedWorld,
) -> None:
    """A parked pin upgrade stays actionable: decide it, then repoint."""
    maya = scoped_world.maya
    atlas = maya.scopes.create(parent=ROOT, path="atlas", reason="onboard Atlas")
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    base_v1 = maya.layers.create(
        name="base-config",
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="the shared base",
    )
    maya.edges.pin(
        scope=atlas.id,
        target="layer/base-config@v1",
        reason="Atlas validates upgrades",
    )
    rivka = maya.actors.add(
        reason="test: the Atlas owner",
        name="rivka",
        kind="human",
        grants=[
            Grant(act="edges.repoint", scope_id=atlas.id, effect="perform"),
            Grant(act="edges.upgrade", scope_id=atlas.id, effect="perform"),
        ],
    )
    base_v2 = maya.layers.set(
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 2},
        reason="the base narrows",
    )
    suggestions = [
        item
        for item in maya.decisions.list()
        if item.act == "edges.upgrade" and item.status == "pending"
    ]
    assert len(suggestions) == 1
    suggestion = suggestions[0]
    rivka_gate = scoped_world.sp_world.login(rivka.credential)

    refusal = rf"{re.escape(suggestion.id)}.*decide it, then repoint"
    with pytest.raises(Conflict, match=refusal):
        rivka_gate.edges.repoint(
            scope=atlas.id,
            target="layer/base-config@v2",
            reason="Atlas wants the exact release",
        )
    assert maya.decision(suggestion.id).status == "pending"
    assert maya.edges.list(atlas.id)[0].selector == base_v1.id

    rivka_gate.decide(
        suggestion,
        option="keep",
        reason="close the suggestion before choosing explicitly",
    )
    transition = rivka_gate.edges.repoint(
        scope=atlas.id,
        target="layer/base-config@v2",
        reason="Atlas wants the exact release",
    )
    assert transition.proposal["edge"] == maya.edges.list(atlas.id)[0].id
    assert transition.proposal["to_selector"] == base_v2.id
    assert maya.edges.list(atlas.id)[0].selector == base_v2.id


def test_v7_seed_creates_a_new_identity_with_no_edge(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    lab = maya.scopes.create(parent=ROOT, path="lab", reason="the seeded lab")
    runnable = maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    maya.layers.create(
        name="base-config",
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="the shared base configuration",
    )
    base_v1_pin = maya.instances.select("layer/base-config").pin

    seeded = maya.layers.seed(
        source="layer/base-config@v1",
        name="lab-config",
        scope=lab.id,
        reason="the lab forks its own configuration",
    )
    # Create-from carries seeded-from provenance and NO edge.
    assert [
        edge.target for edge in seeded.provenance if edge.relation == "seeded-from"
    ] == [base_v1_pin]
    assert maya.edges.list(lab.id) == []
    before = runnable.configure(scope=lab.id).resolution
    assert _selected(before, "top_k") == 3
    assert _folded_targets(before) == [base_v1_pin, seeded.id]

    # Upstream changes after a seed produce no suggestion and no fold change
    # in the seeded copy.
    maya.layers.set(
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 1},
        reason="the base moves on without the lab",
    )
    assert [
        item for item in maya.decisions.list() if item.act == "edges.upgrade"
    ] == []
    after = runnable.configure(scope=lab.id, values={"word_minimum_score": 0}).resolution
    assert _selected(after, "top_k") == 3
    assert seeded.id in _folded_targets(after)


def test_a_new_track_edge_is_refused_and_a_pin_is_not(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    atlas = maya.scopes.create(parent=ROOT, path="atlas", reason="onboard Atlas")
    maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    base = maya.layers.create(
        name="base-config",
        scope=ROOT,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="the shared base configuration",
    )
    record_tag_move(scoped_world.data_dir, "layer/base-config@v1", "prod")

    for target in ("layer/base-config@prod", "layer/base-config@never-set"):
        refused = httpx.post(
            f"{scoped_world.process.url}/edges",
            headers=mutating_headers(maya),
            json={
                "scope": atlas.id,
                "target": target,
                "mode": "track",
                "reason": "follow a tag",
            },
        )
        assert refused.status_code == 409, refused.text
        assert "nothing moves a tag any more" in refused.text
        assert "pin edge" in refused.text
    assert maya.edges.list() == []

    pin = maya.edges.pin(
        scope=atlas.id, target="layer/base-config@v1", reason="pin instead"
    )
    assert [(edge.mode, edge.selector) for edge in maya.edges.list(atlas.id)] == [
        ("pin", base.id)
    ]
    assert pin.id == maya.edges.list(atlas.id)[0].id


def test_v8_no_name_no_edge(scoped_world: ScopedWorld) -> None:
    maya = scoped_world.maya
    lab = maya.scopes.create(parent=ROOT, path="lab", reason="the playground")
    runnable = maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)

    # An ephemeral (unregistered) resolution has no name, so no edge can
    # point at it — the refusal names the rule.
    ephemeral = runnable.configure(values={"top_k": 1}).resolution
    with pytest.raises(AuthorizationRefused, match="no name → no edge"):
        maya.edges.pin(
            scope=lab.id,
            target=ephemeral.id,
            reason="a playground resolution cannot be pinned",
        )
    # An unregistered instance name refuses the same way.
    with pytest.raises(AuthorizationRefused, match="no name → no edge"):
        maya.edges.pin(
            scope=lab.id,
            target="layer/never-registered@v1",
            reason="an unregistered name cannot be referenced",
        )
