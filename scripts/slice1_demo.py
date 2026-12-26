"""Narrated, LLM-free walkthrough of the complete Slice 1 beat."""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
from hypergraph import SyncRunner

from projects.handbook_demo import demo_qa_space
import sp
from sp import (
    ApprovalRequired,
    Decision,
    Manifest,
    PhoenixBridge,
    TransitionReceipt,
    init_gate,
)


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_http(process: subprocess.Popen[str], url: str, log_path: Path) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(log_path.read_text(encoding="utf-8"))
        try:
            if httpx.get(url, timeout=0.2).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.05)
    process.terminate()
    process.wait(timeout=10)
    raise RuntimeError(f"process did not become ready: {url}")


def _start_gate(data_dir: Path, port: int, log_path: Path) -> subprocess.Popen[str]:
    with log_path.open("w", encoding="utf-8") as output:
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
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
    _wait_for_http(process, f"http://127.0.0.1:{port}/health", log_path)
    return process


def _start_phoenix(data_dir: Path, port: int, log_path: Path) -> subprocess.Popen[str]:
    environment = os.environ.copy()
    environment.update(
        {
            "PHOENIX_HOST": "127.0.0.1",
            "PHOENIX_PORT": str(port),
            "PHOENIX_GRPC_PORT": str(_free_port()),
            "PHOENIX_WORKING_DIR": str(data_dir),
        }
    )
    with log_path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [str(Path(sys.executable).with_name("phoenix")), "serve"],
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )
    _wait_for_http(process, f"http://127.0.0.1:{port}/readyz", log_path)
    return process


def _wait_for_trace(bridge: PhoenixBridge, resolution: str) -> str:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if traces := bridge.traces(resolution):
                assert len(traces) == 1
                return traces[0].trace_id
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
        time.sleep(0.05)
    raise RuntimeError(f"Phoenix did not ingest resolution {resolution}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".sp/slice1-demo"))
    args = parser.parse_args()
    root = args.data_dir.resolve()
    gate_dir = root / "gate"
    phoenix_dir = root / "phoenix"
    root.mkdir(parents=True, exist_ok=True)

    print("1. Bootstrap Maya as the first human operator.")
    bootstrap = init_gate(gate_dir, operator="maya")
    phoenix_dir.mkdir()
    gate_port = _free_port()
    phoenix_port = _free_port()
    gate_process = _start_gate(gate_dir, gate_port, root / "gate.log")
    phoenix_process: subprocess.Popen[str] | None = None
    try:
        phoenix_process = _start_phoenix(
            phoenix_dir,
            phoenix_port,
            phoenix_dir / "server.log",
        )
        gate_url = f"http://127.0.0.1:{gate_port}"
        # The bridge binds ONCE at connect (T04): its private provider rides
        # every configured runtime; nothing threads a bridge per call.
        bridge = PhoenixBridge(
            f"http://127.0.0.1:{phoenix_port}",
            project_name="superposition-slice1",
        )
        world = sp.connect(gate_url, bridge=bridge)
        operator = world.login(bootstrap.credential)

        print("2. Maya registers Dan and ingest-bot through the gate.")
        dan = operator.actors.add(
            name="dan", kind="human", role="expert", reason="slice1 demo cast"
        )
        ingest_bot = operator.actors.add(
            name="ingest-bot", kind="agent", role="agent", reason="slice1 demo cast"
        )
        expert = world.login(dan.credential)
        agent = world.login(ingest_bot.credential)
        runnable = operator.runnables.register(
            "demo-qa", space=demo_qa_space, scope=sp.ROOT
        )

        print("3. ingest-bot attempts create-KB; the gate parks one proposal only.")
        try:
            agent.instances.create(scope=sp.ROOT,
                kind="knowledge-base",
                name="handbook-kb",
                using="demo-qa",
                values={"top_k": 2},
                reason="prepare the deterministic demo corpus",
            )
        except ApprovalRequired as parked:
            proposal = operator.decision(parked.decision.id)
        else:
            raise RuntimeError(
                "propose-only create did not return an AARP park envelope"
            )
        assert isinstance(proposal, Decision)
        assert proposal.status == "pending"
        assert operator.instances.list() == []
        assert proposal.to_manifest is not None
        assert operator.resolve(proposal.to_manifest).role == "instance-version"
        print(f"   pending: {proposal.id}")

        print("4. Dan performs the human-only act; instance v1 is born.")
        version = expert.decide(
            proposal.id,
            option="create",
            reason="authorize the deterministic demo corpus",
        )
        assert isinstance(version, Manifest)
        assert version.version == 1
        applied = next(
            item for item in expert.decisions.list() if item.id == proposal.id
        )
        assert applied.status == "resolved"
        assert isinstance(applied.application, TransitionReceipt)
        assert applied.application.model_dump(mode="json") == {
            "from_manifest": None,
            "to_manifest": version.id,
            "applied_by": dan.actor.id,
        }
        print(f"   instance version: {version.id}")

        print(
            "5. Run the real graph with that content pin and read its Phoenix trace back."
        )
        configured = runnable.configure(values={"top_k": 2})
        result = SyncRunner().run(
            configured.runtime, {"query": "refund amount"}
        ).values
        trace_id = _wait_for_trace(bridge, configured.resolution.id)
        assert result["ranked_snippets"] == [
            "Check the refund amount before approval.",
        ]
        print(f"   resolution: {configured.resolution.id}")
        print(f"   trace: {trace_id}")
        print(f"   result: {result['ranked_snippets'][0]}")
        print("Slice 1 demo passed without an LLM call or container.")
    finally:
        if phoenix_process is not None:
            phoenix_process.terminate()
            phoenix_process.wait(timeout=15)
        gate_process.terminate()
        gate_process.wait(timeout=10)


if __name__ == "__main__":
    main()
