from __future__ import annotations

import ast
import copy
import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from projects.handbook_demo import handbook_agent_space
from sp import ComparisonRefusal, EvaluationDependencyError, PhoenixBridge, Trace
from tests.test_slice4 import World, memory_golden_handbook_world, memory_world
from sp.local import InMemoryBridge, RecordedBridge

__all__ = ["memory_golden_handbook_world", "memory_world"]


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


def test_slice4_in_memory_verdict_preserves_actor_and_trace_subject() -> None:
    bridge = InMemoryBridge(
        project_name="verdict-counterpart",
        principal_user_id="phoenix-user-dan",
    )
    with bridge.stamp(
        "handbook-agent.run",
        resolution="sp://manifest/" + "1" * 64,
        content=["sp://manifest/" + "2" * 64, "sp://manifest/" + "3" * 64],
        inputs={"question": "What price?"},
    ) as root:
        with bridge.stamp(
            "handbook-agent.result",
            resolution="sp://manifest/" + "1" * 64,
            content=["sp://manifest/" + "2" * 64, "sp://manifest/" + "3" * 64],
            inputs={"question": "What price?"},
        ) as result:
            result.set_attribute("output.value", "No price")
        trace_id = format(root.get_span_context().trace_id, "032x")

    verdict = bridge.file_verdict(
        trace_id=trace_id,
        actor_id="sp://actor/dan",
        expected_user_id="phoenix-user-dan",
        correct=False,
        unsafe_omission=True,
        note="price omitted",
    )

    assert verdict.trace_id == trace_id
    assert verdict.actor == "sp://actor/dan"
    assert verdict.external_user_id == "phoenix-user-dan"
    with pytest.raises(ValueError, match="principal"):
        bridge.file_verdict(
            trace_id=trace_id,
            actor_id="sp://actor/dan",
            expected_user_id="another-user",
            correct=False,
            unsafe_omission=True,
            note="spoofed",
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


def test_slice4_public_comparison_uses_recorded_evaluation_dependencies(
    recorded_bridge: tuple[RecordedBridge, dict[str, object]],
    memory_world: World,
) -> None:
    bridge, payload = recorded_bridge
    captured = bridge.evaluation(str(payload["evaluation"]["trace_id"]))  # type: ignore[index]
    runnable = memory_world.operator.runnable(
        "handbook-agent", space=handbook_agent_space
    )
    # Every candidate is configured over the SAME bound corpus, so the one
    # changed parameter the comparison reports is genuinely the only change.
    kb = memory_world.operator.instances.select("knowledge-base/handbook-kb")
    baseline_resolution = runnable.configure(
        values={"index": "default", "use_citations": False, "retrieval_limit": 1},
        uses={"kb": kb},
    ).resolution
    candidate_resolution = runnable.configure(
        values={"index": "alternate", "use_citations": False, "retrieval_limit": 1},
        uses={"kb": kb},
    ).resolution
    confounded_resolution = runnable.configure(
        values={"index": "alternate", "use_citations": True, "retrieval_limit": 1},
        uses={"kb": kb},
    ).resolution

    baseline_case = captured.cases[0].model_copy(
        update={"target_resolution": baseline_resolution.id, "metrics": [captured.cases[0].metrics[0].model_copy(update={"passed": False})]}
    )
    candidate_case = captured.cases[0].model_copy(
        update={"target_resolution": candidate_resolution.id}
    )
    baseline = captured.model_copy(
        update={
            "trace_id": "recorded-baseline",
            "target_resolution": baseline_resolution.id,
            "cases": [baseline_case],
                "aggregates": [bridge.evaluation_aggregate([baseline_case])],
        }
    )
    candidate = captured.model_copy(
        update={
            "trace_id": "recorded-candidate",
            "target_resolution": candidate_resolution.id,
            "cases": [candidate_case],
                "aggregates": [bridge.evaluation_aggregate([candidate_case])],
        }
    )

    comparison = memory_world.operator.compare_evaluations(baseline, candidate, metric="correctness")

    assert comparison.changed_parameter.model_dump() == {
        "path": "index",
        "before": "default",
        "after": "alternate",
    }
    assert [case.model_dump() for case in comparison.cases] == [
        {
            "golden_id": baseline_case.golden_id,
            "before": False,
            "after": True,
            "movement": "improved",
            "metric": "correctness",
        }
    ]

    confounded_case = candidate_case.model_copy(
        update={"target_resolution": confounded_resolution.id}
    )
    confounded = candidate.model_copy(
        update={
            "target_resolution": confounded_resolution.id,
            "cases": [confounded_case],
        }
    )
    with pytest.raises(ComparisonRefusal) as refusal:
        memory_world.operator.compare_evaluations(baseline, confounded, metric="correctness")
    assert [change.model_dump() for change in refusal.value.changes] == [
        {"path": "index", "before": "default", "after": "alternate"},
        {"path": "use_citations", "before": False, "after": True},
    ]

    different_test_set = candidate.model_copy(
        update={"test_set_version": "sp://manifest/" + "a" * 64}
    )
    with pytest.raises(EvaluationDependencyError, match="test-set version pins differ"):
        memory_world.operator.compare_evaluations(baseline, different_test_set, metric="correctness")

    different_judge = candidate.model_copy(
        update={"judge_resolution": "sp://manifest/" + "b" * 64}
    )
    with pytest.raises(EvaluationDependencyError, match="judge resolution pins differ"):
        memory_world.operator.compare_evaluations(baseline, different_judge, metric="correctness")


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
