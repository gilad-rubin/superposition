"""Deterministic judge configuration for the handbook regression demo."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from hypster import HP

from sp.address import format_address
from sp.records import AnswerTrace, Golden, GoldenOrigin, Json, JudgeVerdict


def content_with_case(
    content: Json,
    answer: AnswerTrace,
    *,
    expected_answer: str,
    proposing_actor: str,
) -> Json:
    """Test-set content plus one case: a recorded answer beside the answer expected of it."""
    case = Golden(
        id=format_address("golden", uuid4().hex),
        source_trace_id=answer.trace_id,
        question=answer.question,
        observed_answer=answer.answer,
        expected_answer=expected_answer,
        answer_resolution=answer.resolution,
        answer_content=answer.content,
        proposing_actor=proposing_actor,
        origin=GoldenOrigin(kind="run", run=answer.trace_id),
    )
    return {
        **content,
        "items": [*content.get("items", []), case.model_dump(mode="json")],
    }


def _normalize_deadline_aliases(answer: str) -> str:
    normalized = re.sub(
        r"\bend\s+of\s+day\s*(?:\(\s*eod\s*\))?|\beod\b",
        "end of day",
        answer,
        flags=re.IGNORECASE,
    )
    return " ".join(normalized.split())


@dataclass(frozen=True)
class HandbookJudge:
    """A real deterministic judge runtime constructed by Hypster."""

    mode: Literal["contains", "exact", "handbook-contains"]
    case_sensitive: bool

    @property
    def input_signature(self) -> dict[str, str]:
        return {"expected_answer": "str", "actual_answer": "str"}

    def render_verdict(self, *, expected_answer: str, actual_answer: str) -> JudgeVerdict:
        if self.mode == "handbook-contains":
            expected_answer = _normalize_deadline_aliases(expected_answer)
            actual_answer = _normalize_deadline_aliases(actual_answer)
        expected = (
            expected_answer if self.case_sensitive else expected_answer.casefold()
        )
        actual = actual_answer if self.case_sensitive else actual_answer.casefold()
        contains = self.mode in {"contains", "handbook-contains"}
        passed = expected in actual if contains else expected == actual
        relation = "contains" if contains else "exactly equals"
        return JudgeVerdict(
            passed=passed,
            explanation=(
                f"actual answer {relation} the expected answer"
                if passed
                else f"actual answer does not {relation} the expected answer"
            ),
        )


def handbook_judge_space(hp: HP) -> HandbookJudge:
    """Construct the deterministic answer judge used by Slice 4."""
    mode = hp.select(
        ["contains", "exact", "handbook-contains"],
        name="mode",
        default="contains",
        options_only=True,
    )
    case_sensitive = hp.bool(False, name="case_sensitive")
    return HandbookJudge(mode=mode, case_sensitive=case_sensitive)
