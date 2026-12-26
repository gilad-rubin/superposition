"""Regenerate handbook-traces.json through the real public handbook journey."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

import httpx

from projects.handbook_demo import (
    HandbookSession,
    handbook_agent_space,
    handbook_judge_space,
    load_serving_profile,
    split_serving_profile,
    runbook_ingest_space,
    text_pdf_bytes,
)
import sp
from scripts.handbook_demo_loop import upload as run_upload
from sp import ApprovalRequired, Manifest, PhoenixBridge, init_gate
from tests.test_slice4 import BoundaryModelProvider


PROJECT = "superposition-recording-capture"
QUESTION = "What service credit amount is specified?"
EXPECTED_ANSWER = "Service credit 5 USD/seat by EOD."


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_http(
    process: subprocess.Popen[bytes], url: str, *, timeout: float = 60
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"local service exited during startup: {url}")
        try:
            if httpx.get(url, timeout=0.2).is_success:
                return
        except httpx.HTTPError:
            time.sleep(0.05)
    process.terminate()
    raise RuntimeError(f"local service did not start: {url}")


def _keyless_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("OPENAI_API_KEY", None)
    return environment


def _start_phoenix(working_dir: Path) -> tuple[str, subprocess.Popen[bytes]]:
    port = _free_port()
    environment = _keyless_environment()
    environment.update(
        {
            "PHOENIX_HOST": "127.0.0.1",
            "PHOENIX_PORT": str(port),
            "PHOENIX_GRPC_PORT": str(_free_port()),
            "PHOENIX_WORKING_DIR": str(working_dir),
        }
    )
    process = subprocess.Popen(
        [str(Path(sys.executable).with_name("phoenix")), "serve"],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    _wait_for_http(process, f"{url}/readyz")
    return url, process


def _start_gate(
    data_dir: Path, *, phoenix_url: str
) -> tuple[str, subprocess.Popen[bytes]]:
    port = _free_port()
    environment = _keyless_environment()
    environment.update(
        {
            "SP_PHOENIX_URL": phoenix_url,
            "SP_PHOENIX_PROJECT": PROJECT,
        }
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "projects.handbook_demo.gate",
            "--data-dir",
            str(data_dir),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    _wait_for_http(process, f"{url}/health")
    return url, process


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    process.wait(timeout=15)


def _capture(
    *, bridge: PhoenixBridge, gate_url: str, operator_credential: sp.Credential
) -> dict[str, object]:
    world = sp.connect(gate_url)
    operator = HandbookSession(world, operator_credential)
    expert_registration = operator.actors.add(
        name="recording-expert", kind="human", role="expert", reason="recording cast"
    )
    agent_registration = operator.actors.add(
        name="recording-agent", kind="agent", role="agent", reason="recording cast"
    )
    expert = HandbookSession(world, expert_registration.credential)
    agent = HandbookSession(world, agent_registration.credential)

    operator.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    operator.runnables.register(
        "handbook-agent", space=handbook_agent_space, scope=sp.ROOT
    )
    knowledge_base = expert.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="handbook-kb",
        using="runbook-ingest",
        reason="create the recording knowledge base",
    )
    if not isinstance(knowledge_base, Manifest):
        raise RuntimeError("human recording setup did not create the knowledge base")
    run_upload(
        expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="Support Ops - SLA credits and escalation.pdf",
        content=text_pdf_bytes(
            ["The runbook specifies Service credit 5 USD/seat by EOD for a missed target."]
        ),
        meta={"station": "Ops"},
        reason="ingest deterministic recording evidence",
        bridge=bridge,
    )

    handbook = expert.runnable("handbook-agent", space=handbook_agent_space)
    kb_name, profile_values = split_serving_profile(load_serving_profile())
    knowledge_base = expert.instances.select(f"knowledge-base/{kb_name}")
    profile = expert.instances.create(
        scope=sp.ROOT,
        kind="product-variant",
        name="demo-workspace",
        using="handbook-agent",
        values=profile_values,
        uses={"kb": knowledge_base},
        reason="create the recording serving profile",
    )
    if not isinstance(profile, Manifest):
        raise RuntimeError("human recording setup did not create the serving profile")

    provider = BoundaryModelProvider(EXPECTED_ANSWER)
    answer = handbook.ask(
        question=QUESTION,
        end_user_id="recorded-user",
        profile="demo-workspace",
        values={"use_citations": False, "retrieval_limit": 1},
        bridge=bridge,
        model_provider=provider,
    )

    empty_test_set = expert.instances.create(
        scope=sp.ROOT,
        kind="test-set",
        name="handbook-goldens",
        using="handbook-agent",
        values=profile_values,
        uses={"kb": knowledge_base},
        reason="create the recording regression set",
    )
    if not isinstance(empty_test_set, Manifest):
        raise RuntimeError("human recording setup did not create the regression set")
    try:
        agent.propose_golden(
            instance="handbook-goldens",
            source_trace_id=answer.trace_id,
            expected_answer=EXPECTED_ANSWER,
            reason="retain the deterministic recording case",
        )
    except ApprovalRequired as parked:
        proposal = operator.decision(parked.decision.id)
    else:
        raise RuntimeError("Golden proposal did not return an AARP park envelope")
    admitted = expert.instances.select("test-set/handbook-goldens").decide(
        proposal.id,
        option="approve",
        reason="admit the deterministic recording case",
    )
    if not isinstance(admitted, Manifest):
        raise RuntimeError("recording golden admission did not create a manifest")

    judge = operator.runnables.register(
        "handbook-judge", space=handbook_judge_space, scope=sp.ROOT
    )
    evaluation = handbook.evaluate(
        target_values={
            "index": "default",
            "use_citations": False,
            "retrieval_limit": 1,
        },
        test_set_version=admitted.id,
        judge=judge,
        judge_values={"mode": "exact"},
        profile="demo-workspace",
        bridge=bridge,
        model_provider=provider,
    )

    return {
        "answer": bridge.wait_for_trace(trace_id=answer.trace_id, timeout=3).model_dump(
            mode="json"
        ),
        "evaluation_answer": bridge.wait_for_trace(
            trace_id=evaluation.cases[0].answer_trace_id, timeout=3
        ).model_dump(mode="json"),
        "evaluation": bridge.wait_for_trace(
            trace_id=evaluation.trace_id, timeout=3
        ).model_dump(mode="json"),
        "provenance": {
            "captured_at": date.today().isoformat(),
            "captured_from": "real local arize-phoenix",
            "project": bridge.project_name,
            "regenerate": (
                "uv run python "
                "tests/recordings/regenerate.py"
            ),
        },
    }


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="sp-recording-") as temporary:
        root = Path(temporary)
        phoenix_url, phoenix_process = _start_phoenix(root / "phoenix")
        gate_process: subprocess.Popen[bytes] | None = None
        try:
            bootstrap = init_gate(root / "gate", operator="recording-operator")
            gate_url, gate_process = _start_gate(root / "gate", phoenix_url=phoenix_url)
            payload = _capture(
                bridge=PhoenixBridge(phoenix_url, project_name=PROJECT),
                gate_url=gate_url,
                operator_credential=bootstrap.credential,
            )
        finally:
            if gate_process is not None:
                _stop(gate_process)
            _stop(phoenix_process)
    Path(__file__).with_name("handbook-traces.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
