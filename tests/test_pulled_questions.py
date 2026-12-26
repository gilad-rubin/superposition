"""T30 pulled-question decision contract witnesses."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from inspect import signature
from pathlib import Path
from typing import ClassVar, Protocol

import pytest
import sp
from pydantic import ValidationError
from sp.local import InProcessGateServer
from sp.store import GateStore


@dataclass(frozen=True)
class Choice:
    prompt: str
    options: tuple[str, ...] | None
    evidence: tuple[str, ...] = ()
    answer_type: ClassVar[object] = str


@dataclass(frozen=True)
class MultiChoice:
    prompt: str
    options: tuple[str, ...] | None
    evidence: tuple[str, ...] = ()
    answer_type: ClassVar[object] = tuple[str, ...]


class DecideQuestion(Protocol):
    def __call__(
        self,
        question: sp.TableQuestion,
        *,
        actor: sp.Actor,
        option: str,
        reason: str,
    ) -> str: ...


def _question() -> sp.TableQuestion:
    return sp.TableQuestion(
        about="uploads/u-041",
        ask=Choice(
            prompt="The 2026 runbook matches the 2024 edition. What should happen?",
            options=("replace", "keep-both"),
            evidence=("documents/sla-policy-2024",),
        ),
        answer_name="duplicate_decision",
        provenance="sha256:question-v1",
    )


def _table_bytes_except_decisions(database: Path) -> dict[str, bytes]:
    with sqlite3.connect(database) as connection:
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name != 'decisions' ORDER BY name"
            )
        ]
        return {
            table: repr(
                connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
            ).encode("utf-8")
            for table in tables
        }


def test_human_decides_pulled_question_and_host_applies_typed_receipt(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "gate"
    bootstrap = sp.init_gate(data_dir, operator="maya")
    store = GateStore(data_dir)
    process = gate_server.mount(data_dir)
    world = sp.connect(process.url)
    expert = world.login(bootstrap.credential)
    rows = {
        "uploads/u-041": {
            "status": "waiting",
            "duplicate_decision": None,
            "question_provenance": "sha256:question-v1",
        }
    }
    try:
        assert sp.Grant(
            act="questions.decide", scope_id=sp.ROOT, effect="perform"
        ) in expert.my_grants()
        with sqlite3.connect(store.database) as connection:
            assert connection.execute(
                "SELECT act, scope_id FROM act_policies "
                "WHERE act = 'questions.decide'"
            ).fetchone() == ("questions.decide", sp.ROOT)
        before_pull = _table_bytes_except_decisions(store.database)
        question = sp.TableQuestion(
            about="uploads/u-041",
            ask=Choice(
                prompt="The 2026 runbook matches the 2024 edition. What should happen?",
                options=("replace", "keep-both"),
                evidence=("documents/sla-policy-2024",),
            ),
            answer_name="duplicate_decision",
            provenance=rows["uploads/u-041"]["question_provenance"],
        )
        after_pull = _table_bytes_except_decisions(store.database)
        assert store.list_decisions() == []

        decision = expert.decide(
            question=question,
            option="replace",
            reason="the 2026 edition supersedes ours",
            answer={"selected": "replace", "canonical": "sla-policy-2026.pdf"},
        )
        assert isinstance(decision, sp.Decision)
        assert isinstance(decision.proposal, sp.QuestionProposal)
        assert decision.proposal == sp.QuestionProposal(
            about="uploads/u-041",
            prompt="The 2026 runbook matches the 2024 edition. What should happen?",
            options=["replace", "keep-both"],
            answer_name="duplicate_decision",
            provenance="sha256:question-v1",
        )
        assert decision.status == "resolved"
        assert decision.act == "questions.decide"
        assert decision.subject == "uploads/u-041"
        assert decision.proposed_by == bootstrap.actor.id
        assert decision.resolved_by == bootstrap.actor.id
        assert decision.resolution == {"option": "replace"}
        assert decision.application == sp.QuestionReceipt(
            option="replace",
            answer={"selected": "replace", "canonical": "sla-policy-2026.pdf"},
        )
        assert isinstance(decision.application, sp.QuestionReceipt)

        rows[question.about][question.answer_name] = decision.application.option
        rows[question.about]["status"] = "completed"

        [read_back] = expert.decisions.list(act="questions.decide")
        assert isinstance(read_back.proposal, sp.QuestionProposal)
        assert isinstance(read_back.application, sp.QuestionReceipt)
        assert rows["uploads/u-041"] == {
            "status": "completed",
            "duplicate_decision": "replace",
            "question_provenance": "sha256:question-v1",
        }
        assert after_pull == before_pull
    finally:
        world.close()
        process.terminate()


def test_table_question_is_frozen_and_accepts_typing_alias_answer_type() -> None:
    question = sp.TableQuestion(
        about="uploads/u-042",
        ask=MultiChoice(
            prompt="Which runbooks should remain?",
            options=("sla-policy-2024", "sla-policy-2026"),
        ),
        answer_name="selected_runbooks",
        provenance="sha256:question-v2",
    )

    assert question.ask.answer_type == tuple[str, ...]
    with pytest.raises(ValidationError, match="frozen"):
        question.about = "uploads/changed"  # type: ignore[misc]


def test_propose_only_agent_cannot_mint_pulled_question_decision(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "gate"
    bootstrap = sp.init_gate(data_dir, operator="maya")
    store = GateStore(data_dir)
    process = gate_server.mount(data_dir)
    world = sp.connect(process.url)
    operator = world.login(bootstrap.credential)
    agent_receipt = operator.actors.add(
        name="intake-agent",
        kind="agent",
        role="agent",
        reason="the agent may surface questions but never answer them",
    )
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "INSERT INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "VALUES (?, 'questions.decide', ?, 'propose', NULL)",
            (agent_receipt.actor.id, sp.ROOT),
        )
    agent = world.login(agent_receipt.credential)
    assert sp.Grant(
        act="questions.decide", scope_id=sp.ROOT, effect="propose"
    ) in agent.my_grants()
    question = _question()
    try:
        before = store.list_decisions()
        with pytest.raises(sp.AuthorizationRefused, match="missing perform grant"):
            agent.decide(
                question=question,
                option="replace",
                reason="the 2026 edition supersedes ours",
            )
        assert store.list_decisions() == before

        resolved = operator.decide(
            question=question,
            option="replace",
            reason="the 2026 edition supersedes ours",
        )
        assert isinstance(resolved, sp.Decision)
        assert resolved.application == sp.QuestionReceipt(option="replace")
        assert len(store.list_decisions()) == len(before) + 1
    finally:
        world.close()
        process.terminate()


def test_unoffered_question_option_mints_no_decision(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "gate"
    bootstrap = sp.init_gate(data_dir, operator="maya")
    store = GateStore(data_dir)
    process = gate_server.mount(data_dir)
    world = sp.connect(process.url)
    operator = world.login(bootstrap.credential)
    try:
        before = store.list_decisions()
        with pytest.raises(sp.Conflict, match="does not offer option 'archive'"):
            operator.decide(
                question=_question(),
                option="archive",
                reason="try an option the question never offered",
            )
        assert store.list_decisions() == before
    finally:
        world.close()
        process.terminate()


def test_decide_requires_exactly_one_input(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "gate"
    bootstrap = sp.init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    world = sp.connect(process.url)
    operator = world.login(bootstrap.credential)
    try:
        with pytest.raises(TypeError, match="exactly one of decision or question"):
            operator.decide(option="replace", reason="neither input was supplied")
        with pytest.raises(TypeError, match="exactly one of decision or question"):
            operator.decide(
                "sp://decision/not-used",
                question=_question(),
                option="replace",
                reason="both inputs were supplied",
            )
    finally:
        world.close()
        process.terminate()


def test_sp_and_direct_deciders_share_the_host_callable_protocol(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "gate"
    bootstrap = sp.init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    world = sp.connect(process.url)
    operator = world.login(bootstrap.credential)

    def direct_decide(
        question: sp.TableQuestion,
        *,
        actor: sp.Actor,
        option: str,
        reason: str,
    ) -> str:
        del question, actor, reason
        return option

    def sp_decide(authority: sp.Session) -> DecideQuestion:
        def decide(
            question: sp.TableQuestion,
            *,
            actor: sp.Actor,
            option: str,
            reason: str,
        ) -> str:
            if actor.id != authority.me.actor.id:
                raise ValueError("the viewing actor must own the authority session")
            decision = authority.decide(
                question=question,
                option=option,
                reason=reason,
            )
            assert isinstance(decision, sp.Decision)
            assert isinstance(decision.application, sp.QuestionReceipt)
            return decision.application.option

        return decide

    try:
        direct: DecideQuestion = direct_decide
        governed: DecideQuestion = sp_decide(operator)
        assert signature(governed) == signature(direct)
        assert direct(
            _question(),
            actor=bootstrap.actor,
            option="replace",
            reason="apply directly in the sp-free host",
        ) == "replace"
        assert governed(
            _question(),
            actor=bootstrap.actor,
            option="replace",
            reason="record the authority moment before the host applies",
        ) == "replace"
    finally:
        world.close()
        process.terminate()
