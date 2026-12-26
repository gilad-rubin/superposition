"""Frozen evaluation comparison over effective resolution parameters."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from sp.identity import (
    IdentityUnavailableError,
    fingerprint_effective_configuration,
)
from sp.records import (
    CaseMovement,
    EffectiveConfigurationKey,
    Evaluation,
    EvaluationComparison,
    EvaluationGroup,
    Manifest,
    ParameterChange,
    ReachedParameter,
    ResolvedRecord,
)


class EvaluationDependencyError(RuntimeError):
    """Two frozen evaluations do not share the dependencies needed to compare."""


class ComparisonRefusal(RuntimeError):
    """A target comparison changed other than exactly one semantic leaf."""

    def __init__(self, changes: list[ParameterChange]) -> None:
        self.changes = changes
        rendered = ", ".join(
            f"{change.path}: {change.before!r} -> {change.after!r}"
            for change in changes
        )
        super().__init__(
            "comparison requires exactly one effective target change; "
            f"observed {len(changes)}: {rendered or 'none'}"
        )


def effective_configuration_key(resolution: Manifest) -> EffectiveConfigurationKey:
    """Extract the sole production key for effective configuration equality."""
    code_materials = [
        material for material in resolution.materials if material.name == "code"
    ]
    if len(code_materials) != 1:
        raise IdentityUnavailableError(
            f"resolution {resolution.id} has no exact code identity"
        )
    code_digest = _state_sha256(resolution, "code_digest", "code digest")
    if code_materials[0].digest != code_digest:
        raise IdentityUnavailableError(
            f"resolution {resolution.id} code material does not match state code digest"
        )
    behavior_digest = _state_sha256(
        resolution, "configured_behavior_digest", "configured behavior digest"
    )
    stored_fingerprint = _state_sha256(
        resolution, "effective_fingerprint", "effective fingerprint"
    )
    reached = tuple(
        ReachedParameter(path=parameter.path, selected=parameter.selected)
        for parameter in sorted(resolution.parameters, key=lambda item: item.path)
    )
    recomputed = fingerprint_effective_configuration(
        behavior_digest,
        [(item.path, item.selected) for item in reached],
        [
            (binding.name, binding.instance_version)
            for binding in resolution.bindings
        ],
    )
    if stored_fingerprint != recomputed:
        raise IdentityUnavailableError(
            f"resolution {resolution.id} effective fingerprint does not match "
            "configured behavior and reached values"
        )
    return EffectiveConfigurationKey(effective_fingerprint=recomputed, reached=reached)


def effective_configuration(resolution: Manifest) -> dict[str, Any]:
    """Compatibility view over the one effective-configuration key extractor."""
    key = effective_configuration_key(resolution)
    return {item.path: item.selected for item in key.reached}


def _state_sha256(resolution: Manifest, field: str, label: str) -> str:
    value = resolution.state.get(field)
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise IdentityUnavailableError(
            f"resolution {resolution.id} has no valid {label}"
        )
    return value


def group_evaluations(
    evaluations: Iterable[Evaluation],
    *,
    resolve: Callable[[str], ResolvedRecord],
) -> list[EvaluationGroup]:
    """Group ordered evaluations by behavior while retaining exact resolution ids."""
    grouped: dict[str, tuple[set[str], list[str]]] = {}
    for evaluation in evaluations:
        resolution = resolve(evaluation.target_resolution)
        if resolution.role != "resolution":
            raise EvaluationDependencyError(
                f"evaluation target pin is not a resolution: {resolution.id}"
            )
        key = effective_configuration_key(resolution)
        resolution_ids, trace_ids = grouped.setdefault(
            key.effective_fingerprint, (set(), [])
        )
        resolution_ids.add(resolution.id)
        trace_ids.append(evaluation.trace_id)
    return [
        EvaluationGroup(
            effective_fingerprint=fingerprint,
            resolution_ids=sorted(resolution_ids),
            trace_ids=trace_ids,
        )
        for fingerprint, (resolution_ids, trace_ids) in grouped.items()
    ]


def compare_evaluations(
    baseline: Evaluation,
    candidate: Evaluation,
    *,
    resolve: Callable[[str], ResolvedRecord],
    metric: str,
) -> EvaluationComparison:
    if baseline.test_set_version != candidate.test_set_version:
        raise EvaluationDependencyError(
            "evaluation test-set version pins differ: "
            f"{baseline.test_set_version} != {candidate.test_set_version}"
        )
    if baseline.judge_resolution != candidate.judge_resolution:
        raise EvaluationDependencyError(
            "evaluation judge resolution pins differ: "
            f"{baseline.judge_resolution} != {candidate.judge_resolution}"
        )
    if metric not in baseline.metrics or metric not in candidate.metrics:
        raise EvaluationDependencyError(f"selected metric is not declared by both evaluations: {metric!r}")
    baseline_ids = [case.golden_id for case in baseline.cases]
    candidate_ids = [case.golden_id for case in candidate.cases]
    if baseline_ids != candidate_ids:
        raise EvaluationDependencyError(
            f"evaluation golden ids differ: {baseline_ids!r} != {candidate_ids!r}"
        )
    baseline_resolution = resolve(baseline.target_resolution)
    candidate_resolution = resolve(candidate.target_resolution)
    if (
        baseline_resolution.role != "resolution"
        or candidate_resolution.role != "resolution"
    ):
        raise EvaluationDependencyError("an evaluation target pin is not a resolution")
    before_key = effective_configuration_key(baseline_resolution)
    after_key = effective_configuration_key(candidate_resolution)
    before = {item.path: item.selected for item in before_key.reached}
    after = {item.path: item.selected for item in after_key.reached}
    paths = sorted(set(before) | set(after))
    changes = [
        ParameterChange(path=path, before=before.get(path), after=after.get(path))
        for path in paths
        if before.get(path) != after.get(path)
    ]
    if len(changes) != 1:
        raise ComparisonRefusal(changes)
    movements: list[CaseMovement] = []
    for baseline_case, candidate_case in zip(
        baseline.cases, candidate.cases, strict=True
    ):
        before_cell = next(cell for cell in baseline_case.metrics if cell.metric == metric)
        after_cell = next(cell for cell in candidate_case.metrics if cell.metric == metric)
        if not before_cell.passed and after_cell.passed:
            movement = "improved"
        elif before_cell.passed and not after_cell.passed:
            movement = "regressed"
        else:
            movement = "unchanged"
        movements.append(
            CaseMovement(
                golden_id=baseline_case.golden_id,
                before=before_cell.passed,
                after=after_cell.passed,
                movement=movement,
                metric=metric,
            )
        )
    return EvaluationComparison(
        baseline_trace_id=baseline.trace_id,
        candidate_trace_id=candidate.trace_id,
        changed_parameter=changes[0],
        cases=movements,
        configuration_groups=group_evaluations([baseline, candidate], resolve=resolve),
    )
