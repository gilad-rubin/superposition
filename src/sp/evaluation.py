"""Effective resolution parameters, and frozen evaluations grouped by them."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from sp.identity import (
    IdentityUnavailableError,
    fingerprint_effective_configuration,
)
from sp.records import (
    EffectiveConfigurationKey,
    Evaluation,
    EvaluationGroup,
    Manifest,
    ReachedParameter,
    ResolvedRecord,
)


class EvaluationDependencyError(RuntimeError):
    """A frozen evaluation does not carry the dependencies it is read by."""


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
