"""A deployment goes OFF by decision — set-live to NOTHING_LIVE (ADR 0002/0014).

There is no retire verb for deployments. "Nothing should be live for this
name" is a set-live Decision whose target is absence: the act stays
``deployments.set-live``, the option stays ``set-live``, and the null target
is what says "off". The fold reads it back like any other move.
"""

from __future__ import annotations

import pytest

import sp
from sp import Decision, SetLiveProposal, StaleSubject, TransitionReceipt
from tests.test_slice1 import demo_qa_space


def test_a_deployment_goes_off_by_decision_and_comes_back() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "deployment-off", space=demo_qa_space, scope=sp.ROOT
        )
        release_a = runnable.configure().resolution
        release_b = runnable.configure(values={"splitter": "phrases"}).resolution

        # Seal A live the ordinary way.
        activation = session.propose_live(
            name="production",
            release=release_a,
            evidence=["evaluation: release A"],
            reason="activate release A",
        )
        session.decide(activation, option="set-live", reason="ship A")
        assert session.live("production").release is not None
        assert session.live("production").release.id == release_a.id

        # Take it off: the SAME act, the SAME option, a null target.
        off = session.propose_live(
            name="production",
            release=sp.NOTHING_LIVE,
            evidence=["incident: release A gives wrong guidance"],
            reason="take production off while we investigate",
            expected_current=release_a.id,
        )
        assert off.act == "deployments.set-live"
        assert off.from_manifest == release_a.id
        assert off.to_manifest is None
        assert isinstance(off.proposal, SetLiveProposal)
        assert off.proposal.current_release == release_a.id
        assert off.proposal.proposed_release is None

        applied = session.decide(off, option="set-live", reason="human: take it off")
        # An absence decision has no manifest to hand back — the resolved
        # DECISION is the answer.
        assert isinstance(applied, Decision)
        assert applied.id == off.id
        assert applied.status == "resolved"
        assert isinstance(applied.application, TransitionReceipt)
        assert applied.application.from_manifest == release_a.id
        assert applied.application.to_manifest is None

        live = session.live("production")
        assert live.name == "production"
        assert live.release is None
        assert live.decision == off.id

        # A name that is off resolves to nothing at all.
        with pytest.raises(sp.NotFound):
            session.resolve("production")

        # And absence is pinnable again on the way back up (ADR 0014 symmetry).
        back = session.propose_live(
            name="production",
            release=release_b,
            evidence=["evaluation: release B"],
            reason="bring production back on B",
            expected_current=sp.NOTHING_LIVE,
        )
        assert back.from_manifest is None
        session.decide(back, option="set-live", reason="ship B")
        restored = session.live("production")
        assert restored.release is not None
        assert restored.release.id == release_b.id
        assert restored.decision == back.id


def test_taking_a_deployment_off_when_nothing_is_live_refuses() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        session.runnables.register(
            "deployment-off-virgin", space=demo_qa_space, scope=sp.ROOT
        )

        with pytest.raises(sp.Conflict, match="nothing to take off"):
            session.propose_live(
                name="never-shipped",
                release=sp.NOTHING_LIVE,
                evidence=["incident: nothing to take off"],
                reason="there is nothing live here",
            )

        # Still not found — a refused proposal leaves no trace of a name.
        with pytest.raises(sp.NotFound):
            session.live("never-shipped")


def test_taking_off_twice_refuses_the_second_time() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "deployment-off-twice", space=demo_qa_space, scope=sp.ROOT
        )
        release = runnable.configure().resolution

        activation = session.propose_live(
            name="production",
            release=release,
            evidence=["evaluation: release"],
            reason="activate",
        )
        session.decide(activation, option="set-live", reason="ship it")

        first = session.propose_live(
            name="production",
            release=sp.NOTHING_LIVE,
            evidence=["incident: take it off"],
            reason="take it off",
        )
        second = session.propose_live(
            name="production",
            release=sp.NOTHING_LIVE,
            evidence=["incident: concurrent take-off"],
            reason="also take it off",
        )
        session.decide(first, option="set-live", reason="first take-off wins")
        assert session.live("production").release is None

        # The ordinary CAS covers the propose→decide window for absence too.
        with pytest.raises(StaleSubject):
            session.decide(
                second, option="set-live", reason="the loser must not re-apply"
            )

        # And a fresh take-off proposal now has nothing to take off.
        with pytest.raises(sp.Conflict, match="nothing to take off"):
            session.propose_live(
                name="production",
                release=sp.NOTHING_LIVE,
                evidence=["incident: already off"],
                reason="take it off again",
            )


def test_pinning_absence_as_both_target_and_precondition_refuses() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        session.runnables.register(
            "deployment-off-contradiction", space=demo_qa_space, scope=sp.ROOT
        )

        with pytest.raises(TypeError, match="contradictory"):
            session.propose_live(
                name="production",
                release=sp.NOTHING_LIVE,
                evidence=["incident: contradictory pins"],
                reason="off from off is not a transition",
                expected_current=sp.NOTHING_LIVE,
            )
