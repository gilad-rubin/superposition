"""sp.local — cheap in-process worlds: the sandbox, servers, and bridges.

The public home of the machinery the suite, the notebooks, and demos share
(P14): ``sandbox(operator=…)`` spins a disposable local world over the SAME
in-process gate the test suite mounts — nothing here is a second
implementation. Promoted (moved, not copied) from ``tests.tier_support``.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from agents import FunctionTool, RunContextWrapper, RunHooks
from fastapi import FastAPI
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import Link, Span, use_span

from sp.api import Credential, World, _in_process_door
from sp.bridge import PhoenixBridge, PinStampingSpanProcessor
from sp.gate import create_app as _create_core_app, init_gate
from sp.records import Trace, TraceSpan, Verdict
from sp.store import close_open_connections

# Process/thread startup ceilings must be load-tolerant, not just short and
# fixed: under a loaded machine (parallel builds, `-n4` workers), a server
# thread can take far longer than a few seconds just to get its first
# scheduling slot. This is a ceiling on total patience, not an expected
# duration -- the poll loop returns the moment the server responds.
_STARTUP_DEADLINE_SECONDS = 120.0


@dataclass(frozen=True)
class WorkerIdentity:
    data_dir_token: str
    phoenix_project: str


class InMemoryBridge:
    """Public-contract bridge backed by OTel memory instead of Phoenix HTTP."""

    def __init__(
        self,
        *,
        project_name: str,
        principal_user_id: str = "test-user",
        enrich_openinference: bool = False,
    ):
        self.url = "memory://phoenix"
        self.project_name = project_name
        self.enrich_openinference = enrich_openinference
        self._principal_user_id = principal_user_id
        self._memory_provider = TracerProvider()
        self._memory_exporter = InMemorySpanExporter()
        self._memory_provider.add_span_processor(
            SimpleSpanProcessor(self._memory_exporter)
        )
        # Same pin machinery as the real bridge (the plain SDK provider has
        # no replace_default_processor trap — that kwarg is phoenix.otel's).
        self._memory_provider.add_span_processor(PinStampingSpanProcessor())
        self._memory_tracer = self._memory_provider.get_tracer("sp")
        self._verdicts: dict[str, list[Verdict]] = {}

    @property
    def tracer_provider(self) -> TracerProvider:
        """The bridge's private provider — mirrors PhoenixBridge's surface."""
        return self._memory_provider

    def principal_user_id(self) -> str:
        return self._principal_user_id

    def flush(self) -> None:
        assert self._memory_provider.force_flush()

    def start_span(
        self,
        name: str,
        *,
        resolution: str,
        content: list[str],
        revisions: list[str] | None = None,
        inputs: dict[str, Any],
        end_user_id: str | None = None,
        composed_from: list[str] | None = None,
        model_provider: str | None = None,
        span_kind: str = "CHAIN",
        judge_resolution: str | None = None,
        live_by: str | None = None,
        reason: str | None = None,
        links: list[Link] | None = None,
    ) -> Span:
        attributes: dict[str, Any] = {
            "openinference.span.kind": span_kind,
            "input.mime_type": "application/json",
            "input.value": json.dumps(inputs, sort_keys=True),
            "sp.resolution": resolution,
        }
        if content:
            attributes["sp.content"] = content
        if revisions:
            attributes["sp.revision"] = revisions
        if end_user_id is not None:
            attributes["sp.end_user_id"] = end_user_id
        if composed_from is not None:
            attributes["sp.composed_from"] = composed_from
        if model_provider is not None:
            attributes["sp.model_provider"] = model_provider
        if judge_resolution is not None:
            attributes["sp.judge-resolution"] = judge_resolution
        if live_by is not None:
            attributes["sp.live-by"] = live_by
        if reason is not None:
            attributes["sp.reason"] = reason
        return self._memory_tracer.start_span(
            name, attributes=attributes, links=links
        )

    @contextmanager
    def stamp(
        self,
        name: str,
        *,
        resolution: str,
        content: list[str],
        revisions: list[str] | None = None,
        inputs: dict[str, Any],
        end_user_id: str | None = None,
        composed_from: list[str] | None = None,
        model_provider: str | None = None,
        span_kind: str = "CHAIN",
        judge_resolution: str | None = None,
        live_by: str | None = None,
    ) -> Iterator[Span]:
        span = self.start_span(
            name,
            resolution=resolution,
            content=content,
            revisions=revisions,
            inputs=inputs,
            end_user_id=end_user_id,
            composed_from=composed_from,
            model_provider=model_provider,
            span_kind=span_kind,
            judge_resolution=judge_resolution,
            live_by=live_by,
        )
        with use_span(span, end_on_exit=True):
            yield span
        self.flush()

    def run_hooks(
        self,
        *,
        resolution: str,
        content: list[str],
        end_user_id: str,
        composed_from: list[str],
        model_provider: str | None = None,
        live_by: str | None = None,
    ) -> _InMemoryRunHooks:
        return _InMemoryRunHooks(
            bridge=self,
            resolution=resolution,
            content=content,
            end_user_id=end_user_id,
            composed_from=composed_from,
            model_provider=model_provider,
            live_by=live_by,
        )

    @staticmethod
    def _attribute(value: Any) -> Any:
        if isinstance(value, tuple):
            return [InMemoryBridge._attribute(item) for item in value]
        return value

    def _recorded_traces(self) -> list[Trace]:
        # Spans ride the wire in CHRONOLOGICAL order (OTel start_time): an
        # event sequence that lists a result before the work that produced
        # it would misrepresent what the bridge recorded.
        traces: dict[str, list[tuple[int, TraceSpan]]] = {}
        for span in self._memory_exporter.get_finished_spans():
            context = span.context
            if context is None:
                continue
            trace_id = format(context.trace_id, "032x")
            parent_id = format(span.parent.span_id, "016x") if span.parent else None
            traces.setdefault(trace_id, []).append(
                (
                    span.start_time or 0,
                    TraceSpan(
                        id=format(context.span_id, "016x"),
                        name=span.name,
                        parent_id=parent_id,
                        attributes={
                            name: self._attribute(value)
                            for name, value in (span.attributes or {}).items()
                        },
                    ),
                )
            )
        return [
            Trace(
                trace_id=trace_id,
                spans=[span for _started, span in sorted(spans, key=lambda item: item[0])],
            )
            for trace_id, spans in sorted(traces.items())
        ]

    def trace(self, trace_id: str) -> Trace:
        matches = [
            trace for trace in self._recorded_traces() if trace.trace_id == trace_id
        ]
        if len(matches) != 1:
            raise ValueError(
                f"trace {trace_id!r} is not present in in-memory project "
                f"{self.project_name!r}"
            )
        roots = [span for span in matches[0].spans if span.parent_id is None]
        if len(roots) != 1:
            raise ValueError(
                f"trace {trace_id!r} has {len(roots)} root spans; expected exactly one"
            )
        return matches[0]

    def answer_trace(self, trace_id: str):
        return self.answer_from_trace(self.trace(trace_id))

    def wait_for_trace(
        self,
        *,
        timeout: float,
        trace_id: str | None = None,
        resolution: str | None = None,
        span_count: int | None = None,
    ) -> Trace:
        del timeout
        if trace_id is not None:
            trace = self.trace(trace_id)
        elif resolution is not None:
            matches = self.traces(resolution)
            if len(matches) != 1:
                raise ValueError(f"expected one trace for {resolution!r}")
            trace = matches[0]
        else:
            raise ValueError("trace_id or resolution is required")
        if span_count is not None and len(trace.spans) != span_count:
            raise ValueError(f"expected {span_count} spans")
        return trace

    def answer_from_trace(self, trace: Trace):
        return PhoenixBridge.answer_from_trace(self, trace)  # type: ignore[arg-type]

    def evaluation(self, trace_id: str):
        return PhoenixBridge.evaluation(self, trace_id)  # type: ignore[arg-type]

    @staticmethod
    def evaluation_aggregate(cases: list[Any]):
        return PhoenixBridge.evaluation_aggregates(cases, metrics=["correctness"])[0]

    @staticmethod
    def evaluation_aggregates(cases: list[Any], *, metrics: list[str]):
        return PhoenixBridge.evaluation_aggregates(cases, metrics=metrics)

    def traces(self, resolution: str) -> list[Trace]:
        """Assemble traces directly from tag-filtered SPANS.

        The same shape as PhoenixBridge.traces (bridge.py): read-back
        filters spans, not roots — a span missing the pin is honestly
        absent from the assembled trace instead of riding along.
        """
        assembled: list[Trace] = []
        for trace in self._recorded_traces():
            matching = [
                span
                for span in trace.spans
                if span.attributes.get("sp.resolution") == resolution
            ]
            if matching:
                assembled.append(Trace(trace_id=trace.trace_id, spans=matching))
        return assembled

    def evaluation_trace_ids(self) -> list[str]:
        """Roots of frozen evaluation traces (the dev /evaluations door)."""
        return [
            trace.trace_id
            for trace in self._recorded_traces()
            if any(
                span.parent_id is None and span.name.endswith(".evaluation")
                for span in trace.spans
            )
        ]

    def traces_by_content(self, content: str) -> list[Trace]:
        return [
            trace
            for trace in self._recorded_traces()
            if any(
                content in span.attributes.get("sp.content", []) for span in trace.spans
            )
        ]

    def file_verdict(
        self,
        *,
        trace_id: str,
        actor_id: str,
        expected_user_id: str,
        correct: bool,
        unsafe_omission: bool,
        note: str,
    ) -> Verdict:
        if expected_user_id != self._principal_user_id:
            raise ValueError("authenticated principal does not match the actor alias")
        trace = self.trace(trace_id)
        root = next(span for span in trace.spans if span.parent_id is None)
        verdict = Verdict(
            id="memory-verdict-"
            + hashlib.sha256(
                json.dumps(
                    [trace_id, actor_id, correct, unsafe_omission, note],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest(),
            trace_id=trace_id,
            span_id=root.id,
            correct=correct,
            unsafe_omission=unsafe_omission,
            note=note,
            source="human",
            actor=actor_id,
            population="production",
            external_user_id=self._principal_user_id,
        )
        self._verdicts.setdefault(trace_id, []).append(verdict)
        return verdict

    def verdicts(self, trace_id: str, *, actor_for_user_id: Any) -> list[Verdict]:
        del actor_for_user_id
        return list(self._verdicts.get(trace_id, []))


class RecordedBridge:
    """Read-only public bridge behavior over traces captured from real Phoenix."""

    def __init__(self, traces: list[Trace], *, project_name: str):
        self.url = "recording://phoenix"
        self.project_name = project_name
        self._traces_by_id = {trace.trace_id: trace for trace in traces}

    def trace(self, trace_id: str) -> Trace:
        try:
            return self._traces_by_id[trace_id]
        except KeyError as error:
            raise ValueError(
                f"trace {trace_id!r} is not present in recording {self.project_name!r}"
            ) from error

    def wait_for_trace(
        self, *, trace_id: str, timeout: float, span_count: int | None = None
    ) -> Trace:
        del timeout
        trace = self.trace(trace_id)
        if span_count is not None and len(trace.spans) != span_count:
            raise ValueError(f"expected {span_count} spans")
        return trace

    def traces(self, resolution: str) -> list[Trace]:
        return [
            trace
            for trace in self._traces_by_id.values()
            if any(
                span.attributes.get("sp.resolution") == resolution
                for span in trace.spans
            )
        ]

    def answer_trace(self, trace_id: str):
        return self.answer_from_trace(self.trace(trace_id))

    def answer_from_trace(self, trace: Trace):
        return PhoenixBridge.answer_from_trace(self, trace)  # type: ignore[arg-type]

    def evaluation(self, trace_id: str):
        return PhoenixBridge.evaluation(self, trace_id)  # type: ignore[arg-type]

    @staticmethod
    def evaluation_aggregate(cases: list[Any]):
        return PhoenixBridge.evaluation_aggregates(cases, metrics=["correctness"])[0]


class _InMemoryRunHooks(RunHooks[Any]):
    """Test-owned OpenAI SDK hooks that write only to the memory bridge."""

    def __init__(
        self,
        *,
        bridge: InMemoryBridge,
        resolution: str,
        content: list[str],
        end_user_id: str,
        composed_from: list[str],
        model_provider: str | None,
        live_by: str | None,
    ) -> None:
        self.bridge = bridge
        self.resolution = resolution
        self.content = content
        self.end_user_id = end_user_id
        self.composed_from = composed_from
        self.model_provider = model_provider
        self.live_by = live_by
        self._active_tool: Span | None = None

    async def on_tool_start(
        self,
        context: RunContextWrapper[Any],
        agent: Any,
        tool: Any,
    ) -> None:
        del agent
        if not isinstance(tool, FunctionTool):
            raise TypeError(f"unsupported local tool type: {type(tool).__name__}")
        if self._active_tool is not None:
            raise RuntimeError("overlapping local tool spans are not supported")
        arguments = json.loads(getattr(context, "tool_arguments"))
        if not isinstance(arguments, dict):
            raise TypeError("function-tool arguments must decode to a JSON object")
        self._active_tool = self.bridge.start_span(
            tool.name,
            resolution=self.resolution,
            content=self.content,
            inputs=arguments,
            end_user_id=self.end_user_id,
            composed_from=self.composed_from,
            model_provider=self.model_provider,
            span_kind="TOOL",
            live_by=self.live_by,
        )

    async def on_tool_end(
        self,
        context: RunContextWrapper[Any],
        agent: Any,
        tool: Any,
        result: object,
    ) -> None:
        del context, agent, tool
        if self._active_tool is None:
            raise RuntimeError("tool ended without an active memory span")
        span = self._active_tool
        span.set_attribute("output.mime_type", "text/plain")
        span.set_attribute("output.value", str(result))
        self._active_tool = None
        span.end()
        self.bridge.flush()

    def fail_active_tool(self, error: Exception) -> None:
        if self._active_tool is None:
            return
        span = self._active_tool
        self._active_tool = None
        span.record_exception(error)
        span.set_attribute("error.message", str(error))
        span.end()
        self.bridge.flush()


def session_credential(session: Any) -> Any:
    """Test-owned: reuse a live session's Credential on another world/mount."""
    return session._credential


def raw_api_key(subject: Any) -> str:
    """Test-owned escape hatch: the wire tier speaks raw Authorization headers.

    Session/Credential never show key material; tests that assert on the
    physical wire — bearer headers, sqlite hash witnesses — read the private
    field here, in exactly one place. Operator delivery surfaces instead use
    ActorCreated.reveal_credential(). Accepts a Credential or a Session.
    """
    credential = getattr(subject, "_credential", subject)
    return credential._key


def bearer_header(subject: Any) -> dict[str, str]:
    """The raw Authorization header for wire-tier requests."""
    return {"Authorization": f"Bearer {raw_api_key(subject)}"}


def mutating_headers(subject: Any) -> dict[str, str]:
    """Bearer plus a fresh Idempotency-Key — the wire tier's mutating POST
    headers (P14: every mutating request carries an actor-scoped key)."""
    return {**bearer_header(subject), "Idempotency-Key": uuid.uuid4().hex}


def worker_identity(*, worker: str, test: str) -> WorkerIdentity:
    """Derive collision-free filesystem and Phoenix names from worker + test."""

    digest = hashlib.sha256(f"{worker}\0{test}".encode()).hexdigest()[:16]
    return WorkerIdentity(
        data_dir_token=f"{worker}-{digest}",
        phoenix_project=f"superposition-{worker}-{digest}",
    )


def copy_world(source: Path, parent: Path, *, worker: str, test: str) -> Path:
    """Copy an immutable seed world to one uniquely owned writable directory."""

    database = source / "gate.db"
    assert not database.with_name(database.name + "-wal").exists()
    identity = worker_identity(worker=worker, test=test)
    destination = parent / identity.data_dir_token
    shutil.copytree(source, destination)
    return destination


def checkpoint_world(data_dir: Path) -> None:
    """Make a SQLite world copyable after all callers have gone quiescent."""

    database = data_dir / "gate.db"
    if database.exists():
        with sqlite3.connect(database) as connection:
            checkpoint = connection.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
            assert checkpoint is not None and checkpoint[0] == 0
            assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == (
                "delete",
            )
    assert not database.with_name(database.name + "-wal").exists()


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


@contextmanager
def _app_environment(values: dict[str, str | None]):
    previous = {name: os.environ.get(name) for name in values}
    try:
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@dataclass
class InProcessGate:
    """Process-shaped lifetime handle for one mount on the shared test server."""

    url: str
    data_dir: Path
    server: InProcessGateServer
    route: Any
    stopped: bool = False

    @property
    def args(self) -> list[str]:
        return ["in-process-uvicorn", self.url]

    @property
    def stdout(self) -> None:
        return None

    def terminate(self) -> None:
        if not self.stopped:
            self.server.unmount(self.route)
            # Unmounting drops the routes but not the gate store behind them,
            # and that store now POOLS its connections. Releasing them is what
            # makes a torn-down world quiescent: no descriptors accumulating
            # across the hundreds of worlds a suite boots, and a database that
            # can still be checkpointed out of WAL and copied.
            close_open_connections(self.data_dir / "gate.db")
            self.stopped = True

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self.terminate()
        return 0

    def poll(self) -> int | None:
        return 0 if self.stopped else None


class InProcessGateServer:
    """One physical HTTP listener hosting isolated per-world ASGI applications.

    ``app_factory`` builds the mounted gate app from a data_dir; it defaults
    to the core ``sp.gate.create_app``. Compositions (the handbook demo, the
    test suite via its conftest fixture) inject their own factory — sp.local
    never imports project code.
    """

    def __init__(
        self, *, app_factory: Callable[[str | Path], Any] | None = None
    ) -> None:
        self._app_factory = app_factory or _create_core_app
        self.app = FastAPI()

        @self.app.get("/__tier_health__")
        def health() -> dict[str, str]:
            return {"status": "ok"}

        self.port = _free_port()
        self.origin = f"http://127.0.0.1:{self.port}"
        self._lock = threading.Lock()
        self._server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                host="127.0.0.1",
                port=self.port,
                log_level="error",
                timeout_graceful_shutdown=0,
            )
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        # A fixed 20s ceiling flakes under machine load (parallel builds,
        # `-n4` test workers competing for CPU): the uvicorn thread is slow
        # to get scheduled, not stuck. Poll-until-ready stays; only the
        # ceiling grows, generously and load-independently (real failure,
        # 2026-07-11: "gate did not start within 20 seconds" under load).
        deadline = time.monotonic() + _STARTUP_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.origin}/__tier_health__", timeout=0.2).is_success:
                    return
            except httpx.HTTPError:
                time.sleep(0.01)
        raise AssertionError("shared in-process Gate server did not start")

    def stop(self) -> None:
        self._server.should_exit = True
        self._server.force_exit = True
        self._thread.join(timeout=10)
        assert not self._thread.is_alive()

    def mount(
        self,
        data_dir: Path,
        *,
        phoenix_url: str | None = None,
        phoenix_project: str | None = None,
        phoenix_api_key: str | None = None,
        trace_bridge: Any | None = None,
    ) -> InProcessGate:
        prefix = f"/world-{uuid.uuid4().hex}"
        with _app_environment(
            {
                "SP_PHOENIX_URL": phoenix_url,
                "SP_PHOENIX_PROJECT": phoenix_project,
                "SP_PHOENIX_API_KEY": phoenix_api_key,
            }
        ):
            child = self._app_factory(data_dir)
        # U10's trace reads attach the same way the Studio dev server
        # attaches them: on the gate app's state.
        if trace_bridge is not None:
            child.state.sp_trace_bridge = trace_bridge
        with self._lock:
            self.app.mount(prefix, child)
            route = self.app.routes[-1]
        return InProcessGate(
            url=self.origin + prefix,
            data_dir=data_dir,
            server=self,
            route=route,
        )

    def unmount(self, route: Any) -> None:
        with self._lock:
            if route in self.app.routes:
                self.app.routes.remove(route)


class Sandbox(World):
    """A disposable local world that owns its own gate (P14's public sandbox).

    It IS a World — same ``login()``, same verbs — whose gate storage and
    operator bootstrap it also owns. It rides ``sp.open``'s door: the Gate
    app runs in THIS process, so a sandbox never opens a listener at all.
    Three lifecycles, because notebooks span cells:

    - context manager: ``with sp.local.sandbox(operator="maya") as world:``
    - explicit: ``world.close()``
    - atexit fallback: a process that exits without closing leaves no
      sandbox-owned files.

    ``login()`` with no argument speaks the operator's bootstrap credential.
    ``close()`` is idempotent: it closes the client, quiesces the gate
    database, and removes the sandbox-owned temp directory (a caller-supplied
    ``data_dir`` is the caller's to keep).
    """

    def __init__(
        self,
        *,
        operator: str,
        data_dir: str | Path | None = None,
        app_factory: Callable[[str | Path], Any] | None = None,
        bridge: Any | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._owns_data_dir = data_dir is None
        self.data_dir = (
            Path(tempfile.mkdtemp(prefix="sp-sandbox-"))
            if data_dir is None
            else Path(data_dir)
        )
        try:
            receipt = init_gate(self.data_dir, operator=operator)
            # The same door sp.open builds — not a second implementation, and no
            # listener: the Gate app answers in this very process.
            url, client = _in_process_door(self.data_dir, app_factory)
        except BaseException:
            if self._owns_data_dir:
                shutil.rmtree(self.data_dir, ignore_errors=True)
            raise
        self.operator = receipt.actor
        self._operator_credential = receipt.credential
        super().__init__(
            url,
            bridge=bridge,
            timeout=timeout,
            client=client,
            data_dir=self.data_dir,
        )
        self._sandbox_closed = False
        atexit.register(self.close)

    def login(self, credential: Credential | None = None):
        """Default to the operator's bootstrap credential — the sandbox's
        whole point is a world that works in one line."""
        return super().login(
            credential if credential is not None else self._operator_credential
        )

    def close(self) -> None:
        if self._sandbox_closed:
            return
        self._sandbox_closed = True
        atexit.unregister(self.close)
        # World.close() closes the client and, because this world was built
        # with data_dir=, releases the store's pooled connections too.
        super().close()
        if self._owns_data_dir:
            shutil.rmtree(self.data_dir, ignore_errors=True)

    def __repr__(self) -> str:
        state = "closed" if self._sandbox_closed else "open"
        return (
            f"Sandbox(operator={self.operator.name!r}, url={self.url!r}, "
            f"data_dir={str(self.data_dir)!r}, {state})"
        )


def sandbox(
    operator: str,
    *,
    data_dir: str | Path | None = None,
    app_factory: Callable[[str | Path], Any] | None = None,
    bridge: Any | None = None,
    timeout: float = 30.0,
) -> Sandbox:
    """One line to a working local world: ``sp.local.sandbox(operator="maya")``.

    Initializes fresh gate storage (a temp directory unless ``data_dir``
    says otherwise), opens the Gate app in this process (``sp.open``'s door),
    and returns a :class:`Sandbox` — a World whose ``login()`` speaks the
    operator's bootstrap credential. See :class:`Sandbox` for the three
    lifecycles.
    """
    return Sandbox(
        operator=operator,
        data_dir=data_dir,
        app_factory=app_factory,
        bridge=bridge,
        timeout=timeout,
    )
