from __future__ import annotations

import os
import re
import hashlib
import inspect
import json
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from agents import Model, ModelProvider, ModelResponse, ModelTracing, Usage
from agents.agent_output import AgentOutputSchemaBase
from agents.handoffs import Handoff
from agents.model_settings import ModelSettings
from agents.tool import Tool
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from openai.types.responses.response_prompt_param import ResponsePromptParam
from phoenix.client import Client

from projects.handbook_demo import (
    CITE_SOURCES_INSTRUCTION,
    HandbookJudge,
    HandbookSession as Gate,
    handbook_agent_space,
    handbook_judge_space,
    load_serving_profile,
    split_serving_profile,
    page_index_space,
    runbook_ingest_space,
    text_pdf_bytes,
)
from hypster import HP

import sp
from sp import (
    AgentRun,
    ApprovalRequired,
    AuthorizationRefused,
    ComparisonRefusal,
    Conflict,
    Decision,
    EvaluationDependencyError,
    Manifest,
    GoldenAdmissionProposal,
    NotFound,
    StaleSubject,
    PhoenixBridge,
    init_gate,
)
from sp.local import (
    InMemoryBridge,
    InProcessGate,
    InProcessGateServer,
    checkpoint_world,
    copy_world,
    mutating_headers,
    session_credential,
    worker_identity,
)
from scripts.handbook_demo_loop import add_index, upload as run_upload


CORPUS = Path(__file__).resolve().parents[1] / "projects/handbook_demo/corpus"
SLA_RUNBOOK = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
QUESTION = "What service credit does the SLA runbook specify?"
END_USER_ID = "workspace-user-42"
PHOENIX_SECRET = "slice4-server-secret-slice4-server-1234a"
PHOENIX_ADMIN_SECRET = "slice4-admin-secret-slice4-admin-1234a"


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_http(
    process: subprocess.Popen[str],
    url: str,
    timeout: float,
    log_path: Path | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            output = log_path.read_text(encoding="utf-8") if log_path else ""
            raise AssertionError(f"process exited during startup:\n{output}")
        try:
            if httpx.get(url, timeout=0.2).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.05)
    process.terminate()
    process.wait(timeout=10)
    raise AssertionError(f"process did not start within {timeout} seconds: {url}")


@dataclass(frozen=True)
class PhoenixIdentity:
    user_id: str
    api_key: str


@dataclass(frozen=True)
class PhoenixWorld:
    url: str
    dan: PhoenixIdentity
    machine: PhoenixIdentity
    process: subprocess.Popen[str]


def _create_phoenix_user(
    url: str, *, username: str, email: str, password: str
) -> PhoenixIdentity:
    admin_headers = {"Authorization": f"Bearer {PHOENIX_ADMIN_SECRET}"}
    response = httpx.post(
        f"{url}/v1/users",
        headers=admin_headers,
        json={
            "user": {
                "auth_method": "LOCAL",
                "email": email,
                "username": username,
                "role": "MEMBER",
                "password": password,
            },
            "send_welcome_email": False,
        },
        timeout=10,
    )
    response.raise_for_status()
    user_id = str(response.json()["data"]["id"])
    with httpx.Client(timeout=10) as session:
        login = session.post(
            f"{url}/auth/login", json={"email": email, "password": password}
        )
        login.raise_for_status()
        key_response = session.post(
            f"{url}/graphql",
            json={
                "query": (
                    'mutation { createUserApiKey(input: {name: "slice4-test"}) '
                    "{ jwt apiKey { id } } }"
                )
            },
        )
        key_response.raise_for_status()
        body = key_response.json()
    assert "errors" not in body
    api_key = str(body["data"]["createUserApiKey"]["jwt"])
    principal = httpx.get(
        f"{url}/v1/user",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=10,
    )
    principal.raise_for_status()
    assert principal.json()["data"]["id"] == user_id
    return PhoenixIdentity(user_id=user_id, api_key=api_key)


@pytest.fixture(scope="session")
def phoenix_world(tmp_path_factory: pytest.TempPathFactory) -> PhoenixWorld:
    working_dir = tmp_path_factory.mktemp("slice4-phoenix")
    port = _free_port()
    environment = os.environ.copy()
    environment.update(
        {
            "PHOENIX_HOST": "127.0.0.1",
            "PHOENIX_PORT": str(port),
            "PHOENIX_GRPC_PORT": str(_free_port()),
            "PHOENIX_WORKING_DIR": str(working_dir),
            "PHOENIX_ENABLE_AUTH": "True",
            "PHOENIX_SECRET": PHOENIX_SECRET,
            "PHOENIX_ADMIN_SECRET": PHOENIX_ADMIN_SECRET,
            "PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD": "Admin-pass-1234!",
            "PHOENIX_DISABLE_RATE_LIMIT": "True",
        }
    )
    log_path = working_dir / "server.log"
    with log_path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [str(Path(sys.executable).with_name("phoenix")), "serve"],
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
    url = f"http://127.0.0.1:{port}"
    _wait_for_http(process, f"{url}/readyz", 90, log_path)
    try:
        dan = _create_phoenix_user(
            url,
            username="dan",
            email="dan@example.com",
            password="Dan-pass-1234!",
        )
        machine = _create_phoenix_user(
            url,
            username="unmapped-machine",
            email="machine@example.com",
            password="Machine-pass-1234!",
        )
        yield PhoenixWorld(url=url, dan=dan, machine=machine, process=process)
    finally:
        process.terminate()
        process.wait(timeout=15)


@dataclass(frozen=True)
class World:
    data_dir: Path
    operator: Gate
    expert: Gate
    agent: Gate
    bridge: PhoenixBridge
    phoenix: PhoenixWorld | None
    process: InProcessGate
    sp_world: sp.World


@dataclass(frozen=True)
class GoldenWorldSeed:
    data_dir: Path
    operator_credential: sp.Credential
    expert_credential: sp.Credential
    agent_credential: sp.Credential


@pytest.fixture(scope="session")
def memory_golden_handbook_world(
    tmp_path_factory: pytest.TempPathFactory,
    gate_server: InProcessGateServer,
) -> GoldenWorldSeed:
    data_dir = tmp_path_factory.mktemp("memory-handbook-golden-world") / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    operator = Gate(sp_world, bootstrap.credential)
    expert_actor = operator.actors.add(
        name="dan", kind="human", role="expert", reason="golden-world expert"
    )
    agent_actor = operator.actors.add(
        name="noam", kind="agent", role="agent", reason="golden-world ingest agent"
    )
    operator.set_actor_alias(
        expert_actor.actor.id,
        system="phoenix",
        alias="memory-dan-user",
        reason="bind dan to his Phoenix identity",
    )
    seed_world = World(
        data_dir=data_dir,
        operator=operator,
        expert=Gate(sp_world, expert_actor.credential),
        agent=Gate(sp_world, agent_actor.credential),
        bridge=InMemoryBridge(
            project_name="memory-golden-world",
            principal_user_id="memory-dan-user",
        ),
        phoenix=None,
        process=process,
        sp_world=sp_world,
    )
    _prepare_handbook_world(seed_world)
    sp_world.close()
    process.terminate()
    process.wait(timeout=10)
    checkpoint_world(data_dir)
    return GoldenWorldSeed(
        data_dir=data_dir,
        operator_credential=bootstrap.credential,
        expert_credential=expert_actor.credential,
        agent_credential=agent_actor.credential,
    )


@pytest.fixture
def memory_world(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    gate_server: InProcessGateServer,
    memory_golden_handbook_world: GoldenWorldSeed,
) -> World:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "master")
    data_dir = copy_world(
        memory_golden_handbook_world.data_dir,
        tmp_path,
        worker=worker,
        test=request.node.nodeid,
    )
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    current = World(
        data_dir=data_dir,
        operator=Gate(sp_world, memory_golden_handbook_world.operator_credential),
        expert=Gate(sp_world, memory_golden_handbook_world.expert_credential),
        agent=Gate(sp_world, memory_golden_handbook_world.agent_credential),
        bridge=InMemoryBridge(
            project_name=f"memory-{request.node.name}",
            principal_user_id="memory-dan-user",
        ),
        phoenix=None,
        process=process,
        sp_world=sp_world,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture(scope="session")
def golden_handbook_world(
    tmp_path_factory: pytest.TempPathFactory,
    phoenix_world: PhoenixWorld,
    gate_server: InProcessGateServer,
) -> GoldenWorldSeed:
    data_dir = tmp_path_factory.mktemp("handbook-golden-world") / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    project_name = worker_identity(
        worker=os.environ.get("PYTEST_XDIST_WORKER", "master"),
        test="golden-handbook-world",
    ).phoenix_project
    process = gate_server.mount(
        data_dir,
        phoenix_url=phoenix_world.url,
        phoenix_project=project_name,
        phoenix_api_key=phoenix_world.dan.api_key,
    )
    sp_world = sp.connect(process.url)
    operator = Gate(sp_world, bootstrap.credential)
    expert_actor = operator.actors.add(
        name="dan", kind="human", role="expert", reason="golden-world expert"
    )
    agent_actor = operator.actors.add(
        name="noam", kind="agent", role="agent", reason="golden-world ingest agent"
    )
    operator.set_actor_alias(
        expert_actor.actor.id,
        system="phoenix",
        alias=phoenix_world.dan.user_id,
        reason="bind dan to his Phoenix identity",
    )
    seed_world = World(
        data_dir=data_dir,
        operator=operator,
        expert=Gate(sp_world, expert_actor.credential),
        agent=Gate(sp_world, agent_actor.credential),
        bridge=PhoenixBridge(
            phoenix_world.url,
            project_name=project_name,
            api_key=phoenix_world.dan.api_key,
        ),
        phoenix=phoenix_world,
        process=process,
        sp_world=sp_world,
    )
    _prepare_handbook_world(seed_world)
    sp_world.close()
    process.terminate()
    process.wait(timeout=10)
    checkpoint_world(data_dir)
    return GoldenWorldSeed(
        data_dir=data_dir,
        operator_credential=bootstrap.credential,
        expert_credential=expert_actor.credential,
        agent_credential=agent_actor.credential,
    )


@pytest.fixture
def world(
    tmp_path: Path,
    phoenix_world: PhoenixWorld,
    request: pytest.FixtureRequest,
    gate_server: InProcessGateServer,
    golden_handbook_world: GoldenWorldSeed,
) -> World:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "master")
    data_dir = copy_world(
        golden_handbook_world.data_dir,
        tmp_path,
        worker=worker,
        test=request.node.nodeid,
    )
    project_name = worker_identity(
        worker=worker,
        test=request.node.nodeid,
    ).phoenix_project
    process = gate_server.mount(
        data_dir,
        phoenix_url=phoenix_world.url,
        phoenix_project=project_name,
        phoenix_api_key=phoenix_world.dan.api_key,
    )
    sp_world = sp.connect(process.url)
    operator = Gate(sp_world, golden_handbook_world.operator_credential)
    current = World(
        data_dir=data_dir,
        operator=operator,
        expert=Gate(sp_world, golden_handbook_world.expert_credential),
        agent=Gate(sp_world, golden_handbook_world.agent_credential),
        bridge=PhoenixBridge(
            phoenix_world.url,
            project_name=project_name,
            api_key=phoenix_world.dan.api_key,
        ),
        phoenix=phoenix_world,
        process=process,
        sp_world=sp_world,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


@dataclass(frozen=True)
class ObservedModelCall:
    system_instructions: str | None
    input: str | list[dict[str, Any]]


class RetrievalBoundaryModel(Model):
    def __init__(self, *, answer: str | None) -> None:
        self.answer = answer
        self.calls: list[ObservedModelCall] = []

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[dict[str, Any]],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> ModelResponse:
        assert len(tools) == 1
        self.calls.append(
            ObservedModelCall(system_instructions=system_instructions, input=input)
        )
        if len(self.calls) % 2 == 1:
            return ModelResponse(
                output=[
                    ResponseFunctionToolCall(
                        arguments='{"query":"Goodwill waiver incident review"}',
                        call_id="call_retrieve_1",
                        name=tools[0].name,  # type: ignore[union-attr]
                        type="function_call",
                    )
                ],
                usage=Usage(),
                response_id=None,
            )
        assert isinstance(input, list)
        tool_output = next(
            str(item["output"])
            for item in input
            if item.get("type") == "function_call_output"
        )
        source = re.search(r"Source: (.+), page (\d+)", tool_output)
        assert source is not None
        answer = self.answer
        if answer is None:
            answer = (
                "The runbook specifies Service credit 5 USD/seat by EOD."
                if "Support Ops - SLA credits and escalation" in tool_output
                else "The runbook gives no credit amount."
            )
        if CITE_SOURCES_INSTRUCTION in (system_instructions or ""):
            answer += f" [{source.group(1)}, p. {source.group(2)}]"
        return ModelResponse(
            output=[
                ResponseOutputMessage(
                    id="message_1",
                    content=[
                        ResponseOutputText(
                            annotations=[], text=answer, type="output_text"
                        )
                    ],
                    role="assistant",
                    status="completed",
                    type="message",
                )
            ],
            usage=Usage(),
            response_id=None,
        )

    def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async def empty() -> AsyncIterator[Any]:
            if False:
                yield None

        return empty()


class BoundaryModelProvider(ModelProvider):
    def __init__(self, answer: str | None) -> None:
        self.model = RetrievalBoundaryModel(answer=answer)

    def get_model(self, model_name: str | None) -> Model:
        assert model_name == "gpt-5.4-nano"
        return self.model


def _prepare_handbook_world(world: World) -> None:
    registered = {item.name for item in world.operator.runnables.list()}
    instances = {item.name for item in world.operator.instances.list()}
    if {"runbook-ingest", "handbook-agent"} <= registered and {
        "handbook-kb",
        "demo-workspace",
    } <= instances:
        return
    world.operator.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    world.operator.runnables.register(
        "handbook-agent", space=handbook_agent_space, scope=sp.ROOT
    )
    kb_version = world.expert.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="handbook-kb",
        using="runbook-ingest",
        reason="birth the runbook knowledge base",
    )
    assert isinstance(kb_version, Manifest)
    run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=SLA_RUNBOOK.name,
        content=SLA_RUNBOOK.read_bytes(),
        meta={"station": "Ops"},
        reason="ingest the SLA runbook",
        bridge=world.bridge,
    )
    kb_name, profile_values = split_serving_profile(load_serving_profile())
    profile_version = world.expert.instances.create(
        scope=sp.ROOT,
        kind="product-variant",
        name="demo-workspace",
        using="handbook-agent",
        values=profile_values,
        uses={"kb": world.expert.instances.select(f"knowledge-base/{kb_name}")},
        reason="birth the demo serving profile",
    )
    assert isinstance(profile_version, Manifest)


def _bad_answer(world: World):
    _prepare_handbook_world(world)
    return world.expert.runnable("handbook-agent", space=handbook_agent_space).ask(
        question=QUESTION,
        end_user_id=END_USER_ID,
        profile="demo-workspace",
        values={"use_citations": True},
        bridge=world.bridge,
        model_provider=BoundaryModelProvider("The runbook gives no credit amount."),
    )


def test_every_run_records_the_exact_knowledge_base_version_it_used(
    memory_world: World,
) -> None:
    """L-5's witness: the Resolution a run is stamped with NAMES the exact
    knowledge-base version that answered it — not a name that could drift."""
    world = memory_world
    _prepare_handbook_world(world)
    serving = world.expert.runnable("handbook-agent", space=handbook_agent_space)
    handbook_kb = world.expert.instances.select("knowledge-base/handbook-kb")

    answer = _bad_answer(world)
    recorded = world.operator.resolve(answer.resolution)

    assert recorded.uses == {"kb": handbook_kb.pin}
    assert answer.content[0] == handbook_kb.pin

    # Falsifier 1 — a profile bound to a DIFFERENT knowledge base records a
    # different version, with every other value identical.
    world.expert.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="second-kb",
        using="runbook-ingest",
        reason="a second corpus to bind against",
    )
    run_upload(
        world.expert.instances.select("knowledge-base/second-kb"),
        using="runbook-ingest",
        filename="second runbook.pdf",
        content=text_pdf_bytes(["The second corpus answers with its own evidence."]),
        meta={"station": "Ops"},
        reason="ingest the second corpus",
        bridge=world.bridge,
    )
    second_kb = world.expert.instances.select("knowledge-base/second-kb")
    world.expert.instances.create(
        scope=sp.ROOT,
        kind="product-variant",
        name="second-profile",
        using="handbook-agent",
        values=split_serving_profile(load_serving_profile())[1],
        uses={"kb": second_kb},
        reason="the same profile bound to the second corpus",
    )
    other = world.expert.runnable("handbook-agent", space=handbook_agent_space).ask(
        question=QUESTION,
        end_user_id=END_USER_ID,
        profile="second-profile",
        values={"use_citations": True},
        bridge=world.bridge,
        model_provider=BoundaryModelProvider("The runbook gives no credit amount."),
    )
    other_recorded = world.operator.resolve(other.resolution)

    assert other_recorded.uses == {"kb": second_kb.pin}
    assert other_recorded.uses != recorded.uses
    assert other_recorded.chosen == recorded.chosen
    assert other.resolution != answer.resolution

    # Falsifier 2 — the binding is a Track, not a freeze: when the bound KB
    # advances, the next run records the NEW version, and the two runs are
    # two different recorded identities.
    run_upload(
        handbook_kb,
        using="runbook-ingest",
        filename="sla addendum.pdf",
        content=text_pdf_bytes(["An addendum advances the handbook corpus."]),
        meta={"station": "Ops"},
        reason="advance the bound knowledge base",
        bridge=world.bridge,
    )
    advanced_kb = world.expert.instances.select("knowledge-base/handbook-kb")
    after = serving.ask(
        question=QUESTION,
        end_user_id=END_USER_ID,
        profile="demo-workspace",
        values={"use_citations": True},
        bridge=world.bridge,
        model_provider=BoundaryModelProvider("The runbook gives no credit amount."),
    )

    assert advanced_kb.pin != handbook_kb.pin
    assert world.operator.resolve(after.resolution).uses == {"kb": advanced_kb.pin}
    assert after.resolution != answer.resolution


def _park_golden(
    agent: Gate,
    reader: Gate,
    *,
    instance: str,
    source_trace_id: str,
    expected_answer: str,
    reason: str,
) -> Decision:
    with pytest.raises(ApprovalRequired) as parked:
        agent.propose_golden(
            instance=instance,
            source_trace_id=source_trace_id,
            expected_answer=expected_answer,
            reason=reason,
        )
    assert parked.value.context is not None
    assert parked.value.context["reason"] == "approval_required"
    assert parked.value.decision.id == parked.value.context["access_request"]["id"]
    return reader.decision(parked.value.decision.id)


@pytest.mark.acceptance
def test_k1_k2_k3_verdict_authorship_mapping_and_subject_integrity(
    world: World,
) -> None:
    answer = _bad_answer(world)
    verdict = world.expert.file_verdict(
        trace_id=answer.trace_id,
        correct=False,
        unsafe_omission=True,
        note="The answer omitted the runbook's explicit credit amount.",
    )

    assert verdict.id
    assert verdict.trace_id == answer.trace_id
    assert verdict.correct is False
    assert verdict.unsafe_omission is True
    assert verdict.note == "The answer omitted the runbook's explicit credit amount."
    assert verdict.source == "human"
    dan = next(actor for actor in world.operator.list_actors() if actor.name == "dan")
    assert verdict.actor == dan.id

    repeated = world.expert.file_verdict(
        trace_id=answer.trace_id,
        correct=True,
        unsafe_omission=False,
        note="Dan corrected his review.",
    )
    assert repeated.id == verdict.id
    mapped = world.expert.verdicts(answer.trace_id)
    assert len(mapped) == 1
    assert mapped[0].id == verdict.id
    assert mapped[0].correct is True

    root = next(
        span
        for span in world.bridge.wait_for_trace(
            trace_id=answer.trace_id, timeout=3
        ).spans
        if not span.parent_id
    )
    machine_client = Client(
        base_url=world.phoenix.url,
        api_key=world.phoenix.machine.api_key,
    )
    machine_annotation = machine_client.spans.add_span_annotation(
        span_id=root.id,
        annotation_name="expert-verdict",
        annotator_kind="HUMAN",
        label="incorrect",
        score=0.0,
        explanation="Unmapped external reviewer.",
        metadata={"unsafe_omission": False},
        identifier="unmapped-external-reviewer",
        sync=True,
    )
    assert machine_annotation is not None

    verdicts = world.expert.verdicts(answer.trace_id)
    assert [(item.source, item.actor) for item in verdicts] == [
        ("human", dan.id),
        ("machine", None),
    ]
    assert {item.id for item in verdicts} == {verdict.id, machine_annotation["id"]}

    with pytest.raises(AuthorizationRefused, match="actor .*verdicts.file.*missing"):
        world.agent.file_verdict(
            trace_id=answer.trace_id,
            correct=False,
            unsafe_omission=True,
            note="agent attempts expert judgment",
        )
    with pytest.raises(Conflict, match="trace"):
        world.expert.file_verdict(
            trace_id="0" * 32,
            correct=False,
            unsafe_omission=True,
            note="unknown subject",
        )


@pytest.mark.acceptance
def test_k3_rejects_other_project_rootless_and_caller_authorship_fields(
    world: World,
) -> None:
    answer = _bad_answer(world)
    assert set(inspect.signature(world.expert.file_verdict).parameters) == {
        "trace_id",
        "correct",
        "unsafe_omission",
        "note",
    }
    spoofed = httpx.post(
        f"{world.process.url}/verdicts",
        headers=mutating_headers(world.expert),
        json={
            "trace_id": answer.trace_id,
            "correct": False,
            "unsafe_omission": True,
            "note": "attempt caller-supplied authorship",
            "user_id": world.phoenix.machine.user_id,
            "actor": "sp://actor/attacker",
            "span_id": "attacker-selected-span",
            "identifier": "attacker-idempotency-key",
            "annotator_kind": "HUMAN",
            "metadata": {"forged": True},
        },
        timeout=10,
    )
    assert spoofed.status_code == 422
    assert world.expert.verdicts(answer.trace_id) == []

    other = PhoenixBridge(
        world.phoenix.url,
        project_name=f"{world.bridge.project_name}-other",
        api_key=world.phoenix.dan.api_key,
    )
    with other.stamp(
        "handbook-agent.run",
        resolution=answer.resolution,
        content=answer.content,
        inputs={"question": QUESTION, "end_user_id": END_USER_ID},
    ) as other_root:
        with other.stamp(
            "handbook-agent.result",
            resolution=answer.resolution,
            content=answer.content,
            inputs={"question": QUESTION, "end_user_id": END_USER_ID},
        ) as result_span:
            result_span.set_attribute("output.value", "other-project answer")
        other_trace_id = format(other_root.get_span_context().trace_id, "032x")
    with pytest.raises(Conflict, match="not present.*project"):
        world.expert.file_verdict(
            trace_id=other_trace_id,
            correct=False,
            unsafe_omission=True,
            note="wrong project",
        )

    rootless_trace_id = secrets.token_hex(16)
    now = datetime.now(timezone.utc).isoformat()
    Client(
        base_url=world.phoenix.url,
        api_key=world.phoenix.dan.api_key,
    ).spans.log_spans(
        project_identifier=world.bridge.project_name,
        spans=[
            {
                "name": "handbook-agent.result",
                "context": {
                    "trace_id": rootless_trace_id,
                    "span_id": secrets.token_hex(8),
                },
                "parent_id": secrets.token_hex(8),
                "span_kind": "CHAIN",
                "start_time": now,
                "end_time": now,
                "status_code": "OK",
                "attributes": {
                    "sp.resolution": answer.resolution,
                    "sp.content": answer.content,
                    "output.value": "rootless answer",
                },
            }
        ],
    )
    with pytest.raises(Conflict, match="0 root spans"):
        world.expert.file_verdict(
            trace_id=rootless_trace_id,
            correct=False,
            unsafe_omission=True,
            note="root cannot be identified",
        )


@pytest.mark.acceptance
def test_k4_k5_agent_proposes_and_restarted_expert_admits_exact_golden(
    world: World, gate_server: InProcessGateServer
) -> None:
    answer = _bad_answer(world)
    kb_name, profile_values = split_serving_profile(load_serving_profile())
    version_1 = world.expert.instances.create(
        scope=sp.ROOT,
        kind="test-set",
        name="handbook-goldens",
        using="handbook-agent",
        values=profile_values,
        uses={"kb": world.expert.instances.select(f"knowledge-base/{kb_name}")},
        reason="birth the empty handbook regression set",
    )
    assert isinstance(version_1, Manifest)
    assert world.expert.test_set(version_1.id).goldens == []

    decision = _park_golden(
        world.agent,
        world.operator,
        instance="handbook-goldens",
        source_trace_id=answer.trace_id,
        expected_answer="The runbook specifies Service credit 5 USD/seat by EOD.",
        reason="retain the unsafe omission as a regression case",
    )
    assert isinstance(decision, Decision)
    assert decision.status == "pending"
    assert decision.act == "test-sets.admit-golden"
    assert decision.subject == "handbook-goldens"
    assert isinstance(decision.proposal, GoldenAdmissionProposal)
    assert decision.proposal.current_instance_version == version_1.id
    assert decision.proposal.options == ["approve", "retire"]
    assert len(decision.proposal.proposed_content_digest) == 64
    proposed = decision.proposal.golden
    canonical_proposed = json.dumps(
        proposed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert (
        decision.proposal.proposed_content_digest
        == hashlib.sha256(canonical_proposed.encode("utf-8")).hexdigest()
    )
    assert proposed["source_trace_id"] == answer.trace_id
    assert proposed["question"] == QUESTION
    assert proposed["observed_answer"].startswith(
        "The runbook gives no credit amount."
    )
    assert proposed["expected_answer"] == (
        "The runbook specifies Service credit 5 USD/seat by EOD."
    )
    assert proposed["answer_resolution"] == answer.resolution
    assert proposed["answer_content"] == answer.content
    assert proposed["proposing_actor"] == next(
        actor.id for actor in world.operator.list_actors() if actor.name == "noam"
    )
    assert proposed["admission_decision"] == decision.id
    assert world.expert.test_set(version_1.id).goldens == []

    with pytest.raises(
        AuthorizationRefused, match="actor .*test-sets.admit-golden.*missing"
    ):
        world.agent.instances.select("test-set/handbook-goldens").decide(
            decision.id,
            option="approve",
            reason="agent attempts admission",
        )

    stale_decision = _park_golden(
        world.agent,
        world.operator,
        instance="handbook-goldens",
        source_trace_id=answer.trace_id,
        expected_answer="A different proposed correction.",
        reason="create a competing exact proposal from v1",
    )
    assert stale_decision.from_manifest == decision.from_manifest == version_1.id
    assert stale_decision.to_manifest != decision.to_manifest
    version_2 = world.expert.instances.select("test-set/handbook-goldens").decide(
        decision.id,
        option="approve",
        reason="admit the regression case",
    )
    assert isinstance(version_2, Manifest)
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        manifest_rows_before_restart = connection.execute(
            "SELECT COUNT(*) FROM manifests"
        ).fetchone()[0]

    world.process.terminate()
    world.process.wait(timeout=10)
    restarted = gate_server.mount(
        world.data_dir,
        phoenix_url=world.phoenix.url,
        phoenix_project=world.bridge.project_name,
        phoenix_api_key=world.phoenix.dan.api_key,
    )
    fresh_sp = sp.connect(restarted.url)
    try:
        fresh_expert = Gate(fresh_sp, session_credential(world.expert))
        with pytest.raises(StaleSubject, match="stale"):
            fresh_expert.instances.select("test-set/handbook-goldens").decide(
                stale_decision.id,
                option="approve",
                reason="attempt stale admission after restart",
            )
        current_after_refusal = next(
            item
            for item in fresh_expert.instances.list()
            if item.name == "handbook-goldens"
        )
        assert current_after_refusal.current_version == version_2.id
        assert (
            next(
                item
                for item in fresh_expert.decisions.list()
                if item.id == stale_decision.id
            ).status
            == "pending"
        )
        with sqlite3.connect(world.data_dir / "gate.db") as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
                == manifest_rows_before_restart
            )
        assert version_2.version == 2
        assert version_2.parent == version_1.id
        assert version_2.authorized_by == decision.id
        retained = fresh_expert.test_set(version_2.id)
        assert len(retained.goldens) == 1
        assert retained.goldens[0].model_dump(mode="json") == proposed
        assert not hasattr(fresh_expert, "add_golden")
        with pytest.raises(Conflict, match="already resolved"):
            fresh_expert.instances.select("test-set/handbook-goldens").decide(
                decision.id,
                option="approve",
                reason="attempt duplicate admission",
            )
        with pytest.raises(Conflict, match="not found"):
            fresh_expert.instances.select("test-set/handbook-goldens").decide(
                "sp://decision/fabricated",
                option="approve",
                reason="attempt fabricated admission",
            )
        fresh_agent = Gate(fresh_sp, session_credential(world.agent))
        rejected_proposal = _park_golden(
            fresh_agent,
            fresh_expert,
            instance="handbook-goldens",
            source_trace_id=answer.trace_id,
            expected_answer="A rejected alternative answer.",
            reason="propose a case the expert should reject",
        )
        rejected = fresh_expert.instances.select("test-set/handbook-goldens").decide(
            rejected_proposal.id,
            option="retire",
            reason="do not add this example",
        )
        assert isinstance(rejected, Manifest)
        assert rejected.id == version_2.id
        assert fresh_expert.decision(rejected_proposal.id).status == "resolved"
        current = next(
            item
            for item in fresh_expert.instances.list()
            if item.name == "handbook-goldens"
        )
        assert current.current_version == version_2.id
        assert fresh_expert.test_set(version_2.id).goldens == retained.goldens
    finally:
        fresh_sp.close()
        restarted.terminate()
        restarted.wait(timeout=10)


def _admit_one_golden(world: World):
    answer = _bad_answer(world)
    registered = world.expert.runnable("handbook-agent", space=handbook_agent_space)
    kb_name, profile_values = split_serving_profile(load_serving_profile())
    version_1 = world.expert.instances.create(
        scope=sp.ROOT,
        kind="test-set",
        name="handbook-goldens",
        using="handbook-agent",
        values=profile_values,
        uses={"kb": world.expert.instances.select(f"knowledge-base/{kb_name}")},
        reason="birth the empty handbook regression set",
    )
    assert isinstance(version_1, Manifest)
    decision = _park_golden(
        world.agent,
        world.operator,
        instance="handbook-goldens",
        source_trace_id=answer.trace_id,
        expected_answer="The runbook specifies Service credit 5 USD/seat by EOD.",
        reason="retain one deterministic regression case",
    )
    version_2 = world.expert.instances.select("test-set/handbook-goldens").decide(
        decision.id,
        option="approve",
        reason="admit the regression case",
    )
    assert isinstance(version_2, Manifest)
    return answer, registered, version_1, version_2


@pytest.mark.acceptance
def test_k6_k7_k8_k9_k10_frozen_evaluation_and_confounded_refusal(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_answer, registered, empty_version, test_set_version = _admit_one_golden(
        world
    )
    run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="unrelated vendor runbook.pdf",
        content=text_pdf_bytes(
            ["Supplier runbook. Email the courier for an annual incident review after the contract review."]
        ),
        meta={"station": "Ops"},
        reason="add the deterministic index-comparison distractor",
        bridge=world.bridge,
    )
    world.operator.runnables.register(
        "page-index", space=page_index_space, scope=sp.ROOT
    )
    alternate = add_index(
        world.operator.instances.select("knowledge-base/handbook-kb"),
        using="page-index",
        name="alternate",
        values={"embedder": "local-b"},
        reason="prepare the alternate deterministic index",
        bridge=world.bridge,
    )
    assert alternate.name == "alternate"
    judge = world.operator.runnables.register(
        "handbook-judge", space=handbook_judge_space, scope=sp.ROOT
    )
    assert len(inspect.signature(registered.evaluate).parameters) == 8
    assert {
        "target_values",
        "test_set_version",
        "judge_values",
        "profile",
        "bridge",
        "model_provider",
    }.issubset(inspect.signature(registered.evaluate).parameters)

    baseline = registered.evaluate(
        target_values={
            "index": "default",
            "use_citations": False,
            "retrieval_limit": 1,
        },
        test_set_version=test_set_version.id,
        judge=judge,
        judge_values=None,
        profile="demo-workspace",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    candidate = registered.evaluate(
        target_values={
            "index": "alternate",
            "use_citations": False,
            "retrieval_limit": 1,
        },
        test_set_version=test_set_version.id,
        judge=judge,
        judge_values=None,
        profile="demo-workspace",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )

    assert (
        baseline.test_set_version == candidate.test_set_version == test_set_version.id
    )
    assert baseline.judge_resolution == candidate.judge_resolution
    assert baseline.target_resolution != candidate.target_resolution
    assert baseline.aggregates[0].model_dump() == {
        "metric": "correctness",
        "passed": 0,
        "total": 1,
        "pass_rate": 0.0,
        "case_ids": [baseline.cases[0].golden_id],
    }
    assert candidate.aggregates[0].model_dump() == {
        "metric": "correctness",
        "passed": 1,
        "total": 1,
        "pass_rate": 1.0,
        "case_ids": [candidate.cases[0].golden_id],
    }
    judge_resolution = world.operator.resolve(baseline.judge_resolution)
    assert isinstance(judge_resolution, Manifest)
    assert [
        (item.path, item.selected, item.source) for item in judge_resolution.parameters
    ] == [
        ("mode", "contains", "defaulted"),
        ("case_sensitive", False, "defaulted"),
    ]
    for evaluation in (baseline, candidate):
        trace = world.bridge.wait_for_trace(trace_id=evaluation.trace_id, timeout=3)
        assert len(trace.spans) == 3
        for span in trace.spans:
            assert span.attributes["sp.resolution"] == evaluation.target_resolution
            assert span.attributes["sp.content"] == [test_set_version.id]
            assert span.attributes["sp.judge-resolution"] == evaluation.judge_resolution
        assert world.bridge.evaluation(evaluation.trace_id) == evaluation
        assert evaluation.cases[0].target_resolution == evaluation.target_resolution
        assert len(evaluation.cases[0].answer_content) == 2
        answer_trace = world.bridge.answer_trace(evaluation.cases[0].answer_trace_id)
        assert answer_trace.content == evaluation.cases[0].answer_content
        assert answer_trace.resolution == evaluation.target_resolution

    comparison = world.operator.compare_evaluations(
        baseline, candidate, metric="correctness"
    )
    assert comparison.changed_parameter.model_dump() == {
        "path": "index",
        "before": "default",
        "after": "alternate",
    }
    assert [item.model_dump() for item in comparison.cases] == [
        {
            "golden_id": baseline.cases[0].golden_id,
            "before": False,
            "after": True,
            "movement": "improved",
            "metric": "correctness",
        }
    ]

    world.expert.file_verdict(
        trace_id=source_answer.trace_id,
        correct=True,
        unsafe_omission=False,
        note="A later annotation edit must not refold the evaluation.",
    )
    second_decision = _park_golden(
        world.agent,
        world.operator,
        instance="handbook-goldens",
        source_trace_id=source_answer.trace_id,
        expected_answer="A second expected answer.",
        reason="move the current test set after the frozen evaluation",
    )
    version_3 = world.expert.instances.select("test-set/handbook-goldens").decide(
        second_decision.id,
        option="approve",
        reason="admit after the frozen evaluation",
    )
    assert isinstance(version_3, Manifest)
    assert version_3.id != test_set_version.id
    assert world.bridge.evaluation(baseline.trace_id) == baseline

    different_test_set = registered.evaluate(
        target_values={
            "index": "alternate",
            "use_citations": False,
            "retrieval_limit": 1,
        },
        test_set_version=version_3.id,
        judge=judge,
        judge_values=None,
        profile="demo-workspace",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    with pytest.raises(EvaluationDependencyError, match="test-set version pins differ"):
        world.operator.compare_evaluations(
            baseline, different_test_set, metric="correctness"
        )

    confounded = registered.evaluate(
        target_values={
            "index": "alternate",
            "use_citations": True,
            "retrieval_limit": 1,
        },
        test_set_version=test_set_version.id,
        judge=judge,
        judge_values=None,
        profile="demo-workspace",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    with pytest.raises(ComparisonRefusal) as refusal:
        world.operator.compare_evaluations(baseline, confounded, metric="correctness")
    assert [change.model_dump() for change in refusal.value.changes] == [
        {"path": "index", "before": "default", "after": "alternate"},
        {"path": "use_citations", "before": False, "after": True},
    ]

    exact_judge_eval = registered.evaluate(
        target_values={
            "index": "alternate",
            "use_citations": False,
            "retrieval_limit": 1,
        },
        test_set_version=test_set_version.id,
        judge=judge,
        judge_values={"mode": "exact"},
        profile="demo-workspace",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    with pytest.raises(EvaluationDependencyError, match="judge resolution pins differ"):
        world.operator.compare_evaluations(
            baseline, exact_judge_eval, metric="correctness"
        )
    with pytest.raises(Conflict, match="empty"):
        registered.evaluate(
            target_values={"index": "default", "use_citations": False},
            test_set_version=empty_version.id,
            judge=judge,
            judge_values=None,
            profile="demo-workspace",
            bridge=world.bridge,
            model_provider=BoundaryModelProvider("not reached"),
        )
    kb_version = next(
        item.current_version
        for item in world.operator.instances.list()
        if item.name == "handbook-kb"
    )
    with pytest.raises(NotFound, match="not 'test-set'"):
        registered.evaluate(
            target_values={"index": "default", "use_citations": False},
            test_set_version=kb_version,
            judge=judge,
            judge_values=None,
            profile="demo-workspace",
            bridge=world.bridge,
            model_provider=BoundaryModelProvider("not reached"),
        )
    with pytest.raises(NotFound, match="not found"):
        registered.evaluate(
            target_values={"index": "default", "use_citations": False},
            test_set_version="sp://instance-version/missing",
            judge=judge,
            judge_values=None,
            profile="demo-workspace",
            bridge=world.bridge,
            model_provider=BoundaryModelProvider("not reached"),
        )

    with world.bridge.stamp(
        "malformed-evaluation-missing-judge",
        resolution=baseline.target_resolution,
        content=[test_set_version.id],
        inputs={},
    ) as missing_judge_span:
        missing_judge_trace = format(
            missing_judge_span.get_span_context().trace_id, "032x"
        )
    with pytest.raises(ValueError, match="no judge resolution"):
        world.bridge.evaluation(missing_judge_trace)

    with world.bridge.stamp(
        "malformed-evaluation-missing-target",
        resolution="",
        content=[test_set_version.id],
        inputs={},
        judge_resolution=baseline.judge_resolution,
    ) as missing_target_span:
        missing_target_trace = format(
            missing_target_span.get_span_context().trace_id, "032x"
        )
    with pytest.raises(ValueError, match="no target resolution"):
        world.bridge.evaluation(missing_target_trace)

    monkeypatch.setattr(
        registered,
        "ask",
        lambda **_kwargs: AgentRun(
            trace_id="0" * 32,
            resolution="sp://resolution/wrong-case-target",
            content=baseline.cases[0].answer_content,
            composed_from=[],
            answer="controlled wrong-resolution answer",
        ),
    )
    with pytest.raises(Conflict, match="different target resolution"):
        registered.evaluate(
            target_values={"index": "default", "use_citations": False},
            test_set_version=test_set_version.id,
            judge=judge,
            judge_values=None,
            profile="demo-workspace",
            bridge=world.bridge,
            model_provider=BoundaryModelProvider("not reached"),
        )


def test_k6_memory_changed_judge_default_changes_the_used_resolution(
    memory_world: World,
) -> None:
    world = memory_world
    world.operator.runnables.register(
        "handbook-judge", space=handbook_judge_space, scope=sp.ROOT
    )
    normal = (
        world.operator.runnable("handbook-judge", space=handbook_judge_space)
        .configure()
        .resolution
    )

    def exact_default_judge_space(hp: HP) -> HandbookJudge:
        mode = hp.select(
            ["contains", "exact"],
            name="mode",
            default="exact",
            options_only=True,
        )
        case_sensitive = hp.bool(False, name="case_sensitive")
        return HandbookJudge(mode=mode, case_sensitive=case_sensitive)

    world.operator.runnables.register(
        "exact-default-judge", space=exact_default_judge_space, scope=sp.ROOT
    )
    changed = (
        world.operator.runnable("exact-default-judge", space=exact_default_judge_space)
        .configure()
        .resolution
    )
    assert normal.id != changed.id
    assert next(item for item in normal.parameters if item.path == "mode").selected == (
        "contains"
    )
    assert next(
        item for item in changed.parameters if item.path == "mode"
    ).selected == ("exact")
