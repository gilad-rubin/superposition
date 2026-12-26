"""Four-eyes: the resolver must differ from the proposer (issue #17).

Off everywhere by default; turned on per act × scope through the gated,
human-hand `policies.set` door; a violation is a typed refusal that leaves
the Decision pending for somebody else.
"""

from __future__ import annotations

import pytest

import sp
from sp.records import Grant, KindManifest, RecordFilter


def _sealed_release(operator: sp.Session, *, name: str) -> sp.Manifest:
    """One Release a deployment decision can point at."""
    operator.register_kind(
        KindManifest(kind="definition", family="document-payload")
    )
    version = operator.instances.create(
        kind="definition",
        name=f"{name}-definition",
        content={"body": "the evaluated Definition"},
        reason="record the evaluated Definition",
        scope=sp.ROOT,
    )
    return operator.releases.seal(
        name,
        {"chapter-1": version},
        {"judges": ["citation"], "passed": True},
        "seal the evaluated Definition",
        sp.ROOT,
    )


def _propose(operator: sp.Session, release: sp.Manifest, *, name: str) -> sp.Decision:
    return operator.propose_live(
        name=name,
        release=release,
        evidence=["evaluation:four-eyes"],
        reason="propose the evaluated Definition",
    )


def test_four_eyes_is_off_until_a_scope_says_otherwise() -> None:
    """The seeded world lets one actor propose and resolve its own decision."""
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        release = _sealed_release(maya, name="quiet-release")
        decision = _propose(maya, release, name="quiet-prod")

        applied = maya.decide(
            decision, option="set-live", reason="one actor is enough by default"
        )

        assert applied.id == release.id
        assert maya.live("quiet-prod").release.id == release.id


def test_the_proposer_is_refused_and_a_second_human_applies() -> None:
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        release = _sealed_release(maya, name="guarded-release")
        policy = maya.set_policy(
            act="deployments.set-live",
            scope=sp.ROOT,
            four_eyes=True,
            reason="production needs a second pair of eyes",
        )
        assert (policy.act, policy.four_eyes, policy.human_hand) == (
            "deployments.set-live",
            True,
            True,
        )
        decision = _propose(maya, release, name="guarded-prod")

        with pytest.raises(sp.SelfResolutionRefused) as refused:
            maya.decide(
                decision,
                option="set-live",
                reason="the proposer tries to set its own proposal live",
            )

        assert refused.value.decision == decision.id
        assert refused.value.proposed_by == maya.me.actor.id
        assert maya.decision(decision.id).status == "pending"

        dana = world.login(
            maya.actors.add(
                name="dana",
                kind="human",
                role="operator",
                reason="the second pair of eyes",
            ).credential
        )
        applied = dana.decide(
            decision, option="set-live", reason="a second human sets it live"
        )

        assert applied.id == release.id
        assert maya.live("guarded-prod").release.id == release.id
        assert maya.decision(decision.id).resolved_by == dana.me.actor.id


def test_a_child_scope_policy_leaves_a_root_scope_decision_alone() -> None:
    """Nearest-on-chain: a demand below the decision's scope never reaches it."""
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        annex = maya.scopes.create(
            parent=sp.ROOT, path="annex", reason="a scope of its own"
        )
        maya.set_policy(
            act="deployments.set-live",
            scope=annex,
            four_eyes=True,
            reason="the annex wants a second pair of eyes",
        )
        release = _sealed_release(maya, name="root-release")
        decision = _propose(maya, release, name="root-prod")

        applied = maya.decide(
            decision, option="set-live", reason="the root scope demands nothing"
        )

        assert applied.id == release.id
        assert maya.live("root-prod").release.id == release.id


def test_setting_a_policy_demands_a_human_hand() -> None:
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        harness = world.login(
            maya.actors.add(
                name="harness",
                kind="agent",
                grants=[
                    Grant(act="policies.set", scope_id=sp.ROOT, effect="perform")
                ],
                reason="an agent holding the policy grant outright",
            ).credential
        )

        with pytest.raises(sp.AuthorizationRefused, match="human-hand predicate"):
            harness.set_policy(
                act="deployments.set-live",
                scope=sp.ROOT,
                four_eyes=True,
                reason="an agent may not rewrite what the gate demands",
            )


def test_the_demand_is_recorded_as_a_chained_policy_manifest() -> None:
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        maya.set_policy(
            act="deployments.set-live",
            scope=sp.ROOT,
            four_eyes=True,
            reason="production needs a second pair of eyes",
        )
        maya.set_policy(
            act="deployments.set-live",
            scope=sp.ROOT,
            four_eyes=False,
            reason="the release manager is alone this week",
        )

        manifests = [
            sp.Manifest.from_wire(row.payload)
            for row in maya.query(
                RecordFilter(record="manifest", role="policy"), include_records=True
            ).records
        ]
        states = [item.state for item in manifests]

        assert [
            (state["act"], state["four_eyes"], state["version"]) for state in states
        ] == [
            ("deployments.set-live", True, "2"),
            ("deployments.set-live", False, "3"),
        ]
        assert [state["reason"] for state in states] == [
            "production needs a second pair of eyes",
            "the release manager is alone this week",
        ]
        assert [item.subject for item in manifests] == [sp.ROOT, sp.ROOT]
        assert [edge.target for edge in manifests[1].provenance] == [manifests[0].id]
        assert maya.verify_chain().valid


def test_a_born_resolved_decision_is_exempt_by_construction() -> None:
    """manifests.recall resolves at birth, so it never reaches the apply gate."""
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        maya.set_policy(
            act="manifests.recall",
            scope=sp.ROOT,
            four_eyes=True,
            reason="four-eyes everywhere, even where it cannot bite",
        )
        maya.register_kind(
            KindManifest(kind="definition", family="document-payload")
        )
        version = maya.instances.create(
            kind="definition",
            name="recalled-definition",
            content={"body": "the evaluated Definition"},
            reason="record the evaluated Definition",
            scope=sp.ROOT,
        )

        recalled = maya.recall(version.id, reason="take the version back")

        assert recalled.status == "resolved"
        assert recalled.resolved_by == maya.me.actor.id


def test_turning_the_demand_off_restores_the_single_actor_path() -> None:
    """The falsifier: the refusal is the policy's doing, not the code's."""
    with sp.local.sandbox(operator="maya") as world:
        maya = world.login()
        release = _sealed_release(maya, name="relaxed-release")
        maya.set_policy(
            act="deployments.set-live",
            scope=sp.ROOT,
            four_eyes=True,
            reason="production needs a second pair of eyes",
        )
        blocked = _propose(maya, release, name="relaxed-prod")
        with pytest.raises(sp.SelfResolutionRefused):
            maya.decide(blocked, option="set-live", reason="blocked while the demand stands")

        relaxed = maya.set_policy(
            act="deployments.set-live",
            scope=sp.ROOT,
            four_eyes=False,
            reason="the release manager is alone this week",
        )

        assert (relaxed.four_eyes, relaxed.version) == (False, "3")
        applied = maya.decide(
            blocked, option="set-live", reason="the same actor may finish the job"
        )
        assert applied.id == release.id
        assert maya.live("relaxed-prod").release.id == release.id
