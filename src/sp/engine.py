"""The sole adapter between sp's data plane and Hypergraph/Hypster."""

from __future__ import annotations

import types
from collections.abc import Callable, Mapping
from importlib import import_module
from typing import Annotated, Any, Union, cast, get_args, get_origin

from opentelemetry import baggage as otel_baggage
from opentelemetry import context as otel_context
from opentelemetry import trace as otel_trace

from sp.identity import (
    IdentityUnavailableError,
    RuntimeIdentity,
    _PayloadContext,
    _UNHANDLED,
    _type_name,
    identify_runtime as _identify_runtime,
)
from sp.mint import (
    EngineAdapter,
    IdentityPayload,
    ParameterEvent,
    PauseOutcome,
    ResolvedContentBinding,
    RunPins,
    SpaceDescriptionRequest,
    flatten_values,
)
from sp.records import Json, ParameterKind


_MISSING_ADAPTER = (
    "HypergraphAdapter is unavailable: it needs hypergraph and hypster, from "
    'pip install "superposition-py[engine]"'
)


def _engine_module(name: str) -> Any:
    try:
        return import_module(name)
    except ModuleNotFoundError as error:
        raise RuntimeError(f"{_MISSING_ADAPTER} (missing {error.name})") from None


_HYPSTER = _engine_module("hypster")
_HYPERGRAPH = _engine_module("hypergraph")
_OTEL = _engine_module("hypergraph.events.otel")
_RUNNERS = _engine_module("hypergraph.runners")
_PROCESSOR_BASE = _engine_module(
    "hypergraph.events.processor"
).TypedEventProcessor


#: sp's vocabulary as a membership set, for the seam check below.
_PARAMETER_KINDS: tuple[str, ...] = get_args(ParameterKind)


class _RichParameterTracker:
    def __init__(self) -> None:
        self.parameters: list[ParameterEvent] = []

    def record_parameter(
        self,
        *,
        path: str,
        name: str,
        kind: str,
        default_value: Any,
        selected_value: Any,
        options: list[Any] | None = None,
        minimum: Any | None = None,
        maximum: Any | None = None,
        description: str | None = None,
        metadata: Json | None = None,
    ) -> None:
        # The vocabulary is sp's (records.ParameterKind), so an engine that
        # grows a kind sp has never seen is refused HERE — at the one seam —
        # rather than reaching a record or a Studio control that cannot render
        # it honestly.
        if kind not in _PARAMETER_KINDS:
            raise ValueError(
                f"unknown parameter kind {kind!r}; sp's ParameterKind "
                f"vocabulary is {', '.join(_PARAMETER_KINDS)}"
            )
        self.parameters.append(
            ParameterEvent(
                path=path,
                name=name,
                kind=cast(ParameterKind, kind),
                default_value=default_value,
                selected_value=selected_value,
                options=options,
                minimum=minimum,
                maximum=maximum,
                description=description,
                metadata=metadata,
            )
        )


class _RunPinState:
    """Freeze acquired pins per run and inherit them into nested spans."""

    def __init__(
        self,
        pins: RunPins,
        acquire_pins: Callable[[], RunPins] | None = None,
    ) -> None:
        self._pins = pins
        self._acquire_pins = acquire_pins
        self._span_pins: dict[str, RunPins] = {}

    def begin_run(self, event: Any) -> RunPins:
        inherited = self._span_pins.get(event.parent_span_id)
        pins = inherited if inherited is not None else self._pins
        if inherited is None and self._acquire_pins is not None:
            pins = pins.overlay(self._acquire_pins())
        self._span_pins[event.span_id] = pins
        return pins

    def begin_node(self, event: Any) -> RunPins:
        pins = self._span_pins.get(event.parent_span_id, self._pins)
        self._span_pins[event.span_id] = pins
        return pins

    def for_span(self, span_id: str) -> RunPins:
        return self._span_pins.get(span_id, self._pins)

    def end(self, span_id: str) -> None:
        self._span_pins.pop(span_id, None)

    def clear(self) -> None:
        self._span_pins.clear()


class PinBaggageProcessor(_PROCESSOR_BASE):
    """Attach frozen run pins as baggage only around engine node bodies."""

    def __init__(self, run_pins: _RunPinState) -> None:
        self._run_pins = run_pins
        self._tokens: dict[str, Any] = {}
        self._contexts: dict[str, Any] = {}

    def _attach(self, span_id: str, pins: RunPins) -> None:
        ctx = otel_context.get_current()
        for key, value in pins.attributes().items():
            ctx = otel_baggage.set_baggage(key, value, context=ctx)
        self._contexts[span_id] = ctx
        self._tokens[span_id] = otel_context.attach(ctx)

    def _detach_if_current(self, span_id: str) -> None:
        token = self._tokens.pop(span_id, None)
        ctx = self._contexts.pop(span_id, None)
        if token is not None and otel_context.get_current() is ctx:
            otel_context.detach(token)

    def on_node_start(self, event: Any) -> None:
        pins = self._run_pins.begin_node(event)
        self._attach(event.span_id, pins)

    def on_run_start(self, event: Any) -> None:
        self._run_pins.begin_run(event)

    def on_run_end(self, event: Any) -> None:
        self._run_pins.end(event.span_id)

    def on_node_end(self, event: Any) -> None:
        self._detach_if_current(event.span_id)
        self._run_pins.end(event.span_id)

    def on_node_error(self, event: Any) -> None:
        self._detach_if_current(event.span_id)
        self._run_pins.end(event.span_id)

    def on_interrupt(self, event: Any) -> None:
        self._detach_if_current(event.span_id)
        self._run_pins.end(event.span_id)

    def shutdown(self) -> None:
        self._tokens.clear()
        self._contexts.clear()
        self._run_pins.clear()


class RunPinOpenTelemetryProcessor(_PROCESSOR_BASE):
    """Compose Hypergraph's reporter with public OTel pin stamping."""

    def __init__(
        self,
        run_pins: _RunPinState,
        *,
        tracer_provider: Any,
        enrich_openinference: bool = False,
    ) -> None:
        self._reporter = _OTEL.OpenTelemetryProcessor(
            tracer_provider=tracer_provider,
        )
        self._run_pins = run_pins
        self._enrich_openinference = enrich_openinference
        self._logical_names: dict[str, str] = {}

    def _stamp(self, span_id: str) -> None:
        span = otel_trace.get_current_span()
        for key, value in self._run_pins.for_span(span_id).attributes().items():
            span.set_attribute(key, value)

    def _enrich(self, event: Any, logical_name: str) -> None:
        self._logical_names[event.span_id] = logical_name
        if not self._enrich_openinference:
            return
        span = otel_trace.get_current_span()
        span.set_attribute("openinference.span.kind", "CHAIN")
        span.set_attribute("graph.node.id", logical_name)
        span.set_attribute("graph.node.name", logical_name)
        parent_name = self._logical_names.get(event.parent_span_id)
        if parent_name is not None:
            span.set_attribute("graph.node.parent_id", parent_name)

    def on_run_start(self, event: Any) -> None:
        self._reporter.on_run_start(event)
        self._stamp(event.span_id)
        self._enrich(event, event.graph_name or "graph")

    def on_node_start(self, event: Any) -> None:
        self._reporter.on_node_start(event)
        self._stamp(event.span_id)
        self._enrich(event, event.node_name)

    def on_run_end(self, event: Any) -> None:
        self._reporter.on_run_end(event)
        self._logical_names.pop(event.span_id, None)

    def on_node_end(self, event: Any) -> None:
        self._reporter.on_node_end(event)
        self._logical_names.pop(event.span_id, None)

    def on_node_error(self, event: Any) -> None:
        self._reporter.on_node_error(event)
        self._logical_names.pop(event.span_id, None)

    def on_superstep_start(self, event: Any) -> None:
        self._reporter.on_superstep_start(event)

    def on_route_decision(self, event: Any) -> None:
        self._reporter.on_route_decision(event)

    def on_cache_hit(self, event: Any) -> None:
        self._reporter.on_cache_hit(event)

    def on_interrupt(self, event: Any) -> None:
        self._reporter.on_interrupt(event)
        self._logical_names.pop(event.span_id, None)

    def on_stop_requested(self, event: Any) -> None:
        self._reporter.on_stop_requested(event)

    def shutdown(self) -> None:
        self._logical_names.clear()
        self._reporter.shutdown()


class HypergraphAdapter(EngineAdapter):
    """Translate engine objects into sp-owned data without wrapping execution."""

    def instrument(
        self,
        runtime: Any,
        pins: RunPins,
        tracer_provider: Any,
        *,
        acquire_pins: Callable[[], RunPins] | None = None,
        enrich_openinference: bool = False,
    ) -> Any:
        if not isinstance(runtime, _HYPERGRAPH.Graph):
            return runtime
        run_pins = _RunPinState(pins, acquire_pins)
        return runtime.with_processors(
            PinBaggageProcessor(run_pins),
            RunPinOpenTelemetryProcessor(
                run_pins,
                tracer_provider=tracer_provider,
                enrich_openinference=enrich_openinference,
            ),
        )

    def describe(self, space: SpaceDescriptionRequest) -> IdentityPayload:
        tracker = _RichParameterTracker()
        bound = {binding.name: binding.snapshot for binding in space.bindings}
        try:
            # A value the space does not reach was never read, so leaving it unchecked here changes nothing it built;
            # which ones it may skip is checked after, against what it reached.
            output = _HYPSTER.instantiate_with_params(
                space.definition,
                values=space.values,
                tracker=tracker,
                on_unknown="ignore" if space.retirable else "raise",
                **bound,
                **space.resources,
            )
            if space.retirable:
                stated = flatten_values(space.values)
                unread = set(stated) - {parameter.path for parameter in tracker.parameters}
                if unread - space.retirable:
                    # Refused in hypster's own words: the same build, strict, the retirable ones it skipped dropped.
                    _HYPSTER.instantiate_with_params(
                        space.definition,
                        values={path: value for path, value in stated.items() if path not in unread & space.retirable},
                        **bound,
                        **space.resources,
                    )
        except TypeError as error:
            if not _is_engine_identity_refusal(error):
                raise
            raise IdentityUnavailableError(
                f"exact identity is unavailable: {error}"
            ) from error
        identity = identify_runtime(
            space.definition, output.value, resources=space.resources
        )
        return IdentityPayload(
            runtime=output.value,
            input_signature=_derive_input_signature(output.value),
            code_digest=identity.code_digest,
            configured_behavior_digest=identity.configured_behavior_digest,
            parameters=tuple(tracker.parameters),
        )

    def pause_of(self, run_result: Any) -> PauseOutcome | None:
        if not isinstance(run_result, _RUNNERS.RunResult) or not run_result.paused:
            return None
        pause = run_result.pause
        if pause is None:
            return None
        return PauseOutcome(
            node=pause.node_name,
            payload=pause.value,
            response_key=pause.response_key,
        )


def identify_runtime(
    space: Any, configured: Any, *, resources: Mapping[str, Any] | None = None
) -> RuntimeIdentity:
    """Preserve exact configured-runtime identity behind the adapter seam."""
    return _identify_runtime(
        space, configured, engine_payload=_engine_payload, resources=resources
    )


def instantiate_reached_parameters(
    space: Callable[..., Any],
    *,
    values: Json | None = None,
    bindings: tuple[ResolvedContentBinding, ...] = (),
    resources: Mapping[str, Any] | None = None,
) -> list[Json]:
    """Return raw reached-parameter events without requiring identity.

    Content bindings and resources ride in as keyword arguments exactly as
    ``describe()`` passes them — the engine sees one instantiation shape,
    never two.
    """
    tracker = _RichParameterTracker()
    _HYPSTER.instantiate_with_params(
        space,
        values=values,
        tracker=tracker,
        **{binding.name: binding.snapshot for binding in bindings},
        **(resources or {}),
    )
    return [parameter.as_json() for parameter in tracker.parameters]


def _engine_payload(
    value: Any,
    *,
    address: str,
    seen: set[int],
    context: _PayloadContext,
) -> Any:
    if type(value) is _HYPERGRAPH.Graph:
        graph_address = "bound-graph" if address == "bound" else address
        return _graph_payload(value, address=graph_address, context=context)
    if isinstance(value, _HYPERGRAPH.Graph):
        raise IdentityUnavailableError(
            "exact identity is unavailable for an unsupported Graph subclass: "
            f"{_type_name(type(value))}"
        )
    if isinstance(value, _HYPERGRAPH.HyperNode):
        node_address = "bound-node" if address == "bound" else address
        return _node_payload(value, address=node_address, context=context)
    return _UNHANDLED


def _graph_payload(
    graph: Any, *, address: str, context: _PayloadContext
) -> Any:
    return {
        "type": "hypergraph.Graph",
        "address": address,
        "structural_hash": graph.structural_hash,
        "strict_types": graph.strict_types,
        "selected": context.value(graph.selected, seen=set()),
        "entrypoints_config": context.value(graph.entrypoints_config, seen=set()),
        "required_inputs": context.value(graph.inputs.required, seen=set()),
        "optional_inputs": context.value(graph.inputs.optional, seen=set()),
        "outputs": context.value(graph.outputs, seen=set()),
        "controlled_by": context.value(graph.controlled_by, seen=set()),
        "bound": [
            [f"{address}.bound.{bound_address}", context.value(value, seen=set())]
            for bound_address, value in sorted(graph.inputs.bound.items())
        ],
        "nodes": [
            _node_payload(
                node,
                address=f"{address}.node.{node.name}",
                context=context,
            )
            for node in sorted(graph.iter_nodes(), key=lambda item: item.name)
        ],
    }


def _node_payload(
    node: Any, *, address: str, context: _PayloadContext
) -> Any:
    payload = {
        "address": address,
        "type": type(node).__qualname__,
        "name": node.name,
        "inputs": context.value(node.inputs, seen=set()),
        "outputs": context.value(node.outputs, seen=set()),
        "data_outputs": context.value(node.data_outputs, seen=set()),
        "cache": context.value(node.cache, seen=set()),
        "wait_for": context.value(node.wait_for, seen=set()),
        "is_async": node.is_async,
        "is_generator": node.is_generator,
        "is_gate": node.is_gate,
        "is_interrupt": node.is_interrupt,
    }
    if type(node) in (_HYPERGRAPH.FunctionNode, _HYPERGRAPH.InterruptNode):
        payload["func"] = context.value(node.func, seen=set())
    elif type(node) is _HYPERGRAPH.GraphNode:
        map_execution_config, complete_on_stop = _graph_node_execution_surface(node)
        payload.update(
            {
                "local_inputs": context.value(node.local_inputs, seen=set()),
                "local_outputs": context.value(node.local_outputs, seen=set()),
                "map_execution_config": context.value(
                    map_execution_config, seen=set()
                ),
                "complete_on_stop": complete_on_stop,
                # The node's own runner is how it runs, never what it is (ADR
                # 0009, 2026-07-13 addendum): the same graph on a runner of its
                # own is the same configured thing, and a runner's live loop
                # and locks are no record's to hold.
                "graph": _graph_payload(
                    node.graph, address=address, context=context
                ),
            }
        )
    elif type(node) in (_HYPERGRAPH.RouteNode, _HYPERGRAPH.IfElseNode):
        payload.update(
            {
                "func": context.value(node.func, seen=set()),
                "targets": context.value(node.targets, seen=set()),
                "default_open": node.default_open,
            }
        )
        if type(node) is _HYPERGRAPH.RouteNode:
            payload.update(
                {
                    "fallback": context.value(node.fallback, seen=set()),
                    "multi_target": node.multi_target,
                }
            )
        else:
            payload.update(
                {
                    "when_true": context.value(node.when_true, seen=set()),
                    "when_false": context.value(node.when_false, seen=set()),
                }
            )
    elif isinstance(node, _HYPERGRAPH.GateNode):
        raise IdentityUnavailableError(
            "exact identity is unavailable for unsupported GateNode subclass "
            f"{_type_name(type(node))}"
        )
    else:
        raise IdentityUnavailableError(
            "exact identity is unavailable for unsupported HyperNode subclass "
            f"{_type_name(type(node))}"
        )
    return payload


def _graph_node_execution_surface(node: Any) -> tuple[Any, bool]:
    required = ("map_execution_config", "complete_on_stop")
    missing = [attribute for attribute in required if not hasattr(node, attribute)]
    if missing:
        raise IdentityUnavailableError(
            "exact identity requires Hypergraph GraphNode public surface: "
            + ", ".join(missing)
        )
    return node.map_execution_config, node.complete_on_stop


def _derive_input_signature(runnable: Any) -> dict[str, str]:
    """A graph's inputs, or what a runtime declares as its ``input_signature``;
    a runtime that declares none takes its engine's own inputs (an agent its
    question), which sp does not name (ADR 0021)."""
    if isinstance(runnable, _HYPERGRAPH.Graph):
        return _graph_input_signature(runnable)
    if not hasattr(runnable, "input_signature"):
        return {}
    declared = getattr(runnable, "input_signature", None)
    if not isinstance(declared, dict) or not all(
        isinstance(name, str) and isinstance(type_name, str)
        for name, type_name in declared.items()
    ):
        raise TypeError(
            f"{type(runnable).__name__} must expose an input_signature mapping"
        )
    return dict(declared)


def _graph_input_signature(graph: Any) -> dict[str, str]:
    signature: dict[str, str] = {}
    for input_name in (*graph.inputs.required, *graph.inputs.optional):
        if input_name in graph.inputs.bound:
            continue
        type_names: list[str] = []
        for node in graph.nodes.values():
            if input_name not in node.inputs:
                continue
            annotation = node.get_input_type(input_name)
            if annotation is None:
                continue
            if _is_mapped_input(node, input_name):
                annotation = list[annotation]
            formatted = _format_type(annotation)
            if formatted not in type_names:
                type_names.append(formatted)
        signature[input_name] = " | ".join(type_names) if type_names else "Any"
    return signature


def _is_mapped_input(node: Any, input_name: str) -> bool:
    config = getattr(node, "map_config", None)
    if config is None:
        return False
    mapped = config[0] if isinstance(config, tuple) else config
    return input_name in (mapped or ())


def _format_type(annotation: Any) -> str:
    if get_origin(annotation) is Annotated:
        return _format_type(get_args(annotation)[0])
    origin = get_origin(annotation)
    if origin in (types.UnionType, Union):
        return " | ".join(_format_type(item) for item in get_args(annotation))
    if origin is not None:
        origin_name = getattr(origin, "__name__", str(origin).replace("typing.", ""))
        arguments = get_args(annotation)
        if not arguments:
            return origin_name
        return f"{origin_name}[{', '.join(_format_type(item) for item in arguments)}]"
    return getattr(annotation, "__name__", str(annotation).replace("typing.", ""))


def _is_engine_identity_refusal(error: TypeError) -> bool:
    if not str(error).startswith("Cannot deterministically fingerprint"):
        return False
    traceback = error.__traceback__
    while traceback is not None:
        frame = traceback.tb_frame
        if (
            frame.f_globals.get("__name__") == "hypergraph._utils"
            and frame.f_code.co_name == "_canonicalize"
        ):
            return True
        traceback = traceback.tb_next
    return False
