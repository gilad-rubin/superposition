from __future__ import annotations

import pytest

import sp
from sp import StaleSubject
from sp.records import RecordFilter
from tests.test_slice1 import demo_qa_space


def test_resolution_can_be_proposed_applied_and_read_live_through_the_gate() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        session.runnables.register("deployment-api", space=demo_qa_space, scope=sp.ROOT)
        release = session.runnable(
            "deployment-api", space=demo_qa_space
        ).configure().resolution
        before_replay = [item.id for item in session.list_resolutions()]
        replayed = session.runnable(
            "deployment-api", space=demo_qa_space
        ).replay(release)
        assert replayed.resolution.id == release.id
        assert [item.id for item in session.list_resolutions()] == before_replay

        first = session.propose_live(
            name="preprod",
            release=release,
            evidence=["test: complete Definition bundle"],
            reason="activate the tested bundle",
        )
        stale = session.propose_live(
            name="preprod",
            release=release,
            evidence=["test: concurrent proposal"],
            reason="stage a concurrent transition",
        )

        applied = session.decide(
            first,
            option="set-live",
            reason="make the tested bundle live",
        )
        live = session.live("preprod")

        assert applied.id == release.id
        assert live.name == "preprod"
        assert live.release.id == release.id
        assert live.release.role == "resolution"
        assert live.decision == first.id

        with pytest.raises(StaleSubject):
            session.decide(
                stale,
                option="set-live",
                reason="must not overwrite the first transition",
            )


def test_proposal_expected_current_is_an_atomic_first_cas() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "expected-current-api", space=demo_qa_space, scope=sp.ROOT
        )
        baseline = runnable.configure().resolution
        candidate = runnable.configure(values={"splitter": "phrases"}).resolution
        concurrent = runnable.configure(
            values={"splitter": "words", "top_k": 1}
        ).resolution

        initial = session.propose_live(
            name="production",
            release=baseline,
            evidence=["evaluation:baseline"],
            reason="establish production",
        )
        session.decide(initial, option="set-live", reason="apply baseline")

        def decision_count() -> int:
            return len(
                session.query(
                    RecordFilter(record="decision", act="deployments.set-live")
                ).records
            )

        before = decision_count()
        bound = session.propose_live(
            name="production",
            release=candidate,
            expected_current=baseline,
            evidence=["evaluation:candidate-vs-baseline"],
            reason="bind to the evaluated baseline",
        )
        assert bound.from_manifest == baseline.id
        assert decision_count() == before + 1

        with pytest.raises(StaleSubject) as stale_before:
            session.propose_live(
                name="production",
                release=concurrent,
                expected_current=candidate.id,
                evidence=["evaluation:wrong-baseline"],
                reason="refuse a baseline production never served",
            )
        assert stale_before.value.current == baseline.id
        assert stale_before.value.pinned == candidate.id
        assert decision_count() == before + 1

        mover = session.propose_live(
            name="production",
            release=concurrent,
            expected_current=baseline.id,
            evidence=["evaluation:concurrent-vs-baseline"],
            reason="stage a concurrent valid move",
        )
        session.decide(mover, option="set-live", reason="move production first")

        with pytest.raises(StaleSubject):
            session.decide(
                bound,
                option="set-live",
                reason="the existing set-live CAS still refuses",
            )

        after_move = decision_count()
        with pytest.raises(StaleSubject):
            session.propose_live(
                name="production",
                release=candidate,
                expected_current=baseline,
                evidence=["evaluation:stale-after-move"],
                reason="production moved before this proposal",
            )
        assert decision_count() == after_move
        assert session.live("production").release.id == concurrent.id

        with pytest.raises(TypeError, match="exact canonical"):
            session.propose_live(
                name="production",
                release=candidate,
                expected_current="manifest/not-canonical",
                evidence=["evaluation:invalid-pin"],
                reason="legacy and shorthand identities are forbidden",
            )
        assert decision_count() == after_move

        with pytest.raises(sp.Conflict, match="exact canonical"):
            session._request(
                "POST",
                "/deployments/proposals",
                json={
                    "name": "production",
                    "release": candidate.id,
                    "expected_current": concurrent.id.removeprefix("sp://"),
                    "evidence": ["evaluation:wire-invalid-pin"],
                    "reason": "the Gate must independently refuse shorthand",
                },
            )
        assert decision_count() == after_move


def test_nothing_live_pins_the_first_activation() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "nothing-live-api", space=demo_qa_space, scope=sp.ROOT
        )
        seed = runnable.configure().resolution
        replacement = runnable.configure(values={"splitter": "phrases"}).resolution

        def decision_count() -> int:
            return len(
                session.query(
                    RecordFilter(record="decision", act="deployments.set-live")
                ).records
            )

        first = session.propose_live(
            name="production",
            release=seed,
            expected_current=sp.NOTHING_LIVE,
            evidence=["seed: first activation"],
            reason="seed a virgin deployment",
        )
        assert first.from_manifest is None
        session.decide(first, option="set-live", reason="apply the seed")
        assert session.live("production").release.id == seed.id

        # The same seed replayed against a live deployment refuses, typed —
        # the stale-seed silent-reactivation class dies here.
        before = decision_count()
        with pytest.raises(StaleSubject) as refused:
            session.propose_live(
                name="production",
                release=seed,
                expected_current=sp.NOTHING_LIVE,
                evidence=["seed: stale replay"],
                reason="a stale seed must not re-activate",
            )
        assert refused.value.current == seed.id
        assert refused.value.pinned is None
        assert decision_count() == before

        # Absence pinned on a DIFFERENT name still applies: the pin is
        # per-deployment, never gate-wide.
        other = session.propose_live(
            name="preprod",
            release=replacement,
            expected_current=sp.NOTHING_LIVE,
            evidence=["seed: sibling deployment"],
            reason="seed a second virgin deployment",
        )
        session.decide(other, option="set-live", reason="apply the sibling seed")
        assert session.live("preprod").release.id == replacement.id


def test_two_virgin_seed_proposals_apply_exactly_once() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "nothing-live-race", space=demo_qa_space, scope=sp.ROOT
        )
        seed = runnable.configure().resolution
        rival = runnable.configure(values={"splitter": "phrases"}).resolution

        first = session.propose_live(
            name="production",
            release=seed,
            expected_current=sp.NOTHING_LIVE,
            evidence=["seed: first proposer"],
            reason="seed while virgin",
        )
        second = session.propose_live(
            name="production",
            release=rival,
            expected_current=sp.NOTHING_LIVE,
            evidence=["seed: second proposer"],
            reason="also seed while virgin",
        )

        session.decide(first, option="set-live", reason="first apply wins")
        with pytest.raises(StaleSubject):
            session.decide(
                second,
                option="set-live",
                reason="the loser must not overwrite the winner",
            )
        assert session.live("production").release.id == seed.id


def test_the_gate_refuses_pinning_a_release_and_absence_together() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "nothing-live-wire", space=demo_qa_space, scope=sp.ROOT
        )
        release = runnable.configure().resolution

        with pytest.raises(sp.Conflict, match="mutually exclusive"):
            session._request(
                "POST",
                "/deployments/proposals",
                json={
                    "name": "production",
                    "release": release.id,
                    "expected_current": release.id,
                    "expected_absent": True,
                    "evidence": ["seed: contradictory pins"],
                    "reason": "the Gate must refuse a contradictory precondition",
                },
            )


def test_an_explicit_none_pin_is_refused_and_leaving_it_out_stays_unbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "explicit-none-pin", space=demo_qa_space, scope=sp.ROOT
        )
        first = runnable.configure().resolution
        second = runnable.configure(values={"splitter": "phrases"}).resolution

        def propose(release: object, **pin: object) -> sp.Decision:
            return session.propose_live(
                name="production", release=release, evidence=[], reason="a move", **pin
            )

        def refuses_none(release: object) -> None:
            with monkeypatch.context() as patched:
                patched.setattr(
                    sp.Session,
                    "_request",
                    lambda *_args, **_kwargs: pytest.fail("a request was sent"),
                )
                with pytest.raises(
                    TypeError, match=r"expected_current=None.*leave it out.*NOTHING_LIVE"
                ):
                    propose(release, expected_current=None)

        refuses_none(first)
        refuses_none(sp.NOTHING_LIVE)
        session.decide(propose(first), option="set-live", reason="first activation")
        refuses_none(second)
        refuses_none(sp.NOTHING_LIVE)

        assert propose(second).from_manifest == first.id
        off = propose(sp.NOTHING_LIVE)
        assert (off.from_manifest, off.to_manifest) == (first.id, None)
        session.decide(off, option="set-live", reason="take it off")
        assert session.live("production").release is None
        refuses_none(second)

        back = propose(second, expected_current=sp.NOTHING_LIVE)
        session.decide(back, option="set-live", reason="bring it back")
        assert propose(first, expected_current=second.id).from_manifest == second.id
        with pytest.raises(StaleSubject):
            propose(first, expected_current=first)


def test_the_gate_refuses_a_null_pin_and_takes_a_proposal_that_leaves_it_out() -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "null-pin-wire", space=demo_qa_space, scope=sp.ROOT
        )
        release = runnable.configure().resolution
        body = {
            "name": "production",
            "release": release.id,
            "evidence": [],
            "reason": "a move",
        }

        def proposals() -> int:
            return len(session.decisions.list(act="deployments.set-live"))

        for absent in ({}, {"expected_absent": False}, {"expected_absent": True}):
            with pytest.raises(sp.SpError, match=r"422.*leave the field out"):
                session._request(
                    "POST",
                    "/deployments/proposals",
                    json={**body, **absent, "expected_current": None},
                )
        assert proposals() == 0

        unbound = session._request("POST", "/deployments/proposals", json=body)
        assert (unbound["status"], unbound["to_manifest"]) == ("pending", release.id)
        assert proposals() == 1


def test_the_client_sends_a_pin_only_when_one_is_stated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sp.local.sandbox(operator="test") as world:
        session = world.login()
        runnable = session.runnables.register(
            "stated-pin-wire", space=demo_qa_space, scope=sp.ROOT
        )
        release = runnable.configure().resolution
        sent: list[dict[str, object]] = []
        request = sp.Session._request

        def recorded(self: sp.Session, method: str, path: str, **kwargs: object) -> object:
            if path == "/deployments/proposals":
                sent.append(dict(kwargs["json"]))
            return request(self, method, path, **kwargs)

        monkeypatch.setattr(sp.Session, "_request", recorded)

        def propose(**pin: object) -> sp.Decision:
            return session.propose_live(
                name="production", release=release, evidence=[], reason="a move", **pin
            )

        session.decide(propose(), option="set-live", reason="first activation")
        propose(expected_current=release)
        with pytest.raises(StaleSubject):
            propose(expected_current=sp.NOTHING_LIVE)

        assert [
            (body.get("expected_current", "left out"), body["expected_absent"])
            for body in sent
        ] == [("left out", False), (release.id, False), ("left out", True)]
