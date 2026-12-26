from __future__ import annotations

from typing import Any

import pytest

import sp
from sp.records import (
    APPLICATION_PAYLOADS,
    PENDING_PAYLOADS,
    PendingWorkItem,
    pending_view,
)


def _resolution_draft() -> dict[str, Any]:
    return {
        "runnable": "routing",
        "code_digest": "1" * 64,
        "configured_behavior_digest": "2" * 64,
        "effective_fingerprint": "3" * 64,
        "submitted": {"threshold": 0},
        "chosen": {"threshold": 0},
        "defaulted": {},
        "branches": ["safe"],
        "parameters": [],
    }


PROPOSALS: dict[str, tuple[type[object], dict[str, Any]]] = {
    "instances.create": (
        sp.InstanceCreationProposal,
        {
            "name": "desk-kb",
            "kind": "knowledge-base",
            "resolution": _resolution_draft(),
            "target_manifest": "sp://manifest/instance-v1",
        },
    ),
    "instances.publish": (
        sp.InstancePublicationProposal,
        {
            "kind": "instruction",
            "instance": "financial-review",
            "content_ref": "sha256:" + "4" * 64,
            "from_version": "sp://manifest/instruction-v1",
            "target_manifest": "sp://manifest/instruction-v2",
        },
    ),
    "layers.promote": (
        sp.PromotionProposal,
        {
            "kind": "layer",
            "space": "routing",
            "field": "threshold",
            "value": 0,
            "lower": {
                "instance": "desk-config",
                "from_version": "sp://manifest/lower-v1",
                "to_version": "sp://manifest/lower-v2",
            },
            "upper": {
                "instance": "workspace-config",
                "from_version": "sp://manifest/upper-v1",
                "to_version": "sp://manifest/upper-v2",
            },
            "options": ["promote", "keep"],
        },
    ),
    "edges.upgrade": (
        sp.UpgradeProposal,
        {
            "kind": "knowledge-base",
            "instance": "desk-kb",
            "edge": "sp://edge/pin",
            "pinning_scope": "sp://scope/desk",
            "from_version": "sp://manifest/kb-v1",
            "to_version": "sp://manifest/kb-v2",
            "diff": {"top_k": {"from": 3, "to": 5}},
            "options": ["upgrade", "keep"],
        },
    ),
    "deployments.set-live": (
        sp.SetLiveProposal,
        {
            "current_release": None,
            "proposed_release": "sp://manifest/release-v1",
            "evidence": ["trace-eval-1", "trace-eval-2"],
        },
    ),
    "test-sets.admit-golden": (
        sp.GoldenAdmissionProposal,
        {
            "instance": "routing-goldens",
            "golden": {"id": "sp://golden/1", "expected_answer": "Escalate"},
            "options": ["approve", "retire"],
            "current_instance_version": "sp://manifest/test-set-v1",
            "proposed_content_digest": "4" * 64,
        },
    ),
    "test-sets.retire-golden": (
        sp.GoldenRetirementProposal,
        {
            "instance": "routing-goldens",
            "golden_id": "sp://golden/1",
        },
    ),
    "instances.upload": (
        sp.UploadProposal,
        {
            "instance": "desk-kb",
            "upload": "upload-1",
            "existing_document": "document-1",
            "current_instance_version": "sp://manifest/kb-v1",
            "options": ["replace", "keep-both", "archive-old"],
            "option_targets": {
                "replace": "sp://manifest/kb-v2-replace",
                "keep-both": "sp://manifest/kb-v2-keep",
                "archive-old": "sp://manifest/kb-v2-archive",
            },
            "option_indexes": {
                "replace": {
                    "prepared_id": "prepared-replace",
                    "storage_ref": "indexes/replace.json",
                    "vector_count": 8,
                    "dimensions": 64,
                },
                "keep-both": {
                    "prepared_id": "prepared-keep",
                    "storage_ref": "indexes/keep.json",
                    "vector_count": 12,
                    "dimensions": 64,
                },
                "archive-old": {
                    "prepared_id": "prepared-archive",
                    "storage_ref": "indexes/archive.json",
                    "vector_count": 8,
                    "dimensions": 64,
                },
            },
            "run": {
                "trace_id": "trace-upload-1",
                "resolution": "sp://manifest/upload-resolution",
            },
        },
    ),
    "questions.decide": (
        sp.QuestionProposal,
        {
            "about": "uploads/u-041",
            "prompt": "What should happen to this duplicate?",
            "options": ["replace", "keep-both"],
            "answer_name": "duplicate_decision",
            "provenance": "sha256:question-v1",
        },
    ),
    "runs.interrupt": (
        sp.InterruptProposal,
        {
            "kind": "question",
            "prompt": "Which queue owns this case?",
            "options": ["handbook", "billing", "operations"],
            "payload": {"case": "case-42"},
            "response_key": "queue",
            "source": {
                "resolution": None,
                "trace": "trace-routing",
                "node": "route_case",
            },
            "resume": {
                "target": "sp://runnable/route-case",
                "values": {},
                "inputs": {},
                "seeds": {},
                "response_key": "queue",
            },
        },
    ),
}


COMMON_RECEIPT = {
    "from_manifest": "sp://manifest/from",
    "to_manifest": "sp://manifest/to",
    "applied_by": "sp://actor/maya",
}

APPLICATIONS: dict[str, tuple[type[object], dict[str, Any]]] = {
    act: (sp.TransitionReceipt, COMMON_RECEIPT)
    for act in (
        "instances.create",
        "instances.publish",
        "layers.promote",
        "edges.upgrade",
        "deployments.set-live",
        "test-sets.admit-golden",
        "test-sets.retire-golden",
        "tags.move",
    )
}
APPLICATIONS["instances.upload"] = (
    sp.UploadReceipt,
    {
        **COMMON_RECEIPT,
        "instance_version": "sp://manifest/to",
        "upload": "upload-1",
    },
)
APPLICATIONS["manifests.recall"] = (
    sp.RecallReceipt,
    {"recalled_manifest": "sp://manifest/recalled"},
)
APPLICATIONS["questions.decide"] = (
    sp.QuestionReceipt,
    {"option": "replace", "answer": {"selected": "replace"}},
)
APPLICATIONS["runs.interrupt"] = (
    sp.InterruptReceipt,
    {"option": "handbook", "answer": {"selected": ["handbook"]}},
)


def _decision_payload(act: str, proposal: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"sp://decision/{act}",
        "act": act,
        "subject": "subject",
        "proposal": proposal,
        "status": "pending",
        "proposed_by": "sp://actor/maya",
        "proposed_by_kind": "human",
        "reason": "type the boundary",
        "created_at": "2026-07-12T00:00:00+00:00",
    }


@pytest.mark.parametrize(("act", "entry"), PROPOSALS.items())
def test_known_decision_proposal_is_typed_and_wire_identical(
    act: str, entry: tuple[type[object], dict[str, Any]]
) -> None:
    expected_type, raw = entry

    decision = sp.Decision.model_validate(_decision_payload(act, raw))

    assert isinstance(decision.proposal, expected_type)
    assert decision.model_dump(mode="json")["proposal"] == raw


def test_registry_covers_exactly_every_act_that_can_park() -> None:
    assert set(PENDING_PAYLOADS) == set(PROPOSALS)


@pytest.mark.parametrize(("act", "entry"), APPLICATIONS.items())
def test_known_decision_application_is_a_typed_wire_identical_receipt(
    act: str, entry: tuple[type[object], dict[str, Any]]
) -> None:
    expected_type, raw = entry
    payload = _decision_payload(
        act,
        PROPOSALS.get(act, (object, {"observed": act}))[1],
    )
    payload["status"] = "resolved"
    payload["application"] = raw

    decision = sp.Decision.model_validate(payload)

    assert isinstance(decision.application, expected_type)
    assert decision.model_dump(mode="json")["application"] == raw


def test_application_registry_covers_every_application_writer() -> None:
    assert set(APPLICATION_PAYLOADS) == set(APPLICATIONS)


def test_unknown_decision_kind_stays_raw_and_pending_projection_never_crashes() -> None:
    raw = {"future": {"shape": False}}
    payload = _decision_payload("future.transition", raw)
    payload["application"] = {"future_receipt": True}
    decision = sp.Decision.model_validate(payload)
    item = pending_view(
        PendingWorkItem(
            kind="future.transition",
            ref=decision.id,
            subject=decision.subject,
            subject_kind=None,
            sentence="A future transition",
            options=[],
            record=raw,
            binding_status="unbound",
            proposed_by=decision.proposed_by,
            proposed_at=decision.created_at,
        )
    )

    assert isinstance(decision.proposal, dict)
    assert decision.proposal == raw
    assert isinstance(decision.application, dict)
    assert decision.application == {"future_receipt": True}
    assert isinstance(item, sp.UnknownPending)
    assert item.raw == raw


def test_drifted_known_payloads_stay_raw_instead_of_crashing() -> None:
    payload = _decision_payload("layers.promote", {"drifted": "proposal"})
    payload["application"] = {"drifted": "application"}

    decision = sp.Decision.model_validate(payload)

    assert decision.proposal == {"drifted": "proposal"}
    assert decision.application == {"drifted": "application"}
