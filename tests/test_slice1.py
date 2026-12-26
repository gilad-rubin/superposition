from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from inspect import signature
from pathlib import Path
from typing import Annotated, Any, Sequence, Union

import httpx
import pytest
from hypergraph import Graph, node
from hypster import HP, explore
from hypster.hpo.optuna import suggest_values

import sp
from sp import (
    Actor,
    ApprovalRequired,
    AuthorizationRefused,
    Decision,
    Manifest,
    SpError,
    TransitionReceipt,
    init_gate,
)
from projects.handbook_demo import demo_qa_space
from sp.local import InProcessGate, InProcessGateServer, mutating_headers


# A fixed 20s ceiling on subprocess startup flakes under machine load
# (parallel builds, `-n4` workers competing for CPU/process-spawn
# bandwidth): the child interpreter is slow to boot, not stuck. The
# poll-until-ready loop below already returns the instant /health answers;
# only the ceiling needs to be generous and load-independent (real
# failure, 2026-07-11: "gate did not start within 20 seconds" under load).
_GATE_STARTUP_DEADLINE_SECONDS = 120.0


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _start_physical_gate(data_dir: Path, port: int) -> subprocess.Popen[str]:
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "sp.gate",
            "serve",
            "--data-dir",
            str(data_dir),
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}/health"
    deadline = time.monotonic() + _GATE_STARTUP_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            raise AssertionError(f"gate exited during startup:\n{output}")
        try:
            if httpx.get(url, timeout=0.2).status_code == 200:
                return process
        except httpx.HTTPError:
            time.sleep(0.05)
    process.terminate()
    raise AssertionError(
        f"gate did not start within {_GATE_STARTUP_DEADLINE_SECONDS:.0f} seconds"
    )


@dataclass(frozen=True)
class World:
    data_dir: Path
    operator: sp.Session
    expert: sp.Session
    agent: sp.Session
    process: InProcessGate
    sp_world: sp.World


@pytest.fixture
def world(tmp_path: Path, gate_server: InProcessGateServer) -> World:
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    operator = sp_world.login(bootstrap.credential)
    dan = operator.actors.add(
        name="dan", kind="human", role="expert", reason="slice1 expert"
    )
    ingest_bot = operator.actors.add(
        name="ingest-bot", kind="agent", role="agent", reason="slice1 ingest agent"
    )
    current = World(
        data_dir=data_dir,
        operator=operator,
        expert=sp_world.login(dan.credential),
        agent=sp_world.login(ingest_bot.credential),
        process=process,
        sp_world=sp_world,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


def test_c1_fresh_world_bootstraps_and_registers_every_actor_through_the_gate(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "gate"
    assert not data_dir.exists()

    bootstrap = init_gate(data_dir, operator="maya")
    # The receipt carries a credential, never a server filesystem path.
    assert not hasattr(bootstrap, "key_path")

    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    try:
        gate = sp_world.login(bootstrap.credential)
        dan = gate.actors.add(
            name="dan", kind="human", role="expert", reason="slice1 expert"
        )
        ingest_bot = gate.actors.add(
            name="ingest-bot", kind="agent", role="agent", reason="slice1 agent"
        )

        actors = gate.list_actors()
        assert [(actor.name, actor.kind, actor.role) for actor in actors] == [
            ("maya", "human", "operator"),
            ("dan", "human", "expert"),
            ("ingest-bot", "agent", "agent"),
        ]
        # Each receipt's credential logs in over HTTP alone (no shared disk).
        assert sp_world.login(dan.credential).me.name == "dan"
        assert sp_world.login(ingest_bot.credential).me.name == "ingest-bot"
        aliased = gate.set_actor_alias(
            dan.actor.id,
            system="phoenix",
            alias="dan@example.test",
            reason="bind dan to his Phoenix identity",
        )
        assert aliased.aliases == {"phoenix": "dan@example.test"}
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


def test_c2_same_values_mint_same_resolution_and_one_change_mints_another(
    world: World,
) -> None:
    runnable = world.operator.runnables.register(
        "demo-qa", space=demo_qa_space, scope=sp.ROOT
    )
    assert runnable.runnable.input_signature == {"query": "str"}
    assert world.operator.runnables.list() == [runnable.runnable]

    first = runnable.configure(values={"top_k": 2, "splitter": "words"}).resolution
    repeated = runnable.configure(values={"top_k": 2, "splitter": "words"}).resolution
    changed = runnable.configure(values={"top_k": 1, "splitter": "words"}).resolution

    assert first.id == repeated.id
    assert changed.id != first.id


def test_runnable_input_signature_is_derived_from_each_instantiated_runtime(
    world: World,
) -> None:
    def switching_space(hp: HP) -> Graph:
        mode = hp.select(
            ["question", "document"],
            name="mode",
            default="question",
            options_only=True,
        )
        if mode == "question":

            @node(output_name="answer")
            def answer_question(question: str) -> str:
                return question

            return Graph([answer_question], name="switching")

        @node(output_name="answer")
        def answer_document(document: bytes) -> str:
            return document.decode("utf-8")

        return Graph([answer_document], name="switching")

    assert (
        "input_signature" not in signature(world.operator.runnables.register).parameters
    )
    runnable = world.operator.runnables.register(
        "switching", space=switching_space, scope=sp.ROOT
    )

    assert runnable.runnable.input_signature == {"question": "str"}
    assert runnable.input_signature(values={"mode": "document"}) == {
        "document": "bytes"
    }

    def annotated_union_space(hp: HP) -> Graph:
        del hp

        @node(output_name="answer")
        def answer(value: Annotated[Union[str, bytes], "caller-owned"]) -> str:
            return str(value)

        return Graph([answer], name="annotated-union")

    annotated_union = world.operator.runnables.register(
        "annotated-union", space=annotated_union_space, scope=sp.ROOT
    )
    assert annotated_union.runnable.input_signature == {"value": "str | bytes"}


def test_c3_resolution_records_chosen_defaults_taken_branch_and_changed_default(
    world: World,
) -> None:
    runnable = world.operator.runnables.register(
        "demo-qa", space=demo_qa_space, scope=sp.ROOT
    )
    resolution = runnable.configure(values={"top_k": 1}).resolution

    assert resolution.chosen == {"top_k": 1}
    assert resolution.defaulted == {"splitter": "words", "word_minimum_score": 1}
    assert resolution.branches == ["splitter=words"]

    defaults = {"top_k": 2}

    def changing_default_space(hp: HP) -> Graph:
        top_k = hp.int(defaults["top_k"], name="top_k")

        @node(output_name="answer")
        def answer(query: str) -> str:
            return f"{query}:{top_k}"

        return Graph([answer], name="changing_default")

    changing = world.operator.runnables.register(
        "changing-default", space=changing_default_space, scope=sp.ROOT
    )
    before = changing.configure().resolution
    defaults["top_k"] = 3
    after = changing.configure().resolution

    assert before.defaulted["top_k"] == 2
    assert after.defaulted["top_k"] == 3
    assert before.parameters[0].default == 2
    assert after.parameters[0].default == 3


def test_c4_explore_and_optuna_observe_branch_conditional_top_k_bounds() -> None:
    words = explore(demo_qa_space, values={"splitter": "words"}, return_schema=True)
    phrases = explore(demo_qa_space, values={"splitter": "phrases"}, return_schema=True)
    word_top_k = next(item for item in words.parameters if item.path == "top_k")
    phrase_top_k = next(item for item in phrases.parameters if item.path == "top_k")

    assert (word_top_k.default_value, word_top_k.maximum) == (2, 3)
    assert (phrase_top_k.default_value, phrase_top_k.maximum) == (1, 1)

    class PhraseTrial:
        def __init__(self) -> None:
            self.calls: list[tuple[str, int, int]] = []

        def suggest_categorical(self, name: str, options: Sequence[Any]) -> Any:
            return "phrases" if name == "splitter" else options[0]

        def suggest_int(
            self,
            name: str,
            low: int,
            high: int,
            step: int | None = None,
            log: bool = False,
        ) -> int:
            del step, log
            self.calls.append((name, low, high))
            return high

    trial = PhraseTrial()
    values = suggest_values(trial, demo_qa_space)

    assert values["splitter"] == "phrases"
    assert values["top_k"] == 1
    assert ("top_k", 1, 1) in trial.calls


def _park_agent_create(world: World, *, name: str, reason: str) -> Decision:
    with pytest.raises(ApprovalRequired) as parked:
        world.agent.instances.create(scope=sp.ROOT,
            kind="knowledge-base",
            name=name,
            using="demo-qa",
            values={"top_k": 2},
            reason=reason,
        )
    assert parked.value.decision.status == "pending"
    return world.operator.decision(parked.value.decision.id)


def test_c5a_superseded_resolve_verb_is_absent(
    world: World,
) -> None:
    world.operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    proposal = _park_agent_create(
        world,
        name="handbook-kb",
        reason="park one exact create candidate",
    )
    assert isinstance(proposal, Decision)
    decisions_before = world.operator.decisions.list()

    with pytest.raises(AuthorizationRefused, match="actor .*instances.create.*missing"):
        world.agent.decide(
            proposal.id,
            option="create",
            reason="agent attempts the human-only apply",
        )

    assert world.operator.decisions.list() == decisions_before
    assert world.operator.instances.list() == []
    assert not hasattr(world.agent, "resolve_" + "decision")
    assert not hasattr(world.agent, "apply_" + "decision")
    assert hasattr(world.agent, "decide")


def test_c5b_spoofed_by_field_is_refused_and_creates_no_record(world: World) -> None:
    before = world.operator.decisions.list()
    response = httpx.post(
        world.process.url + "/instances",
        headers=mutating_headers(world.agent),
        json={
            "name": "spoof-attempt",
            "kind": "knowledge-base",
            "resolution": {},
            "reason": "claim another actor",
            "by": world.operator.list_actors()[0].id,
        },
    )

    assert response.status_code == 422
    assert world.operator.decisions.list() == before


def test_w2_refusal_envelope_reaches_wire_and_public_client(world: World) -> None:
    dan = next(actor for actor in world.operator.list_actors() if actor.name == "dan")

    response = httpx.put(
        world.process.url + f"/actors/{dan.id}/aliases/phoenix",
        headers=mutating_headers(world.agent),
        json={"alias": "maya@example.test", "reason": "an agent may not alias"},
    )
    reason = response.json()["context"]["reason"]
    assert response.status_code == 403
    assert response.json() == {
        "decision": False,
        "context": {"reason": reason, "policy_version": "1"},
    }
    assert world.agent.me.actor.id in reason
    assert "actors.alias" in reason
    assert "sp://scope/root" in reason
    assert "missing" in reason

    with pytest.raises(AuthorizationRefused, match="actors.alias.*missing") as caught:
        world.agent.set_actor_alias(
            dan.id,
            system="phoenix",
            alias="maya@example.test",
            reason="an agent may not alias",
        )
    assert caught.value.context == {"reason": reason, "policy_version": "1"}

    unchanged = next(
        actor for actor in world.operator.list_actors() if actor.id == dan.id
    )
    assert unchanged.aliases == {}


def test_c5d_agent_authorship_kind_comes_from_key_not_payload(world: World) -> None:
    world.operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    created = _park_agent_create(
        world,
        name="agent-authored-proposal",
        reason="propose only",
    )

    assert isinstance(created, Decision)
    assert created.proposed_by_kind == "agent"
    assert world.operator.decisions.list() == [created]


def test_c8_agent_proposes_kb_and_human_births_version_from_the_same_resolution(
    world: World,
) -> None:
    world.operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    proposal = _park_agent_create(
        world,
        name="handbook-kb",
        reason="prepare the deterministic demo corpus",
    )

    assert isinstance(proposal, Decision)
    assert proposal.status == "pending"
    assert proposal.proposed_by_kind == "agent"
    assert world.operator.instances.list() == []
    proposed_resolution = world.operator.list_resolutions()
    assert len(proposed_resolution) == 1
    assert proposal.to_manifest is not None

    created = world.expert.decide(
        proposal.id,
        option="create",
        reason="approve the deterministic demo corpus",
    )

    assert isinstance(created, Manifest)
    assert created.role == "instance-version"
    assert created.version == 1
    assert created.id == proposal.to_manifest
    assert created.authorized_by == proposal.id
    resolved_proposal = world.operator.decisions.list()[0]
    assert isinstance(resolved_proposal.application, TransitionReceipt)
    assert resolved_proposal.application.to_manifest == created.id
    assert created.by_kind == "agent"
    assert resolved_proposal.resolved_by_kind == "human"
    assert resolved_proposal.resolution_authorization_decision is not None
    assert resolved_proposal.resolution_policy_version == "1"
    instances = world.operator.instances.list()
    assert len(instances) == 1
    assert instances[0].birth_resolution == created.birth_resolution
    assert instances[0].current_version == created.id
    assert (
        world.data_dir / "blobs" / f"{created.content_ref.removeprefix('sha256:')}.json"
    ).is_file()
    resolved_proposal = world.operator.decisions.list()[0]
    assert resolved_proposal.status == "resolved"
    assert isinstance(resolved_proposal.application, TransitionReceipt)
    assert resolved_proposal.application.from_manifest is None
    assert resolved_proposal.application.to_manifest == created.id


def test_c9_resolve_dereferences_every_minted_id_with_links(world: World) -> None:
    world.operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    proposal = _park_agent_create(
        world,
        name="handbook-kb",
        reason="propose the KB",
    )
    assert isinstance(proposal, Decision)
    version = world.expert.decide(
        proposal.id,
        option="create",
        reason="birth the KB from the parked decision",
    )
    assert isinstance(version, Manifest)
    actor_id = next(
        actor.id for actor in world.operator.list_actors() if actor.name == "dan"
    )

    resolution = world.operator.resolve(version.birth_resolution)
    resolved_version = world.operator.resolve(version.id)
    decision = next(
        item for item in world.operator.decisions.list() if item.id == proposal.id
    )
    actor = next(item for item in world.operator.list_actors() if item.id == actor_id)

    assert isinstance(resolution, Manifest)
    assert resolution.principal
    assert resolution.authorization_decision is not None
    assert resolution.policy_version == "1"
    assert isinstance(resolved_version, Manifest)
    assert resolved_version.birth_resolution == resolution.id
    assert isinstance(decision, Decision)
    assert isinstance(decision.application, TransitionReceipt)
    assert decision.application.to_manifest == resolved_version.id
    assert isinstance(actor, Actor)
    assert actor.id == actor_id


@pytest.mark.acceptance
def test_c7_hammer_applies_one_resolution_and_keeps_concurrent_mints_consistent(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "physical-concurrency-gate"
    bootstrap = init_gate(data_dir, operator="maya")
    port = _free_port()
    process = _start_physical_gate(data_dir, port)
    sp_world = sp.connect(f"http://127.0.0.1:{port}")
    operator = sp_world.login(bootstrap.credential)
    dan = operator.actors.add(
        name="dan", kind="human", role="expert", reason="slice1 expert"
    )
    ingest_bot = operator.actors.add(
        name="ingest-bot", kind="agent", role="agent", reason="slice1 ingest agent"
    )
    world = World(
        data_dir=data_dir,
        operator=operator,
        expert=sp_world.login(dan.credential),
        agent=sp_world.login(ingest_bot.credential),
        process=process,  # type: ignore[arg-type]
        sp_world=sp_world,
    )
    try:
        _assert_concurrent_gate_behavior(world)
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


def _assert_concurrent_gate_behavior(world: World) -> None:
    world.operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    decision = _park_agent_create(
        world,
        name="one-winner",
        reason="hammer the exact transition",
    )
    assert isinstance(decision, Decision)

    # 12 threads, 12 workers, one attempt each: force every attempt to fire
    # the instant all 12 are lined up, instead of hoping the pool happens
    # to dispatch them close enough together. This makes the "exactly one
    # winner" hammer adversarial by construction rather than by luck of
    # scheduling -- and it stays adversarial under machine load, where an
    # un-barriered pool could let attempts trickle out staggered enough
    # that fewer of them ever truly race.
    liftoff = threading.Barrier(12)

    def attempt_resolution(index: int) -> Manifest | SpError:
        liftoff.wait(timeout=_GATE_STARTUP_DEADLINE_SECONDS)
        try:
            return world.expert.decide(
                decision.id,
                option="create",
                reason=f"attempt {index}",
            )
        except SpError as error:
            return error

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(attempt_resolution, range(12)))

    applied = [outcome for outcome in outcomes if isinstance(outcome, Manifest)]
    refused = [outcome for outcome in outcomes if isinstance(outcome, SpError)]
    assert len(applied) == 1, [str(outcome) for outcome in refused]
    assert len(refused) == 11
    stored = world.operator.decisions.list()
    assert len(stored) == 1
    assert isinstance(stored[0].application, TransitionReceipt)
    assert stored[0].application.model_dump(mode="json") == {
        "from_manifest": None,
        "to_manifest": applied[0].id,
        "applied_by": world.expert.me.actor.id,
    }
    assert stored[0].resolution_authorization_decision is not None

    runnable = world.operator.runnable("demo-qa", space=demo_qa_space)
    existing_resolution_ids = {
        record.id for record in world.operator.list_resolutions()
    }

    def mint(index: int) -> str:
        return runnable.configure(values={"top_k": 1 + index % 2}).resolution.id

    with ThreadPoolExecutor(max_workers=12) as pool:
        resolution_ids = list(pool.map(mint, range(24)))

    assert len(set(resolution_ids)) == 2
    assert {record.id for record in world.operator.list_resolutions()} == (
        existing_resolution_ids | set(resolution_ids)
    )
    assert all(
        world.operator.resolve(record_id).id == record_id
        for record_id in resolution_ids
    )


def test_c7_in_process_concurrency_counterpart(world: World) -> None:
    _assert_concurrent_gate_behavior(world)
