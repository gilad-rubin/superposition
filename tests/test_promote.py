"""S4 falsifier — Promote moves one override one layer up as one decision (V9)."""

from __future__ import annotations

import pytest

from projects.handbook_demo import demo_qa_space
from sp import Conflict, PromotionProposal, StaleSubject

from tests.test_scopes_and_tags import ROOT, ScopedWorld, scoped_world

__all__ = ["scoped_world"]


def test_v9_promote_is_one_gated_decision_over_two_layers(
    scoped_world: ScopedWorld,
) -> None:
    maya = scoped_world.maya
    beacon = maya.scopes.create(
        parent=ROOT, path="beacon", reason="onboard Beacon"
    )
    ops = maya.scopes.create(parent=beacon.id, path="ops", reason="the Ops station")
    billing = maya.scopes.create(
        parent=beacon.id, path="billing", reason="the billing station"
    )
    runnable = maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
    maya.layers.create(
        name="beacon-config",
        scope=beacon.id,
        space="demo-qa",
        overrides={"top_k": 3},
        reason="workspace defaults",
    )
    maya.layers.create(
        name="ops-config",
        scope=ops.id,
        space="demo-qa",
        overrides={"top_k": 1, "word_minimum_score": 0},
        reason="the Ops team tuned itself",
    )
    lower_before = maya.instances.select("layer/ops-config").pin
    upper_before = maya.instances.select("layer/beacon-config").pin

    # The promotion parks as ONE decision with BOTH new layer versions
    # pre-minted as its candidates.
    decision = maya.layers.promote(
        scope=ops.id,
        space="demo-qa",
        field="word_minimum_score",
        reason="good for every station",
    )
    assert decision.act == "layers.promote"
    assert decision.status == "pending"
    assert decision.scope_id == beacon.id  # decided at the upper scope
    assert isinstance(decision.proposal, PromotionProposal)
    lower_candidate = maya.resolve(decision.proposal.lower.to_version)
    upper_candidate = maya.resolve(decision.proposal.upper.to_version)
    assert lower_candidate.version == 2
    assert upper_candidate.version == 2
    assert decision.proposal.field == "word_minimum_score"
    assert decision.proposal.value == 0

    # Rejecting the decision leaves both layers untouched.
    kept = maya.decide(
        decision.id, option="reject", reason="not convinced yet"
    )
    assert kept.id == upper_before
    assert maya.instances.select("layer/ops-config").pin == lower_before
    assert maya.instances.select("layer/beacon-config").pin == upper_before

    # Proposed again and applied: the field leaves the lower layer's next
    # version and enters the upper's, in one act.
    second = maya.layers.promote(
        scope=ops.id,
        space="demo-qa",
        field="word_minimum_score",
        reason="good for every station",
    )
    promoted = maya.decide(
        second.id, option="promote", reason="promote it workspace-wide"
    )
    assert isinstance(second.proposal, PromotionProposal)
    assert promoted.id == second.proposal.upper.to_version
    assert (
        maya.instances.select("layer/ops-config").pin
        == second.proposal.lower.to_version
    )
    assert (
        maya.instances.select("layer/beacon-config").pin
        == second.proposal.upper.to_version
    )
    # The Ops cascade is effectively unchanged; the sibling station now
    # inherits the promoted field — promote, not copy.
    ops_fold = maya.runnables["demo-qa"].overrides(scope=ops.id)
    assert ops_fold.values == {"top_k": 1, "word_minimum_score": 0}
    billing_fold = maya.runnables["demo-qa"].overrides(scope=billing.id)
    assert billing_fold.values == {"top_k": 3, "word_minimum_score": 0}
    minted = runnable.configure(scope=billing.id).resolution
    assert {item.path: item.selected for item in minted.parameters}[
        "word_minimum_score"
    ] == 0

    # A stale promotion refuses: the lower layer moved after the proposal.
    third = maya.layers.promote(
        scope=ops.id, space="demo-qa", field="top_k", reason="promote the width"
    )
    maya.layers.set(
        scope=ops.id,
        space="demo-qa",
        overrides={"top_k": 2},
        reason="the Ops team moved on",
    )
    with pytest.raises(StaleSubject, match="stale promotion"):
        maya.decide(third.id, option="promote", reason="must refuse")

    # A promotion with no ancestor layer refuses loudly.
    with pytest.raises(Conflict, match="no ancestor layer"):
        maya.layers.promote(
            scope=beacon.id,
            space="demo-qa",
            field="top_k",
            reason="nowhere to go",
        )
