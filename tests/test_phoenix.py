from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from inspect import signature
from pathlib import Path

import httpx
import pytest
from hypergraph import Graph, SyncRunner, node
from hypster import HP

from projects.handbook_demo import demo_qa_space
import sp
from sp import PhoenixBridge, Trace, init_gate
from sp.local import (
    InProcessGate,
    InProcessGateServer,
    session_credential,
    worker_identity,
)


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _start_phoenix(working_dir: Path, port: int) -> subprocess.Popen[str]:
    working_dir.mkdir(parents=True)
    environment = os.environ.copy()
    environment.update(
        {
            "PHOENIX_HOST": "127.0.0.1",
            "PHOENIX_PORT": str(port),
            "PHOENIX_GRPC_PORT": str(_free_port()),
            "PHOENIX_WORKING_DIR": str(working_dir),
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
    _wait_for_http(
        process,
        f"http://127.0.0.1:{port}/readyz",
        timeout=60,
        log_path=log_path,
    )
    return process


def _wait_for_http(
    process: subprocess.Popen[str],
    url: str,
    *,
    timeout: float = 20,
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


def _wait_for_traces(
    bridge: PhoenixBridge, resolution: str, *, span_count: int
) -> list[Trace]:
    return [
        bridge.wait_for_trace(
            resolution=resolution, span_count=span_count, timeout=10
        )
    ]


@dataclass(frozen=True)
class PhoenixWorld:
    operator: sp.Session
    expert: sp.Session
    phoenix_url: str
    phoenix_working_dir: Path
    gate_process: InProcessGate
    phoenix_process: subprocess.Popen[str]


@pytest.fixture(scope="module")
def phoenix_world(
    tmp_path_factory: pytest.TempPathFactory,
    gate_server: InProcessGateServer,
) -> PhoenixWorld:
    tmp_path = tmp_path_factory.mktemp("phoenix-contract")
    gate_dir = tmp_path / "gate"
    bootstrap = init_gate(gate_dir, operator="maya")
    gate_process = gate_server.mount(gate_dir)
    sp_world = sp.connect(gate_process.url)
    operator = sp_world.login(bootstrap.credential)
    dan = operator.actors.add(
        name="dan", kind="human", role="expert", reason="phoenix contract expert"
    )

    phoenix_dir = tmp_path / "phoenix"
    phoenix_port = _free_port()
    try:
        phoenix_process = _start_phoenix(phoenix_dir, phoenix_port)
    except BaseException:
        gate_process.terminate()
        gate_process.wait(timeout=10)
        raise
    current = PhoenixWorld(
        operator=operator,
        expert=sp_world.login(dan.credential),
        phoenix_url=f"http://127.0.0.1:{phoenix_port}",
        phoenix_working_dir=phoenix_dir,
        gate_process=gate_process,
        phoenix_process=phoenix_process,
    )
    try:
        yield current
    finally:
        sp_world.close()
        phoenix_process.terminate()
        phoenix_process.wait(timeout=15)
        gate_process.terminate()
        gate_process.wait(timeout=10)


def _bridge_world(
    phoenix_world: PhoenixWorld, request: pytest.FixtureRequest
) -> tuple[sp.World, sp.Session, PhoenixBridge]:
    """One World with the bridge bound at connect — the P3 shape."""
    bridge = PhoenixBridge(
        phoenix_world.phoenix_url,
        project_name=worker_identity(
            worker=os.environ.get("PYTEST_XDIST_WORKER", "master"),
            test=request.node.nodeid,
        ).phoenix_project,
    )
    world = sp.connect(
        phoenix_world.gate_process.url,
        bridge=bridge,
    )
    return world, world.login(session_credential(phoenix_world.operator)), bridge


@pytest.mark.acceptance
def test_c6_two_configurations_round_trip_only_their_own_phoenix_trace(
    phoenix_world: PhoenixWorld,
    request: pytest.FixtureRequest,
) -> None:
    world, gate, bridge = _bridge_world(phoenix_world, request)
    try:
        registered = gate.runnables.register(
            "demo-qa", space=demo_qa_space, scope=sp.ROOT
        )

        # Bracketless: the runtime comes back instrumented; ANY runner runs
        # it; the engine's own telemetry lands tagged in the platform.
        first = registered.configure(values={"top_k": 2})
        second = registered.configure(values={"top_k": 1})
        assert "content" not in signature(first.capture).parameters
        first_result = SyncRunner().run(
            first.runtime, {"query": "refund amount"}
        ).values
        second_result = SyncRunner().run(second.runtime, {"query": "ticket status"}).values

        assert first.resolution.id != second.resolution.id
        assert first_result["ranked_snippets"] == [
            "Check the refund amount before approval.",
        ]
        assert second_result["ranked_snippets"] == [
            "Record ticket status after resolution.",
        ]

        # demo_qa exports the graph root plus its two node spans.
        first_traces = _wait_for_traces(bridge, first.resolution.id, span_count=3)
        second_traces = _wait_for_traces(bridge, second.resolution.id, span_count=3)
        assert first_traces[0].trace_id != second_traces[0].trace_id
        assert {span.name for span in first_traces[0].spans} == {
            "demo_qa",
            "split_query",
            "rank_snippets",
        }
        assert all(
            span.attributes["sp.resolution"] == first.resolution.id
            for span in first_traces[0].spans
        )
        assert all(
            span.attributes["sp.resolution"] == second.resolution.id
            for span in second_traces[0].spans
        )
        assert all(
            "sp.content" not in span.attributes for span in first_traces[0].spans
        )
    finally:
        world.close()


@pytest.mark.acceptance
def test_bracketless_node_crash_exports_an_error_status_tagged_trace(
    phoenix_world: PhoenixWorld,
    request: pytest.FixtureRequest,
) -> None:
    world, gate, bridge = _bridge_world(phoenix_world, request)
    try:

        @node(output_name="answer")
        def explode(query: str) -> str:
            raise RuntimeError("kaboom")

        def failing_space(hp: HP) -> Graph:
            del hp
            return Graph([explode], name="failing")

        registered = gate.runnables.register(
            "failing", space=failing_space, scope=sp.ROOT
        )
        configured = registered.configure()
        with pytest.raises(Exception, match="kaboom"):
            SyncRunner().run(configured.runtime, {"query": "x"})

        # Failure is the trace's error status — read the raw Phoenix rows
        # (the assembled Trace model deliberately keeps only attributes).
        [trace] = _wait_for_traces(bridge, configured.resolution.id, span_count=2)
        raw = bridge._client.spans.get_spans(
            project_identifier=bridge.project_name,
            trace_ids=[trace.trace_id],
            limit=10,
        )
        assert {span["name"] for span in raw} == {"failing", "explode"}
        assert all(span["status_code"] == "ERROR" for span in raw)
        assert all(
            span["attributes"]["sp.resolution"] == configured.resolution.id
            for span in raw
        )
    finally:
        world.close()


@pytest.mark.acceptance
def test_capture_bracket_exports_run_and_result_to_real_phoenix(
    phoenix_world: PhoenixWorld,
    request: pytest.FixtureRequest,
) -> None:
    world, gate, bridge = _bridge_world(phoenix_world, request)
    try:
        registered = gate.runnables.register(
            "demo-qa-capture", space=demo_qa_space, scope=sp.ROOT
        )
        configured = registered.configure(values={"top_k": 1})
        with configured.capture(
            inputs={"query": "ticket status"}, reason="c6 power tool"
        ) as run:
            # A silent engine: the host computes, sp only brackets.
            run.complete({"answer": "Record ticket status after resolution."})

        [trace] = _wait_for_traces(bridge, run.resolution, span_count=2)
        assert trace.trace_id == run.trace_id
        assert {span.name for span in trace.spans} == {
            "demo-qa-capture.run",
            "demo-qa-capture.result",
        }
        root = next(span for span in trace.spans if span.parent_id is None)
        assert root.attributes["sp.reason"] == "c6 power tool"
        final = next(
            span for span in trace.spans if span.name == "demo-qa-capture.result"
        )
        assert json.loads(final.attributes["output.value"]) == run.result
    finally:
        world.close()


@pytest.mark.acceptance
def test_c10_phoenix_uses_local_sqlite_without_a_container(
    phoenix_world: PhoenixWorld,
) -> None:
    assert phoenix_world.phoenix_process.args == [
        str(Path(sys.executable).with_name("phoenix")),
        "serve",
    ]
    assert (phoenix_world.phoenix_working_dir / "phoenix.db").is_file()
