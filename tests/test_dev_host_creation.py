"""HTTP contract for the dev Host's checks and born-first creation stream."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
from sp.gate import login_url

DEFAULT_DATA_DIR = REPO_ROOT / ".sp/studio-dev"
SEEDED_COMPATIBLE_INDEX = "handbook-index"
SEEDED_INCOMPATIBLE_INDEX = "legacy-index"
SEEDED_MODEL = "handbook-embed-v2"


@dataclass(frozen=True)
class RunningDevHost:
    base_url: str
    data_dir: Path


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _values(
    *,
    name: str,
    index_name: str,
    bucket: str = "new-documents",
    model: str = SEEDED_MODEL,
) -> dict[str, str]:
    return {
        "name": name,
        "index_name": index_name,
        "bucket": bucket,
        "model": model,
    }


def _sse_events(response: httpx.Response) -> list[dict]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return [
        json.loads(line.removeprefix("data: "))
        for line in response.iter_lines()
        if line.startswith("data: ")
    ]


def _gate_record(host: RunningDevHost, name: str) -> dict:
    client = httpx.Client(base_url=f"{host.base_url}/gate", timeout=5)
    link = login_url(
        host.data_dir,
        actor="maya",
        base_url=f"{host.base_url}/gate",
    )
    assert client.get(link, follow_redirects=False).status_code == 303
    listed = client.post(
        "/query",
        json={
            "record": "instance",
            "kind": "knowledge-base",
            "include_records": True,
            "limit": 100,
        },
    )
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json()["records"] if item["subject"] == name)
    resolved = client.get(
        "/resolve", params={"identifier": f"knowledge-base/{name}"}
    )
    assert resolved.status_code == 200, resolved.text
    assert row["payload"]["kind"] == "knowledge-base"
    assert row["payload"]["current_manifest"] == resolved.json()["id"]
    client.close()
    return resolved.json()


@pytest.fixture(scope="module")
def dev_host() -> RunningDevHost:
    data_dir = DEFAULT_DATA_DIR / f"pytest-creation-{uuid4().hex}"
    port = _free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "studio/dev/seed.py",
            "--data-dir",
            str(data_dir),
            "--port",
            str(port),
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    host = RunningDevHost(
        base_url=f"http://127.0.0.1:{port}",
        data_dir=data_dir,
    )
    probe_values = _values(
        name="readiness-probe",
        index_name=SEEDED_COMPATIBLE_INDEX,
    )
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout is not None else ""
                raise AssertionError(f"dev Host exited during seed:\n{output}")
            try:
                response = httpx.post(
                    f"{host.base_url}/host/check/search-index",
                    json=probe_values,
                    timeout=0.5,
                )
                if response.is_success and response.json()["state"] == "ready":
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
        else:
            raise AssertionError("seeded dev Host did not become ready in 120 seconds")

        yield host
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        shutil.rmtree(data_dir, ignore_errors=True)


def test_checks_report_seeded_reality_and_intended_create_effect(
    dev_host: RunningDevHost,
) -> None:
    base = f"{dev_host.base_url}/host/check/search-index"
    ready = httpx.post(
        base,
        json=_values(name="check-ready", index_name=SEEDED_COMPATIBLE_INDEX),
        timeout=5,
    )
    planned = httpx.post(
        base,
        json=_values(name="check-planned", index_name="unknown-index"),
        timeout=5,
    )
    blocked = httpx.post(
        base,
        json=_values(name="check-blocked", index_name=SEEDED_INCOMPATIBLE_INDEX),
        timeout=5,
    )

    ready_body = ready.json()
    assert ready_body["state"] == "ready"
    assert ready_body["summary"] == (
        "Existing index found — compatibility checked on Create"
    )
    assert ready_body["details"][0] == "512 dimensions"
    assert ready_body["details"][1].endswith(" vectors")
    assert ready_body["checkedAt"].endswith("Z")
    assert planned.json()["state"] == "planned"
    assert planned.json()["summary"] == "Not found — will create"
    assert blocked.json()["state"] == "blocked"
    assert blocked.json()["summary"] == (
        "Existing index is incompatible — choose another"
    )
    assert "768 dimensions" in blocked.json()["details"]


def test_run_streams_real_steps_then_lists_the_born_knowledge_base(
    dev_host: RunningDevHost,
) -> None:
    name = "stream-created-kb"
    events = _sse_events(
        httpx.post(
            f"{dev_host.base_url}/host/run/create-knowledge-base",
            json=_values(
                name=name,
                index_name="stream-created-index",
                bucket="stream-created-bucket",
            ),
            timeout=30,
        )
    )

    lifecycle = [
        (event["t"], event.get("node"))
        for event in events
        if "t" in event
    ]
    # The two preparation nodes are ready together, so hypergraph may
    # interleave their events; the order within a node and across the
    # dependency edges is fixed.
    nodes = [
        "create_knowledge_base",
        "prepare_search_index",
        "prepare_content_bucket",
        "verify_embedding_model",
    ]
    assert sorted(lifecycle[:-1]) == sorted(
        (kind, node) for node in nodes for kind in ("node_start", "node_end")
    )
    for node in nodes:
        assert lifecycle.index(("node_start", node)) < lifecycle.index(
            ("node_end", node)
        )
    born = lifecycle.index(("node_end", "create_knowledge_base"))
    for node in nodes[1:]:
        assert born < lifecycle.index(("node_start", node))
    assert lifecycle[-1] == ("run_end", None)
    assert events[-2] == {"t": "run_end", "dropped_chunks": 0}
    assert events[-1]["kb"]["address"] == f"sp://knowledge-base/{name}"

    record = _gate_record(dev_host, name)
    assert record["id"] == events[-1]["kb"]["id"]
    assert record["role"] == "instance-version"
    assert record["state"]["kind"] == "knowledge-base"


def test_failed_preparation_keeps_the_born_knowledge_base(
    dev_host: RunningDevHost,
) -> None:
    name = "needs-attention-kb"
    events = _sse_events(
        httpx.post(
            f"{dev_host.base_url}/host/run/create-knowledge-base",
            json=_values(
                name=name,
                index_name="needs-attention-index",
                bucket="fail-me",
            ),
            timeout=30,
        )
    )

    bucket_error = next(
        event
        for event in events
        if event.get("t") == "node_error"
        and event.get("node") == "prepare_content_bucket"
    )
    # Stream events carry the privacy-safe typed projection (hypergraph
    # #315); the exact message rides the final line from RunResult.error.
    assert "prepare_content_bucket" in bucket_error["error"]
    assert events[-2]["t"] == "run_end"
    assert events[-2]["error"]
    assert events[-1]["kb"]["address"] == f"sp://knowledge-base/{name}"
    assert "forced dev fixture failure" in events[-1]["error"]

    record = _gate_record(dev_host, name)
    assert record["id"] == events[-1]["kb"]["id"]


def test_act_time_fresh_check_refuses_mutated_index(
    dev_host: RunningDevHost,
) -> None:
    values = _values(
        name="fresh-check-kb",
        index_name=SEEDED_COMPATIBLE_INDEX,
        bucket="fresh-check-bucket",
    )
    checked = httpx.post(
        f"{dev_host.base_url}/host/check/search-index",
        json=values,
        timeout=5,
    )
    assert checked.json()["state"] == "ready"

    try:
        mutated = httpx.post(
            f"{dev_host.base_url}/host/test/search-index/{SEEDED_COMPATIBLE_INDEX}",
            json={"dimensions": 768},
            timeout=5,
        )
        assert mutated.json() == {"dimensions": 768}
        events = _sse_events(
            httpx.post(
                f"{dev_host.base_url}/host/run/create-knowledge-base",
                json=values,
                timeout=30,
            )
        )
    finally:
        restored = httpx.post(
            f"{dev_host.base_url}/host/test/search-index/{SEEDED_COMPATIBLE_INDEX}",
            json={"dimensions": 512},
            timeout=5,
        )
        assert restored.json() == {"dimensions": 512}

    index_error = next(
        event
        for event in events
        if event.get("t") == "node_error"
        and event.get("node") == "prepare_search_index"
    )
    # Typed projection on the stream; the exact message on the final line.
    assert "prepare_search_index" in index_error["error"]
    assert events[-2]["t"] == "run_end"
    assert events[-2]["error"]
    assert events[-1]["kb"]["address"] == "sp://knowledge-base/fresh-check-kb"
    assert "has 768 dimensions" in events[-1]["error"]
    assert "requires 512" in events[-1]["error"]
