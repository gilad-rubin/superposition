"""Narrated, LLM-free walkthrough of gated ingest and a second named index."""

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
    page_index_space,
    runbook_ingest_space,
    synthetic_2026_pdf,
)
import sp
from scripts.handbook_demo_loop import add_index, search, upload as run_upload
from sp import (
    AuthorizationRefused,
    Manifest,
    PhoenixBridge,
    UploadReceipt,
    init_gate,
)


RUNBOOKS = (
    ("Default/11.2020 Onboarding Überblick.pdf", "Default"),
    ("Ops/Support Ops - incident response.pdf", "Ops"),
    ("Ops/Support Ops - SLA credits and escalation.pdf", "Ops"),
    ("Billing/Billing - invoices and refunds.pdf", "Billing"),
    ("Platform/Platform - API migration 2026.pdf", "Platform"),
)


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
    parser.add_argument("--data-dir", type=Path, default=Path(".sp/slice2-demo"))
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

    print("1. Bootstrap the gate and register the two preparation graphs.")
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
        dan = operator.actors.add(
            name="dan", kind="human", role="expert", reason="slice2 demo cast"
        )
        bot = operator.actors.add(
            name="ingest-bot", kind="agent", role="agent", reason="slice2 demo cast"
        )
        expert = Gate(world, dan.credential)
        agent = Gate(world, bot.credential)
        operator.runnables.register(
            "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
        )
        operator.runnables.register("page-index", space=page_index_space, scope=sp.ROOT)
        birth = expert.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="handbook-kb",
            using="runbook-ingest",
            reason="birth the runbook knowledge base",
        )
        assert isinstance(birth, Manifest)
        bridge = PhoenixBridge(
            f"http://127.0.0.1:{phoenix_port}",
            project_name="superposition-slice2-demo",
        )

        print("2. Copy five sample runbooks through the door and index each page.")
        for relative_path, station in RUNBOOKS:
            path = args.corpus_dir / relative_path
            upload = run_upload(
                expert.instances.select("knowledge-base/handbook-kb"),
                using="runbook-ingest",
                filename=path.name,
                content=path.read_bytes(),
                meta={"station": station},
                reason=f"ingest {path.name}",
                bridge=bridge,
            )
            assert upload.status == "applied"
        assert len(operator.list_documents("handbook-kb")) == len(RUNBOOKS)
        print(f"   documents: {len(RUNBOOKS)}")

        print("3. Upload the same SLA title with 2026 content; the corpus stays put.")
        sla_name = Path(RUNBOOKS[2][0]).name
        documents_before = operator.list_documents("handbook-kb")
        search_before = search(
            operator.instances.select("knowledge-base/handbook-kb"),
            query="Goodwill waiver incident review",
            index="default",
        )
        collision_handle = expert.instances.select("knowledge-base/handbook-kb")
        parked = run_upload(
            collision_handle,
            using="runbook-ingest",
            filename=sla_name,
            content=synthetic_2026_pdf(),
            meta={"station": "Ops"},
            reason="propose the 2026 SLA edition",
            bridge=bridge,
        )
        assert parked.status == "parked"
        assert operator.list_documents("handbook-kb") == documents_before
        assert (
            search(
                operator.instances.select("knowledge-base/handbook-kb"),
                query="Goodwill waiver incident review",
                index="default",
            )
            == search_before
        )
        assert [item.decision for item in expert.pending()] == [parked.decision]
        print(f"   pending decision: {parked.decision}")

        print("4. ingest-bot tries to decide; the service refuses its agent key.")
        try:
            agent.instances.select("knowledge-base/handbook-kb").decide(
                parked.decision or "",
                option="replace",
                reason="agent attempts the replacement",
            )
        except AuthorizationRefused as error:
            assert "missing perform grant" in str(error)
            print(f"   refused: {error}")
        else:
            raise AssertionError("agent key unexpectedly resolved the upload decision")

        print(
            "5. Kill the gate, restart it, and let Dan apply replace from retained facts."
        )
        previous = operator.resolve(operator.instances.list()[0].current_version)
        assert isinstance(previous, Manifest)
        gate_process.terminate()
        gate_process.wait(timeout=10)
        gate_port = _free_port()
        gate_process = _start_gate(gate_dir, gate_port, root / "gate.log")
        gate_url = f"http://127.0.0.1:{gate_port}"
        restarted_world = sp.connect(gate_url)
        operator = Gate(restarted_world, bootstrap.credential)
        expert = Gate(restarted_world, dan.credential)
        version = expert.instances.select("knowledge-base/handbook-kb").decide(
            parked.decision or "",
            option="replace",
            reason="adopt the 2026 SLA edition",
        )
        assert version.version == previous.version + 1
        decision = next(
            item for item in expert.decisions.list() if item.id == parked.decision
        )
        assert isinstance(decision.application, UploadReceipt)
        assert decision.application.to_manifest == version.id
        changed = next(
            document
            for document in operator.list_documents("handbook-kb")
            if document.title == Path(sla_name).stem
        )
        assert "Goodwill credit 75 USD/seat" in changed.pages[0].text
        print(f"   instance version: v{version.version} ({version.id})")

        print(
            "6. Prepare local-b over existing pages; no upload or default vector changes."
        )
        uploads_before = operator.list_uploads("handbook-kb")
        default_before = next(
            index
            for index in operator.list_indexes("handbook-kb")
            if index.name == "default"
        )
        default_bytes = (gate_dir / default_before.storage_ref).read_bytes()
        alternate = add_index(
            operator.instances.select("knowledge-base/handbook-kb"),
            using="page-index",
            name="alternate",
            values={"embedder": "local-b"},
            reason="compare the second deterministic embedder",
            bridge=bridge,
        )
        assert operator.list_uploads("handbook-kb") == uploads_before
        assert (gate_dir / default_before.storage_ref).read_bytes() == default_bytes
        assert alternate.prepared_id != default_before.prepared_id
        assert search(
            operator.instances.select("knowledge-base/handbook-kb"),
            query="2026 Goodwill credit 75 USD/seat",
            index="alternate",
        )
        print(f"   default:   {default_before.prepared_id}")
        print(f"   alternate: {alternate.prepared_id}")
        print("Slice 2 demo passed without an LLM call, network egress, or re-upload.")
    finally:
        if phoenix_process is not None:
            phoenix_process.terminate()
            phoenix_process.wait(timeout=15)
        if gate_process.poll() is None:
            gate_process.terminate()
            gate_process.wait(timeout=10)


if __name__ == "__main__":
    main()
