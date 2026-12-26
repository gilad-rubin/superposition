"""T22 contract witnesses for the one engine adapter seam."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from typing import Any, get_args

import pytest
from hypergraph import Graph
from hypergraph.runners import RunResult
from hypergraph.runners._shared.results import PauseInfo, RunStatus
from opentelemetry.sdk.trace import TracerProvider

from sp import engine
from sp.api import _instrumented_runtime
from sp.engine import HypergraphAdapter, PauseOutcome
from sp.mint import SpaceDescriptionRequest
from sp.records import ParameterKind


def test_pause_result_becomes_plain_sp_data() -> None:
    result = RunResult(
        values={"question": "is this safe?"},
        status=RunStatus.PAUSED,
        pause=PauseInfo(
            node_name="review",
            value={"question": "is this safe?"},
            response_key="approved",
        ),
    )

    assert HypergraphAdapter().pause_of(result) == PauseOutcome(
        node="review",
        payload={"question": "is this safe?"},
        response_key="approved",
    )


def test_application_graph_subclass_is_still_instrumented() -> None:
    class ApplicationGraph(Graph):
        pass

    runtime = ApplicationGraph([], name="application-graph")
    bridge = type("Bridge", (), {"tracer_provider": TracerProvider()})()

    instrumented = _instrumented_runtime(
        runtime, bridge=bridge, resolution_id="sp://manifest/subclass"
    )

    assert len(instrumented.default_event_processors) == 2


def test_authority_surface_imports_and_runs_when_engines_are_blocked() -> None:
    script = textwrap.dedent(
        """
        import importlib.abc
        import sys

        class BlockEngines(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.split(".", 1)[0] in {"hypergraph", "hypster"}:
                    raise ModuleNotFoundError(
                        f"blocked engine import: {fullname}", name=fullname
                    )
                return None

        sys.meta_path.insert(0, BlockEngines())

        import sp
        from sp.local import sandbox
        from sp.api import _instrumented_runtime

        assert "sp.engine" not in sys.modules
        SilentBridge = type("SilentBridge", (), {"tracer_provider": object()})
        silent_runtime = object()
        assert _instrumented_runtime(
            silent_runtime,
            bridge=SilentBridge(),
            resolution_id="sp://manifest/silent",
        ) is silent_runtime
        assert "sp.engine" not in sys.modules

        with sandbox(operator="maya") as world:
            gate = world.login()
            scope = gate.scopes.create(
                parent=sp.ROOT, path="ops", reason="no-engine witness"
            )
            assert scope in gate.scopes.list()
            assert gate.decisions.list() == []
            assert gate.query(sp.RecordFilter()).count >= 1
            assert gate.verify_chain().valid

            def live_space(hp):
                return object()

            try:
                gate.runnables.register("needs-engine", space=live_space)
            except RuntimeError as error:
                message = str(error)
                assert "HypergraphAdapter" in message
                assert "hypergraph" in message and "hypster" in message
            else:
                raise AssertionError("live-space registration must refuse")

        EngineRuntime = type("EngineRuntime", (), {"__module__": "hypergraph.fake"})
        EngineRuntime.with_processors = lambda self, *processors: self
        Bridge = type("Bridge", (), {"tracer_provider": object()})
        try:
            _instrumented_runtime(
                EngineRuntime(),
                bridge=Bridge(),
                resolution_id="sp://manifest/x",
            )
        except RuntimeError as error:
            assert "HypergraphAdapter" in str(error)
        else:
            raise AssertionError("instrumentation must refuse without its adapter")
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_a_known_parameter_kind_is_recorded_unchanged() -> None:
    """The positive control for the refusal below: the vocabulary passes."""
    tracker = engine._RichParameterTracker()
    for kind in get_args(ParameterKind):
        tracker.record_parameter(
            path=kind,
            name=kind,
            kind=kind,
            default_value=None,
            selected_value=None,
        )

    assert [event.kind for event in tracker.parameters] == list(
        get_args(ParameterKind)
    )


def test_an_unknown_parameter_kind_is_refused_at_the_engine_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sp names the parameter-kind vocabulary; an engine cannot widen it.

    A kind sp has never heard of has no honest record and no honest control,
    so it is refused where it enters — before it can reach a Resolution or a
    Studio form that would have to guess what to render.
    """

    class InventedKindEngine:
        """A stand-in engine emitting one parameter of an invented kind."""

        @staticmethod
        def instantiate_with_params(
            definition: Any,
            *,
            values: Any = None,
            tracker: Any = None,
            **bindings: Any,
        ) -> Any:
            tracker.record_parameter(
                path="splitter",
                name="splitter",
                kind="whatever",
                default_value="words",
                selected_value="words",
            )
            raise AssertionError("unreachable: the seam must refuse first")

    monkeypatch.setattr(engine, "_HYPSTER", InventedKindEngine)

    with pytest.raises(ValueError) as refusal:
        HypergraphAdapter().describe(
            SpaceDescriptionRequest(
                definition=lambda hp: None, values=None, bindings=()
            )
        )

    message = str(refusal.value)
    assert message.startswith("unknown parameter kind 'whatever';")
    assert "sp's ParameterKind vocabulary is" in message
    for kind in get_args(ParameterKind):
        assert kind in message, f"the refusal hides {kind!r} from the reader"
