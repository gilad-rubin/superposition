from __future__ import annotations

import ast
import copy
import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from sp import PhoenixBridge, Trace
from sp.local import InMemoryBridge, RecordedBridge


RECORDING = Path(__file__).with_name("recordings") / "handbook-traces.json"


@pytest.fixture
def recorded_bridge() -> tuple[RecordedBridge, dict[str, object]]:
    payload = json.loads(RECORDING.read_text(encoding="utf-8"))
    provenance = payload["provenance"]
    assert isinstance(provenance, dict)
    assert date.fromisoformat(str(provenance["captured_at"]))
    assert {
        key: value for key, value in provenance.items() if key != "captured_at"
    } == {
        "captured_from": "real local arize-phoenix",
        "project": "superposition-recording-capture",
        "regenerate": (
            "uv run python "
            "tests/recordings/regenerate.py"
        ),
    }
    traces = [
        Trace.model_validate(payload[name])
        for name in ("answer", "evaluation_answer", "evaluation")
    ]
    return RecordedBridge(traces, project_name="handbook-recording"), payload


def test_test_bridges_are_independent_public_contract_duck_types() -> None:
    memory = InMemoryBridge(project_name="independent-memory")
    recorded = RecordedBridge([], project_name="independent-recording")

    assert not isinstance(memory, PhoenixBridge)
    assert not isinstance(recorded, PhoenixBridge)
    for bridge in (memory, recorded):
        assert not {"_provider", "_tracer", "_api_key"} & vars(bridge).keys()


def test_slice4_recorded_answer_keeps_exact_golden_subject(
    recorded_bridge: tuple[RecordedBridge, dict[str, object]],
) -> None:
    bridge, payload = recorded_bridge
    trace_id = str(payload["answer"]["trace_id"])  # type: ignore[index]
    answer = bridge.answer_trace(trace_id)
    golden = {
        "source_trace_id": answer.trace_id,
        "question": answer.question,
        "observed_answer": answer.answer,
        "expected_answer": "Service credit 5 USD/seat by EOD.",
        "answer_resolution": answer.resolution,
        "answer_content": answer.content,
    }
    digest = hashlib.sha256(
        json.dumps(
            golden,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()

    assert answer.question == "What service credit amount is specified?"
    assert answer.answer == "Service credit 5 USD/seat by EOD."
    assert len(answer.content) == 2
    assert len(digest) == 64
    changed = {**golden, "expected_answer": "a different correction"}
    assert (
        hashlib.sha256(
            json.dumps(changed, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        != digest
    )


def test_slice4_recorded_evaluation_fold_refuses_inconsistent_pins(
    recorded_bridge: tuple[RecordedBridge, dict[str, object]],
) -> None:
    bridge, payload = recorded_bridge
    trace_id = str(payload["evaluation"]["trace_id"])  # type: ignore[index]
    evaluation = bridge.evaluation(trace_id)
    trace = bridge.wait_for_trace(trace_id=trace_id, timeout=3)
    root = next(span for span in trace.spans if span.parent_id is None)
    result = next(
        span for span in trace.spans if "sp.evaluation.cases" in span.attributes
    )

    assert evaluation.trace_id == trace_id
    assert evaluation.target_resolution == root.attributes["sp.resolution"]
    assert evaluation.test_set_version == root.attributes["sp.content"][0]
    assert evaluation.judge_resolution == root.attributes["sp.judge-resolution"]
    assert [case.model_dump(mode="json") for case in evaluation.cases] == json.loads(
        result.attributes["sp.evaluation.cases"]
    )
    assert evaluation.cases[0].model_dump() == {
        "golden_id": evaluation.aggregates[0].case_ids[0],
        "question": "What service credit amount is specified?",
        "expected_answer": "Service credit 5 USD/seat by EOD.",
        "actual_answer": "Service credit 5 USD/seat by EOD.",
        "metrics": [{"metric": "correctness", "passed": True, "explanation": "actual answer exactly equals the expected answer"}],
        "answer_trace_id": payload["evaluation_answer"]["trace_id"],  # type: ignore[index]
        "target_resolution": evaluation.target_resolution,
        "answer_content": evaluation.cases[0].answer_content,
        "population": "curated",
    }
    assert evaluation.aggregates[0].model_dump() == {
        "metric": "correctness",
        "passed": 1,
        "total": 1,
        "pass_rate": 1.0,
        "case_ids": [evaluation.cases[0].golden_id],
    }
    assert evaluation.cases[0].golden_id.startswith("sp://golden/")
    assert (
        evaluation.cases[0].answer_trace_id
        == payload["evaluation_answer"][  # type: ignore[index]
            "trace_id"
        ]
    )

    corrupted = copy.deepcopy(bridge.wait_for_trace(trace_id=trace_id, timeout=3))
    corrupted.spans[1].attributes["sp.resolution"] = "sp://manifest/" + "9" * 64
    refusing = RecordedBridge([corrupted], project_name="corrupted-recording")
    with pytest.raises(ValueError, match="inconsistent target pins"):
        refusing.evaluation(trace_id)

    mismatched_aggregate = copy.deepcopy(bridge.wait_for_trace(trace_id=trace_id, timeout=3))
    result_span = next(
        span
        for span in mismatched_aggregate.spans
        if "sp.evaluation.aggregate" in span.attributes
    )
    frozen_cases = result_span.attributes["sp.evaluation.cases"]
    result_span.attributes["sp.evaluation.aggregate"] = json.dumps(
        [{
            "metric": "correctness",
            "passed": 0,
            "total": 1,
            "pass_rate": 0.0,
            "case_ids": [evaluation.cases[0].golden_id],
        }],
        sort_keys=True,
    )
    assert result_span.attributes["sp.evaluation.cases"] == frozen_cases
    refusing = RecordedBridge(
        [mismatched_aggregate], project_name="mismatched-aggregate-recording"
    )
    with pytest.raises(ValueError, match="aggregate does not match frozen cases"):
        refusing.evaluation(trace_id)


def test_slice5_recorded_release_evidence_matches_answer_exactly(
    recorded_bridge: tuple[RecordedBridge, dict[str, object]],
) -> None:
    bridge, payload = recorded_bridge
    evaluation = bridge.evaluation(str(payload["evaluation"]["trace_id"]))  # type: ignore[index]
    case = evaluation.cases[0]
    answer = bridge.answer_trace(case.answer_trace_id)

    assert answer.resolution == evaluation.target_resolution == case.target_resolution
    assert answer.content == case.answer_content
    assert answer.question == case.question
    assert answer.answer == case.actual_answer
    assert PhoenixBridge.evaluation_aggregates(evaluation.cases, metrics=evaluation.metrics) == evaluation.aggregates


def test_in_memory_export_counterpart_round_trips_resolution_and_span_shape() -> None:
    bridge = InMemoryBridge(project_name="export-counterpart")
    resolution = "sp://manifest/" + "a" * 64
    with bridge.stamp(
        "demo.run",
        resolution=resolution,
        content=[],
        inputs={"query": "price"},
    ) as root:
        with bridge.stamp(
            "demo.result",
            resolution=resolution,
            content=[],
            inputs={"query": "price"},
        ) as result:
            result.set_attribute("output.value", "5 USD/seat")
        trace_id = format(root.get_span_context().trace_id, "032x")

    assert [trace.trace_id for trace in bridge.traces(resolution)] == [trace_id]
    trace = bridge.wait_for_trace(trace_id=trace_id, timeout=3)
    assert {span.name for span in trace.spans} == {"demo.run", "demo.result"}
    assert all(span.attributes["sp.resolution"] == resolution for span in trace.spans)


def test_phoenix_recording_regenerator_is_local_and_containerless() -> None:
    source = RECORDING.with_name("regenerate.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }

    assert 'with_name("phoenix")' in source
    assert '"serve"' in source
    assert "PHOENIX_WORKING_DIR" in source
    assert "docker" not in source.lower()
    assert {"ask", "evaluate"} <= calls
    assert "stamp" not in calls
    assert "EvaluationCase" not in source
