"""The in-process trace bridges ``sp.local`` serves: spans in OTel memory, or a recording."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sp.bridge import PhoenixBridge, PinStampingSpanProcessor
from sp.records import Trace, TraceSpan

from agents import FunctionTool, RunContextWrapper, RunHooks
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import Link, Span, use_span


class InMemoryBridge:
    """Public-contract bridge backed by OTel memory instead of Phoenix HTTP."""

    def __init__(
        self,
        *,
        project_name: str,
        enrich_openinference: bool = False,
    ):
        self.url = "memory://phoenix"
        self.project_name = project_name
        self.enrich_openinference = enrich_openinference
        self._memory_provider = TracerProvider()
        self._memory_exporter = InMemorySpanExporter()
        self._memory_provider.add_span_processor(
            SimpleSpanProcessor(self._memory_exporter)
        )
        # Same pin machinery as the real bridge (the plain SDK provider has
        # no replace_default_processor trap — that kwarg is phoenix.otel's).
        self._memory_provider.add_span_processor(PinStampingSpanProcessor())
        self._memory_tracer = self._memory_provider.get_tracer("sp")

    @property
    def tracer_provider(self) -> TracerProvider:
        """The bridge's private provider — mirrors PhoenixBridge's surface."""
        return self._memory_provider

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

    def traces_by_content(self, content: str) -> list[Trace]:
        return [
            trace
            for trace in self._recorded_traces()
            if any(
                content in span.attributes.get("sp.content", []) for span in trace.spans
            )
        ]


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
