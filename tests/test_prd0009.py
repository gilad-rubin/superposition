"""Focused falsifiers for the real-provider walkthrough calibration."""

from __future__ import annotations

import pytest

from projects.handbook_demo.evaluate import HandbookJudge
from scripts import walkthrough


def test_stable_fact_accepts_real_provider_paraphrase() -> None:
    walkthrough._require_stable_fact(
        "The SLA runbook specifies the standard remedy with "
        "Service credit 5 USD/seat by end of day (EOD)."
    )


@pytest.mark.parametrize(
    "answer",
    [
        "The runbook gives no credit amount.",
        "The runbook specifies Service credit 7 USD/seat by EOD.",
    ],
)
def test_stable_fact_refuses_missing_or_different_price(answer: str) -> None:
    with pytest.raises(RuntimeError, match="required fact"):
        walkthrough._require_stable_fact(answer)


def test_regression_source_refuses_an_answer_with_the_stable_fact() -> None:
    with pytest.raises(RuntimeError, match="regression source contained"):
        walkthrough._require_regression_source(
            "The runbook specifies Service credit 5 USD/seat by EOD."
        )


def test_handbook_judge_treats_eod_as_end_of_day_without_losing_deadline() -> None:
    judge = HandbookJudge(mode="handbook-contains", case_sensitive=False)

    equivalent = judge.render_verdict(
        expected_answer="Service credit 5 USD/seat by end of day",
        actual_answer="Use Service credit 5 USD/seat by EOD for a missed target.",
    )
    wrong_cadence = judge.render_verdict(
        expected_answer="Service credit 5 USD/seat by end of day",
        actual_answer="Use Service credit 5 USD/seat by end of week for a missed target.",
    )

    assert equivalent.passed
    assert not wrong_cadence.passed


@pytest.mark.parametrize(("passed", "total"), [(0, 1), (1, 2)])
def test_walkthrough_refuses_any_evaluation_other_than_one_of_one(
    passed: int, total: int
) -> None:
    with pytest.raises(RuntimeError, match="exactly 1/1"):
        walkthrough._require_single_passing_evaluation(passed=passed, total=total)
