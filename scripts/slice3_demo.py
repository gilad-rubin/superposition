"""Run the keyless deterministic Slice 3 handbook-question walkthrough."""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from projects.handbook_demo import (
    HandbookSession as Gate,
    handbook_agent_space,
    load_serving_profile,
    runbook_ingest_space,
    split_serving_profile,
)
import sp
from sp import Manifest, PhoenixBridge, init_gate

from scripts.handbook_demo_model import BoundaryModelProvider
from scripts.handbook_demo_loop import upload as run_upload


QUESTION = "What service credit does the SLA runbook specify?"
SLA_RUNBOOK = Path("Ops/Support Ops - SLA credits and escalation.pdf")


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_http(
    process: subprocess.Popen[str], url: str, log_path: Path, timeout: float
) -> None:
    deadline = time.monotonic() + timeout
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
    with log_path.open("a", encoding="utf-8") as output:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "projects.handbook_demo.gate",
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
    _wait_for_http(process, f"http://127.0.0.1:{port}/health", log_path, 20)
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
    _wait_for_http(process, f"http://127.0.0.1:{port}/readyz", log_path, 90)
    return process


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".sp/slice3-demo"))
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "projects/handbook_demo/corpus",
    )
    args = parser.parse_args()
    root = args.data_dir.resolve()
    gate_dir = root / "gate"
    phoenix_dir = root / "phoenix"
    root.mkdir(parents=True, exist_ok=True)

    print("1. Bootstrap a fresh gate and one local Phoenix service.")
    bootstrap = init_gate(gate_dir, operator="maya")
    phoenix_dir.mkdir()
    gate_port = _free_port()
    phoenix_port = _free_port()
    gate_process = _start_gate(gate_dir, gate_port, root / "gate.log")
    phoenix_process: subprocess.Popen[str] | None = None
    try:
        phoenix_process = _start_phoenix(
            phoenix_dir, phoenix_port, phoenix_dir / "server.log"
        )
        gate_url = f"http://127.0.0.1:{gate_port}"
        world = sp.connect(gate_url)
        operator = Gate(world, bootstrap.credential)
        expert_actor = operator.actors.add(
            name="dan", kind="human", role="expert", reason="slice3 demo cast"
        )
        expert = Gate(world, expert_actor.credential)
        operator.runnables.register(
            "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
        )
        operator.runnables.register(
            "handbook-agent", space=handbook_agent_space, scope=sp.ROOT
        )
        bridge = PhoenixBridge(
            f"http://127.0.0.1:{phoenix_port}",
            project_name="superposition-slice3-demo",
        )

        print("2. Create handbook-kb and ingest the SLA runbook.")
        kb_birth = expert.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="handbook-kb",
            using="runbook-ingest",
            reason="birth the runbook knowledge base",
        )
        assert isinstance(kb_birth, Manifest)
        runbook_path = args.corpus_dir / SLA_RUNBOOK
        upload = run_upload(
            expert.instances.select("knowledge-base/handbook-kb"),
            using="runbook-ingest",
            filename=runbook_path.name,
            content=runbook_path.read_bytes(),
            meta={"station": "Ops"},
            reason="ingest the SLA runbook",
            bridge=bridge,
        )
        assert upload.status == "applied"

        print("3. Create demo-workspace from the committed strict profile.")
        kb_name, profile_values = split_serving_profile(load_serving_profile())
        serving = expert.runnable("handbook-agent", space=handbook_agent_space)
        profile_birth = expert.instances.create(
            scope=sp.ROOT,
            kind="product-variant",
            name="demo-workspace",
            using="handbook-agent",
            values=profile_values,
            uses={"kb": expert.instances.select(f"knowledge-base/{kb_name}")},
            reason="birth the demo serving profile",
        )
        assert isinstance(profile_birth, Manifest)

        print("4. Ask through the registered runnable and a deterministic host model.")
        result = serving.ask(
            question=QUESTION,
            end_user_id="slice3-walkthrough-user",
            profile="demo-workspace",
            bridge=bridge,
            model_provider=BoundaryModelProvider(None),
        )
        print(f"   answer: {result.answer}")
        print(f"   resolution: {result.resolution}")
        print(f"   knowledge-base pin: {result.content[0]}")
        print(f"   profile pin: {result.content[1]}")

        print("5. Resolve the effective profile and both content pins.")
        effective_profile = operator.resolve(result.resolution)
        kb_version = operator.resolve(result.content[0])
        profile_version = operator.resolve(result.content[1])
        assert isinstance(effective_profile, Manifest)
        assert isinstance(kb_version, Manifest)
        assert isinstance(profile_version, Manifest)
        profile_values = {
            parameter.path: parameter.selected
            for parameter in effective_profile.parameters
        }
        print(f"   model: {profile_values['model']}")
        print(f"   composed from: {result.composed_from}")
        print(
            f"   resolved knowledge base: {kb_version.instance} v{kb_version.version}"
        )
        print(
            "   resolved product variant: "
            f"{profile_version.instance} v{profile_version.version}"
        )
        print(f"   trace: {result.trace_id}")
    finally:
        if phoenix_process is not None:
            phoenix_process.terminate()
            phoenix_process.wait(timeout=15)
        if gate_process.poll() is None:
            gate_process.terminate()
            gate_process.wait(timeout=10)


if __name__ == "__main__":
    main()
