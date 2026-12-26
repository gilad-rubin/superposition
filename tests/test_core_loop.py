"""T04 witnesses — the bracketless core loop (PRD 0018 §core loop, P3 amended).

configure() folds the cascade and records the configuration — ONE Resolution
with the full Manifest attached — and hands back the engine's OWN graph
carrying a tagged OTel reporter. Any runner runs it; telemetry lands as one
nested tagged trace; failure is the trace's error status; sp keeps no run
row. capture() survives only as the explicit bracket for silent engines.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from inspect import signature
from pathlib import Path
from typing import Any

import pytest
from hypergraph import Graph, SyncRunner, node
from hypergraph.events.processor import TypedEventProcessor
from hypster import HP
from opentelemetry import trace as otel_trace

import sp
from sp import PhoenixBridge, RecordFilter, SpError, init_gate
from sp.api import Configured, RegisteredRunnable
from sp.bridge import PinStampingSpanProcessor
from sp.engine import PinBaggageProcessor, RunPinOpenTelemetryProcessor
from sp.local import InMemoryBridge, InProcessGate, InProcessGateServer


# --- the space under test: a small routing graph ----------------------------

_THIRD_PARTY_TRACER: Any = None


@node(output_name="hits")
def retrieve(question: str, top_k: int) -> list[str]:
    return [f"hit-{index}: {question}" for index in range(top_k)]


@node(output_name="answer")
def respond(hits: list[str]) -> str:
    answer = " | ".join(hits)
    if _THIRD_PARTY_TRACER is not None:
        # Stands in for openinference/agent-SDK instrumentation running
        # INSIDE a node body: an ambient-context OTel span sp never sees.
        with _THIRD_PARTY_TRACER.start_as_current_span("llm ChatCompletion"):
            return answer
    return answer


def routing_space(hp: HP) -> Graph:
    top_k = hp.int(3, name="top_k", min=1, max=5)
    return Graph([retrieve, respond], name="routing").bind(top_k=top_k)


@node(output_name="boom")
def explode(question: str) -> str:
    raise RuntimeError("kaboom")


def failing_space(hp: HP) -> Graph:
    del hp
    return Graph([explode], name="failing")


# --- one world, bridge bound once at connect --------------------------------


@dataclass
class CoreLoopWorld:
    data_dir: Path
    world: sp.World
    gate: sp.Session
    bridge: InMemoryBridge
    process: InProcessGate
    requests: list[tuple[str, str]]


@pytest.fixture
def loop_world(
    tmp_path: Path, gate_server: InProcessGateServer
) -> CoreLoopWorld:
    data_dir = tmp_path / "core-loop"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    bridge = InMemoryBridge(project_name="core-loop")
    world = sp.connect(process.url, bridge=bridge)
    gate = world.login(bootstrap.credential)
    requests: list[tuple[str, str]] = []

    def record_request(request: Any) -> None:
        path = request.url.path
        _, _, suffix = path.partition(process.url.rsplit("/", 1)[-1])
        requests.append((request.method, suffix or path))

    world._client.event_hooks["request"].append(record_request)
    current = CoreLoopWorld(
        data_dir=data_dir,
        world=world,
        gate=gate,
        bridge=bridge,
        process=process,
        requests=requests,
    )
    try:
        yield current
    finally:
        world.close()
        process.terminate()
        process.wait(timeout=10)


def _gate_tables(data_dir: Path) -> set[str]:
    with sqlite3.connect(data_dir / "gate.db") as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }


# --- item 1: the one-cell core, verbatim ------------------------------------


def test_the_one_cell_core_runs_verbatim(loop_world: CoreLoopWorld) -> None:
    gate = loop_world.gate
    ops = gate.scopes.create(parent=sp.ROOT, path="ops", reason="the Ops station")
    q = "outage reports routing"

    loop_world.requests.clear()
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(scope=ops, values={"top_k": 2})
    result = SyncRunner().run(configured.runtime, {"question": q}).values

    assert result["answer"] == f"hit-0: {q} | hit-1: {q}"
    # The Resolution comes back WITH the full Manifest attached — the wire
    # log ends at the configure POST: zero extra GET after it (falsifier).
    assert loop_world.requests == [
        ("POST", "/runnables"),
        ("GET", "/scopes/fold"),
        ("POST", "/manifests/resolutions"),
    ]
    resolution = configured.resolution
    assert resolution.role == "resolution"
    assert resolution.id.startswith("sp://manifest/")
    assert resolution.chosen == {"top_k": 2}
    assert resolution.defaulted == {}
    assert resolution.scope_id == ops.id


# --- item 2: one nested tagged trace, every span carries the pin ------------


def test_any_runner_exports_one_nested_trace_tagged_on_every_span(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 1})
    SyncRunner().run(configured.runtime, {"question": "q1"})

    [trace] = loop_world.bridge.traces(configured.resolution.id)
    assert {span.name for span in trace.spans} == {
        "routing",
        "retrieve",
        "respond",
    }
    assert all("openinference.span.kind" not in span.attributes for span in trace.spans)
    root = next(span for span in trace.spans if span.parent_id is None)
    assert all(
        span.parent_id == root.id
        for span in trace.spans
        if span is not root
    )
    assert all(
        span.attributes["sp.resolution"] == configured.resolution.id
        for span in trace.spans
    )

    # Falsifier: flip the resolution — the exported tag value follows.
    reconfigured = routing.configure(values={"top_k": 4})
    assert reconfigured.resolution.id != configured.resolution.id
    SyncRunner().run(reconfigured.runtime, {"question": "q2"})
    [second] = loop_world.bridge.traces(reconfigured.resolution.id)
    assert second.trace_id != trace.trace_id
    assert all(
        span.attributes["sp.resolution"] == reconfigured.resolution.id
        for span in second.spans
    )
    # And the first tag still returns exactly the first trace.
    assert [item.trace_id for item in loop_world.bridge.traces(configured.resolution.id)] == [trace.trace_id]


def test_node_body_third_party_span_nests_under_its_node_and_carries_the_pin(
    loop_world: CoreLoopWorld,
) -> None:
    # T21 integration witness: telemetry opened INSIDE a node body (agent
    # SDKs, openinference) lands in the SAME trace, under its node span, and
    # carries the pin via baggage — it is not a span sp created.
    global _THIRD_PARTY_TRACER
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 1})
    _THIRD_PARTY_TRACER = loop_world.bridge.tracer_provider.get_tracer(
        "third-party-instrumentation"
    )
    try:
        SyncRunner().run(configured.runtime, {"question": "q"})
    finally:
        _THIRD_PARTY_TRACER = None

    [trace] = loop_world.bridge.traces(configured.resolution.id)
    assert {span.name for span in trace.spans} == {
        "routing",
        "retrieve",
        "respond",
        "llm ChatCompletion",
    }
    by_name = {span.name: span for span in trace.spans}
    assert (
        by_name["llm ChatCompletion"].parent_id == by_name["respond"].id
    )
    assert (
        by_name["llm ChatCompletion"].attributes["sp.resolution"]
        == configured.resolution.id
    )


# --- items 3 + 5: sp keeps NO run row; failure is the trace's status --------


def test_sp_keeps_no_run_row_across_n_runs(loop_world: CoreLoopWorld) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 2})

    tables = _gate_tables(loop_world.data_dir)
    assert "runs" not in tables
    assert not {name for name in tables if name.startswith("run_")}

    records_before = gate.query(RecordFilter()).count
    resolutions_before = len(gate.list_resolutions())
    for index in range(3):
        SyncRunner().run(configured.runtime, {"question": f"q{index}"})

    # N runs → N tagged traces in the platform; ZERO new rows in the gate.
    assert len(loop_world.bridge.traces(configured.resolution.id)) == 3
    assert gate.query(RecordFilter()).count == records_before
    assert len(gate.list_resolutions()) == resolutions_before
    assert _gate_tables(loop_world.data_dir) == tables


def test_node_crash_is_an_error_status_tagged_trace_and_sp_writes_nothing(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    failing = gate.runnables.register("failing", space=failing_space)
    configured = failing.configure()
    records_before = gate.query(RecordFilter()).count

    with pytest.raises(Exception, match="kaboom"):
        SyncRunner().run(configured.runtime, {"question": "x"})

    finished = loop_world.bridge._memory_exporter.get_finished_spans()
    assert {span.name for span in finished} == {"failing", "explode"}
    assert all(
        span.status.status_code is otel_trace.StatusCode.ERROR
        for span in finished
    )
    assert all(
        span.attributes["sp.resolution"] == configured.resolution.id
        for span in finished
    )
    assert gate.query(RecordFilter()).count == records_before


def test_openinference_enrichment_is_explicit_and_survives_replay(
    tmp_path: Path,
    gate_server: InProcessGateServer,
) -> None:
    data_dir = tmp_path / "openinference"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    bridge = InMemoryBridge(
        project_name="openinference",
        enrich_openinference=True,
    )
    world = sp.connect(process.url, bridge=bridge)
    try:
        gate = world.login(bootstrap.credential)
        routing = gate.runnables.register("routing", space=routing_space)
        configured = routing.configure(values={"top_k": 1})
        replayed = routing.replay(configured.resolution)

        SyncRunner().run(configured.runtime, {"question": "configured"})
        SyncRunner().run(replayed.runtime, {"question": "replayed"})

        traces = bridge.traces(configured.resolution.id)
        assert len(traces) == 2
        for trace in traces:
            by_name = {span.name: span for span in trace.spans}
            assert set(by_name) == {
                "routing",
                "retrieve",
                "respond",
            }
            assert all(
                span.attributes["openinference.span.kind"] == "CHAIN"
                for span in trace.spans
            )
            assert by_name["routing"].attributes["graph.node.id"] == "routing"
            for name in ("retrieve", "respond"):
                assert by_name[name].attributes["graph.node.parent_id"] == "routing"
    finally:
        world.close()
        process.terminate()
        process.wait(timeout=10)


# --- item 4: configure-once/run-many; identical inputs dedupe ---------------


def test_identical_reconfigure_returns_the_same_resolution_record(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    first = routing.configure(values={"top_k": 2})
    count_after_first = len(gate.list_resolutions())
    second = routing.configure(values={"top_k": 2})

    # Manifests are content-addressed: an identical draft maps to the same
    # id and the store returns the existing row instead of a new one.
    assert second.resolution.id == first.resolution.id
    assert len(gate.list_resolutions()) == count_after_first


# --- item 6 + 7: the bridge halves; provider private; the phoenix trap ------


def test_bridge_provider_stays_private_and_survives_the_phoenix_trap(
    tmp_path: Path,
) -> None:
    # Construction needs no live Phoenix: register() only wires an exporter.
    bridge = PhoenixBridge("http://127.0.0.1:9", project_name="trap-witness")
    processors = bridge.tracer_provider._active_span_processor._span_processors
    # replace_default_processor=False kept Phoenix's own exporting processor
    # ALIVE next to the pin stamper. With phoenix.otel's default (True), the
    # first add_span_processor silently tears export down to just ours.
    assert any(
        isinstance(processor, PinStampingSpanProcessor)
        for processor in processors
    )
    assert any(
        not isinstance(processor, PinStampingSpanProcessor)
        for processor in processors
    )
    # The provider is PRIVATE: the global OTel provider is untouched.
    assert otel_trace.get_tracer_provider() is not bridge.tracer_provider


def test_configure_carries_the_reporter_on_the_engines_own_graph(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 2})

    # The runtime IS the engine's own graph object — no wrapper, no subclass.
    assert type(configured.runtime) is Graph
    carried = configured.runtime.default_event_processors
    assert [type(processor) for processor in carried] == [
        PinBaggageProcessor,
        RunPinOpenTelemetryProcessor,
    ]


def test_call_site_event_processors_merge_alongside_the_carried_reporter(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 1})

    class Probe(TypedEventProcessor):
        def __init__(self) -> None:
            self.events: list[str] = []

        def on_run_start(self, event: Any) -> None:
            self.events.append("run_start")

        def on_node_start(self, event: Any) -> None:
            self.events.append(f"node:{event.node_name}")

    probe = Probe()
    SyncRunner().run(
        configured.runtime, {"question": "q"}, event_processors=[probe]
    )
    # Both observe: the call-site probe saw the run AND the carried reporter
    # exported the tagged trace (merge, never replace).
    assert "run_start" in probe.events
    assert {"node:retrieve", "node:respond"} <= set(probe.events)
    [trace] = loop_world.bridge.traces(configured.resolution.id)
    assert len(trace.spans) == 3


def test_a_world_without_a_bridge_still_configures_but_carries_nothing(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "bridgeless"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    world = sp.connect(process.url)
    try:
        gate = world.login(bootstrap.credential)
        routing = gate.runnables.register("routing", space=routing_space)
        configured = routing.configure(values={"top_k": 1})
        # No platform is connected: the runtime is the engine's own graph,
        # carrying nothing — and capture refuses loudly.
        assert type(configured.runtime) is Graph
        assert configured.runtime.default_event_processors == ()
        with pytest.raises(SpError, match="bridge"):
            with configured.capture(inputs={}, reason="nowhere to land"):
                pass
    finally:
        world.close()
        process.terminate()
        process.wait(timeout=10)


# --- item 9: capture, the power tool ----------------------------------------


def test_capture_exception_is_a_failed_run_with_one_terminal_transition(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 1})
    records_before = gate.query(RecordFilter()).count

    with pytest.raises(ValueError, match="silent engine failed"):
        with configured.capture(
            inputs={"question": "q"}, reason="failure witness"
        ) as run:
            raise ValueError("silent engine failed")

    finished = loop_world.bridge._memory_exporter.get_finished_spans()
    [root] = [span for span in finished if span.name == "routing.run"]
    assert root.status.status_code is otel_trace.StatusCode.ERROR
    assert [event.name for event in root.events] == ["exception"]
    assert root.attributes["sp.resolution"] == configured.resolution.id
    assert root.attributes["sp.reason"] == "failure witness"
    assert run.result is None
    # A failed run is a trace, not a row: the gate gained nothing.
    assert gate.query(RecordFilter()).count == records_before


def test_capture_refuses_a_second_terminal_transition(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 1})
    with configured.capture(inputs={}, reason="one transition") as run:
        run.complete({"answer": "a"})
        with pytest.raises(RuntimeError, match="one terminal transition"):
            run.complete({"answer": "b"})
    assert run.result == {"answer": "a"}


def test_capture_without_a_terminal_transition_refuses_loudly(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 1})
    with pytest.raises(RuntimeError, match="terminal transition"):
        with configured.capture(inputs={}, reason="forgot to complete"):
            pass
    finished = loop_world.bridge._memory_exporter.get_finished_spans()
    [root] = [span for span in finished if span.name == "routing.run"]
    assert root.status.status_code is otel_trace.StatusCode.ERROR


def test_capture_retry_is_its_own_trace_linked_to_the_failed_run(
    loop_world: CoreLoopWorld,
) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 1})

    with pytest.raises(ValueError):
        with configured.capture(
            inputs={"question": "q"}, reason="first attempt"
        ) as failed:
            raise ValueError("flaky engine")

    with configured.capture(
        inputs={"question": "q"}, reason="retry", retry_of=failed
    ) as retry:
        retry.complete({"answer": "recovered"})

    assert retry.trace_id != failed.trace_id
    finished = loop_world.bridge._memory_exporter.get_finished_spans()
    retry_root = next(
        span
        for span in finished
        if span.name == "routing.run"
        and format(span.context.trace_id, "032x") == retry.trace_id
    )
    [link] = retry_root.links
    assert format(link.context.trace_id, "032x") == failed.trace_id
    assert link.attributes["sp.lineage.relationship"] == "retry"


def test_capture_reason_is_mandatory(loop_world: CoreLoopWorld) -> None:
    gate = loop_world.gate
    routing = gate.runnables.register("routing", space=routing_space)
    configured = routing.configure(values={"top_k": 1})
    with pytest.raises(TypeError, match="reason"):
        with configured.capture(inputs={}):  # type: ignore[call-arg]
            pass


# --- greenfield: the old half-verbs are gone; two registers hold ------------


def test_the_old_half_verbs_are_deleted_greenfield() -> None:
    assert not hasattr(RegisteredRunnable, "record")
    assert not hasattr(RegisteredRunnable, "capture")
    capture_params = signature(Configured.capture).parameters
    assert "execute" not in capture_params
    assert "bridge" not in capture_params
    assert not hasattr(sp, "TracedRun")


def test_two_registers_rule_holds_on_the_public_surface() -> None:
    public = [name for name in dir(sp.Session) if not name.startswith("_")]
    assert not [name for name in public if "fold" in name or "mint" in name]
    assert "configure" in dir(RegisteredRunnable)
