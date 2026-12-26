"""Stamp resolution pins into Phoenix and read traces back by pin."""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from email.parser import BytesParser
from email.policy import default
from typing import Any

import httpx
from agents import FunctionTool, RunContextWrapper, RunHooks
from opentelemetry import baggage as otel_baggage
from opentelemetry.sdk.trace import SpanProcessor
from opentelemetry.trace import Link, Span, use_span
from phoenix.client import Client
from phoenix.otel import register
from phoenix.trace.dsl import SpanQuery

from sp.records import (
    AnswerTrace,
    Evaluation,
    EvaluationAggregate,
    EvaluationCase,
    Json,
    Trace,
    TraceSpan,
    Verdict,
)

# The sp.* pin keys that ride OTel baggage into node bodies and get copied
# onto every span the platform sees (sp.resolution today; sp.content joins
# when the content coordinate lands).
PIN_BAGGAGE_KEYS = ("sp.resolution", "sp.content", "sp.revision")


class PinStampingSpanProcessor(SpanProcessor):
    """Copy whitelisted sp.* baggage keys onto EVERY span at creation.

    Read-back filters spans, not roots (`traces()` assembles a Trace directly
    from tag-filtered spans), so every span must carry the pin. Spans minted
    by an engine's telemetry processor already carry it via
    ``extra_attributes``; spans created by third-party instrumentation inside
    node bodies carry nothing — this processor reads the pins off the ambient
    OTel baggage (put there by the engine adapter) and stamps them.
    Existing span attributes are never overwritten.
    """

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        for key in PIN_BAGGAGE_KEYS:
            if (span.attributes or {}).get(key) is not None:
                continue
            value = otel_baggage.get_baggage(key, parent_context)
            if value is not None:
                span.set_attribute(key, value)


class _TraceNotReady(ValueError):
    """An immediate Phoenix read found no complete single-root trace yet."""


class PhoenixBridge:
    """The minimal outward and inward bridge to one Phoenix service."""

    def __init__(
        self,
        url: str,
        *,
        project_name: str,
        api_key: str | None = None,
        enrich_openinference: bool = False,
    ) -> None:
        self.url = url.rstrip("/")
        self.project_name = project_name
        self.enrich_openinference = enrich_openinference
        self._api_key = api_key
        self._provider = register(
            endpoint=f"{self.url}/v1/traces",
            project_name=project_name,
            batch=False,
            set_global_tracer_provider=False,
            protocol="http/protobuf",
            verbose=False,
            api_key=api_key,
        )
        # TRAP (empirically found): phoenix.otel's TracerProvider overrides
        # add_span_processor with replace_default_processor=True by DEFAULT —
        # the first added processor silently tears down Phoenix's own
        # exporting processor (no exception, no log line; export just stops).
        # replace_default_processor=False is mandatory here.
        self._provider.add_span_processor(
            PinStampingSpanProcessor(), replace_default_processor=False
        )
        self._tracer = self._provider.get_tracer("sp")
        self._client = Client(base_url=self.url, api_key=api_key)

    @property
    def tracer_provider(self) -> Any:
        """The bridge's PRIVATE provider — injected into engine reporters.

        Handed to the engine's telemetry processor
        by ``configure()``; never installed as the global OTel provider.
        """
        return self._provider

    def principal_user_id(self) -> str:
        if self._api_key is None:
            raise ValueError("Phoenix bridge has no authenticated user API key")
        response = httpx.get(
            f"{self.url}/v1/user",
            headers={"Authorization": f"Bearer {self._api_key}"},
            timeout=10,
        )
        response.raise_for_status()
        data = response.json().get("data")
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise ValueError(
                "Phoenix credential did not resolve to an authenticated user"
            )
        return data["id"]

    def trace(self, trace_id: str) -> Trace:
        try:
            spans = self._client.spans.get_spans(
                project_identifier=self.project_name,
                trace_ids=[trace_id],
                limit=100,
            )
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
            spans = []
        traces = self._assemble_traces(spans)
        if len(traces) != 1 or traces[0].trace_id != trace_id:
            raise _TraceNotReady(
                f"trace {trace_id!r} is not present in Phoenix project "
                f"{self.project_name!r}"
            )
        roots = [span for span in traces[0].spans if span.parent_id is None]
        if len(roots) != 1:
            error = _TraceNotReady if len(roots) == 0 else ValueError
            raise error(
                f"trace {trace_id!r} has {len(roots)} root spans; expected exactly one"
            )
        return traces[0]

    def wait_for_trace(
        self,
        *,
        timeout: float,
        trace_id: str | None = None,
        resolution: str | None = None,
        text: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        span_count: int | None = None,
    ) -> Trace:
        """Wait explicitly for one complete trace by id, resolution, or query."""
        if sum(value is not None for value in (trace_id, resolution, text)) != 1:
            raise ValueError("provide exactly one of trace_id, resolution, or text")
        if text is not None and (start is None or end is None):
            raise ValueError("text waits require start and end")
        deadline = time.monotonic() + timeout
        last_error: _TraceNotReady | None = None
        while True:
            try:
                if trace_id is not None:
                    candidate = self.trace(trace_id)
                elif resolution is not None:
                    try:
                        matches = self.traces(resolution)
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code != 404:
                            raise
                        matches = []
                    if len(matches) != 1:
                        raise _TraceNotReady(
                            f"resolution {resolution!r} has {len(matches)} traces; "
                            "expected exactly one"
                        )
                    candidate = matches[0]
                else:
                    assert text is not None and start is not None and end is not None
                    matches = self.find_traces(text=text, start=start, end=end)
                    if not matches:
                        raise _TraceNotReady(f"trace containing {text!r} is not present")
                    candidate = matches[0]
                if span_count is None or len(candidate.spans) == span_count:
                    return candidate
                raise _TraceNotReady(
                    f"trace {candidate.trace_id!r} has {len(candidate.spans)} spans; "
                    f"expected {span_count}"
                )
            except _TraceNotReady as error:
                last_error = error
            if time.monotonic() >= deadline:
                sought = trace_id or resolution or repr(text)
                if last_error is not None:
                    raise last_error
                raise TimeoutError(f"trace {sought} was not found within {timeout}s")
            time.sleep(0.05)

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
        principal_user_id = self.principal_user_id()
        if principal_user_id != expected_user_id:
            raise ValueError(
                "authenticated Phoenix principal does not match the Gate actor's "
                f"phoenix alias: {principal_user_id!r} != {expected_user_id!r}"
            )
        trace = self.wait_for_trace(trace_id=trace_id, timeout=3)
        root = next(span for span in trace.spans if span.parent_id is None)
        identifier = hashlib.sha256(
            f"{actor_id}\0expert-verdict".encode("utf-8")
        ).hexdigest()
        inserted = self._client.spans.add_span_annotation(
            span_id=root.id,
            annotation_name="expert-verdict",
            annotator_kind="HUMAN",
            label="correct" if correct else "incorrect",
            score=1.0 if correct else 0.0,
            explanation=note,
            metadata={"unsafe_omission": unsafe_omission},
            identifier=identifier,
            sync=True,
        )
        if inserted is None:
            raise RuntimeError("Phoenix did not return the synchronous annotation id")
        return Verdict(
            id=inserted["id"],
            trace_id=trace_id,
            span_id=root.id,
            correct=correct,
            unsafe_omission=unsafe_omission,
            note=note,
            source="human",
            actor=actor_id,
            external_user_id=principal_user_id,
            population="production",
        )

    def answer_trace(self, trace_id: str) -> AnswerTrace:
        return self.answer_from_trace(
            self.wait_for_trace(trace_id=trace_id, timeout=3)
        )

    def answer_from_trace(self, trace: Trace) -> AnswerTrace:
        """Validate one already-fetched trace as a captured answer."""
        trace_id = trace.trace_id
        root = next(span for span in trace.spans if span.parent_id is None)
        results = [span for span in trace.spans if span.name.endswith(".result")]
        if len(results) != 1:
            raise ValueError(
                f"trace {trace_id!r} has {len(results)} result spans; expected exactly one"
            )
        resolution = root.attributes.get("sp.resolution")
        content = root.attributes.get("sp.content")
        if not isinstance(resolution, str):
            raise ValueError(f"trace {trace_id!r} has no target resolution pin")
        if not (
            isinstance(content, list)
            and len(content) == 2
            and all(isinstance(item, str) for item in content)
        ):
            raise ValueError(
                f"trace {trace_id!r} must carry exact KB/profile content pins"
            )
        for span in trace.spans:
            if span.attributes.get("sp.resolution") != resolution:
                raise ValueError(f"trace {trace_id!r} has inconsistent resolution pins")
            if span.attributes.get("sp.content") != content:
                raise ValueError(f"trace {trace_id!r} has inconsistent content pins")
        inputs = root.attributes.get("input.value")
        if not isinstance(inputs, str):
            raise ValueError(f"trace {trace_id!r} root has no canonical input")
        decoded = json.loads(inputs)
        question = decoded.get("question") if isinstance(decoded, dict) else None
        if not isinstance(question, str) or not question:
            raise ValueError(f"trace {trace_id!r} root has no question")
        answer = results[0].attributes.get("output.value")
        if not isinstance(answer, str):
            raise ValueError(f"trace {trace_id!r} result has no text answer")
        return AnswerTrace(
            trace_id=trace_id,
            question=question,
            answer=answer,
            resolution=resolution,
            content=content,
        )

    def evaluation(self, trace_id: str) -> Evaluation:
        trace = self.wait_for_trace(trace_id=trace_id, timeout=3)
        root = next(span for span in trace.spans if span.parent_id is None)
        target_resolution = root.attributes.get("sp.resolution")
        content = root.attributes.get("sp.content")
        judge_resolution = root.attributes.get("sp.judge-resolution")
        if not isinstance(target_resolution, str) or not target_resolution:
            raise ValueError(f"evaluation trace {trace_id!r} has no target resolution")
        if not (
            isinstance(content, list)
            and len(content) == 1
            and isinstance(content[0], str)
        ):
            raise ValueError(
                f"evaluation trace {trace_id!r} must pin one test-set version"
            )
        if not isinstance(judge_resolution, str) or not judge_resolution:
            raise ValueError(f"evaluation trace {trace_id!r} has no judge resolution")
        for span in trace.spans:
            if span.attributes.get("sp.resolution") != target_resolution:
                raise ValueError(
                    f"evaluation trace {trace_id!r} has inconsistent target pins"
                )
            if span.attributes.get("sp.content") != content:
                raise ValueError(
                    f"evaluation trace {trace_id!r} has inconsistent test-set pins"
                )
            if span.attributes.get("sp.judge-resolution") != judge_resolution:
                raise ValueError(
                    f"evaluation trace {trace_id!r} has inconsistent judge pins"
                )
        finals = [
            span for span in trace.spans if "sp.evaluation.cases" in span.attributes
        ]
        if len(finals) != 1:
            raise ValueError(
                f"evaluation trace {trace_id!r} has {len(finals)} frozen result spans"
            )
        cases_json = finals[0].attributes["sp.evaluation.cases"]
        aggregate_json = finals[0].attributes.get("sp.evaluation.aggregate")
        if not isinstance(cases_json, str) or not isinstance(aggregate_json, str):
            raise ValueError(f"evaluation trace {trace_id!r} has non-canonical results")
        cases = [EvaluationCase.model_validate(item) for item in json.loads(cases_json)]
        stored = [EvaluationAggregate.model_validate(item) for item in json.loads(aggregate_json)]
        metrics = [item.metric for item in stored]
        recomputed = PhoenixBridge.evaluation_aggregates(cases, metrics=metrics)
        if stored != recomputed:
            raise ValueError(
                f"evaluation trace {trace_id!r} aggregate does not match frozen cases"
            )
        return Evaluation(
            trace_id=trace_id,
            target_resolution=target_resolution,
            test_set_version=content[0],
            judge_resolution=judge_resolution,
            metrics=metrics,
            cases=cases,
            aggregates=recomputed,
        )

    @staticmethod
    def evaluation_aggregates(
        cases: list[EvaluationCase], *, metrics: list[str]
    ) -> list[EvaluationAggregate]:
        cases = [case for case in cases if case.population == "curated"]
        total = len(cases)
        if total == 0:
            raise ValueError("evaluation has no frozen cases")
        cells_by_case = [
            {cell.metric: cell for cell in case.metrics} for case in cases
        ]
        if any(set(cells) != set(metrics) for cells in cells_by_case):
            raise ValueError("every curated case must carry exactly one cell per metric")
        aggregates: list[EvaluationAggregate] = []
        for metric in metrics:
            passed = sum(cells[metric].passed for cells in cells_by_case)
            aggregates.append(
                EvaluationAggregate(
                    metric=metric,
                    passed=passed,
                    total=total,
                    pass_rate=passed / total,
                    case_ids=[case.golden_id for case in cases],
                )
            )
        return aggregates

    def verdicts(
        self,
        trace_id: str,
        *,
        actor_for_user_id: Callable[[str], str | None],
    ) -> list[Verdict]:
        trace = self.wait_for_trace(trace_id=trace_id, timeout=3)
        root = next(span for span in trace.spans if span.parent_id is None)
        annotations = self._client.spans.get_span_annotations(
            span_ids=[root.id],
            project_identifier=self.project_name,
            include_annotation_names=["expert-verdict"],
        )
        verdicts: list[Verdict] = []
        for annotation in annotations:
            result = annotation.get("result") or {}
            label = result.get("label")
            score = result.get("score")
            if (label, score) == ("correct", 1.0):
                correct = True
            elif (label, score) == ("incorrect", 0.0):
                correct = False
            else:
                raise ValueError(
                    f"expert-verdict annotation {annotation['id']} has inconsistent "
                    f"label/score: {label!r}/{score!r}"
                )
            metadata = annotation.get("metadata") or {}
            unsafe_omission = metadata.get("unsafe_omission")
            if not isinstance(unsafe_omission, bool):
                raise ValueError(
                    f"expert-verdict annotation {annotation['id']} lacks boolean "
                    "unsafe_omission metadata"
                )
            user_id = annotation.get("user_id")
            actor = actor_for_user_id(user_id) if isinstance(user_id, str) else None
            verdicts.append(
                Verdict(
                    id=annotation["id"],
                    trace_id=trace_id,
                    span_id=root.id,
                    correct=correct,
                    unsafe_omission=unsafe_omission,
                    note=str(result.get("explanation") or ""),
                    source="human" if actor is not None else "machine",
                    actor=actor,
                    external_user_id=user_id,
                    population="production",
                )
            )
        return sorted(
            verdicts, key=lambda verdict: (verdict.source != "human", verdict.id)
        )

    @contextmanager
    def stamp(
        self,
        name: str,
        *,
        resolution: str,
        content: list[str],
        revisions: list[str] | None = None,
        inputs: Json,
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

    def flush(self) -> None:
        if not self._provider.force_flush():
            raise RuntimeError("Phoenix trace export did not flush")

    def start_span(
        self,
        name: str,
        *,
        resolution: str,
        content: list[str],
        revisions: list[str] | None = None,
        inputs: Json,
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
        return self._tracer.start_span(name, attributes=attributes, links=links)

    def run_hooks(
        self,
        *,
        resolution: str,
        content: list[str],
        end_user_id: str,
        composed_from: list[str],
        model_provider: str | None = None,
        live_by: str | None = None,
    ) -> PhoenixRunHooks:
        return PhoenixRunHooks(
            bridge=self,
            resolution=resolution,
            content=content,
            end_user_id=end_user_id,
            composed_from=composed_from,
            model_provider=model_provider,
            live_by=live_by,
        )

    def traces(self, resolution: str) -> list[Trace]:
        spans = self._client.spans.get_spans(
            project_identifier=self.project_name,
            attributes={"sp.resolution": resolution},
            limit=100,
        )
        return self._assemble_traces(spans)

    def traces_by_content(self, content: str) -> list[Trace]:
        literal = json.dumps(content)
        query = (
            SpanQuery()
            .select("trace_id")
            .where(
                f'attributes["sp"]["content"][0] == {literal} or '
                f'attributes["sp"]["content"][1] == {literal}'
            )
        )
        trace_ids = self._query_trace_ids(query)
        if not trace_ids:
            return []
        spans = self._client.spans.get_spans(
            project_identifier=self.project_name,
            trace_ids=sorted(trace_ids),
            limit=100,
        )
        return self._assemble_traces(spans)

    def find_traces(
        self,
        *,
        text: str,
        start: datetime,
        end: datetime,
    ) -> list[Trace]:
        """Find project traces containing text inside one UTC interval."""
        if not text:
            raise ValueError("trace query text must not be empty")
        if self._api_key is None:
            raise ValueError("authenticated Phoenix credential is required")
        for label, value in (("start", start), ("end", end)):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"trace query {label} must be timezone-aware UTC")
            if value.utcoffset().total_seconds() != 0:
                raise ValueError(f"trace query {label} must use UTC")
        if start > end:
            raise ValueError("trace query start must not be after end")
        literal = json.dumps(text)
        query = (
            SpanQuery()
            .select("trace_id")
            .where(f"{literal} in input.value or {literal} in output.value")
        )
        trace_ids = self._query_trace_ids(query, start=start, end=end)
        if not trace_ids:
            return []
        return [self.trace(trace_id) for trace_id in sorted(trace_ids)]

    def _query_trace_ids(
        self,
        query: SpanQuery,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> set[str]:
        headers = {"Accept": "application/json"}
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        response = httpx.post(
            f"{self.url}/v1/spans",
            params={"project_name": self.project_name},
            headers=headers,
            json={
                "queries": [query.to_dict()],
                "start_time": start.isoformat() if start is not None else None,
                "end_time": end.isoformat() if end is not None else None,
                "limit": 100,
            },
            timeout=10,
        )
        response.raise_for_status()
        content_type = response.headers.get("content-type")
        if not content_type or not content_type.startswith("multipart/mixed"):
            raise RuntimeError(
                f"Phoenix span query returned unexpected content type: {content_type!r}"
            )
        message = BytesParser(policy=default).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
            + response.content
        )
        trace_ids: set[str] = set()
        for part in message.iter_parts():
            payload = json.loads(part.get_content())
            for row in payload["data"]:
                trace_ids.update(
                    str(value)
                    for key, value in row.items()
                    if key.endswith("context.trace_id")
                )
        return trace_ids

    @staticmethod
    def _assemble_traces(spans: list[Any]) -> list[Trace]:
        by_trace: dict[str, list[TraceSpan]] = defaultdict(list)
        for span in spans:
            context = span["context"]
            trace_id = context["trace_id"]
            by_trace[trace_id].append(
                TraceSpan(
                    id=context["span_id"],
                    name=span["name"],
                    parent_id=span.get("parent_id"),
                    attributes=dict(span.get("attributes", {})),
                )
            )
        return [
            Trace(
                trace_id=trace_id, spans=sorted(trace_spans, key=lambda item: item.id)
            )
            for trace_id, trace_spans in sorted(by_trace.items())
        ]


class PhoenixRunHooks(RunHooks[Any]):
    """Map the SDK's real local-tool lifecycle into the active Phoenix trace."""

    def __init__(
        self,
        *,
        bridge: PhoenixBridge,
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
        if self._active_tool is None:
            raise RuntimeError("tool ended without an active Phoenix span")
        span = self._active_tool
        span.set_attribute("output.mime_type", "text/plain")
        span.set_attribute("output.value", str(result))
        self._active_tool = None
        span.end()
        self.bridge.flush()

    def fail_active_tool(self, error: Exception) -> None:
        """Close the tool span when the SDK aborts before its end hook."""
        if self._active_tool is None:
            return
        span = self._active_tool
        self._active_tool = None
        span.record_exception(error)
        span.set_attribute("error.message", str(error))
        span.end()
        try:
            self.bridge.flush()
        except Exception as flush_error:
            error.add_note(
                f"Phoenix failed to export the tool error span: {flush_error}"
            )
