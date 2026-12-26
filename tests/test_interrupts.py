"""T24 interrupt primitive contract witnesses."""

from __future__ import annotations

import sqlite3
import json
from pathlib import Path

import httpx
import pytest

import sp
from sp.records import KnownPending, pending_view
from sp.store import GateStore
from sp.local import InProcessGateServer, mutating_headers


def test_interrupt_proposal_reads_back_typed_with_targetless_options() -> None:
    proposal = sp.InterruptProposal(
        kind="approval",
        prompt="May the agent call the on-call engineer?",
        options=["allow", "deny"],
        payload={"tool": "call", "recipient": "on-call engineer"},
        response_key="tool_permission",
        source=sp.InterruptSource(
            resolution="sp://manifest/routing-resolution",
            trace="trace-approval",
            node="request_permission",
        ),
        resume={
            "target": "sp://runnable/routing",
            "values": {},
            "inputs": {},
            "seeds": {},
            "response_key": "tool_permission",
        },
    )
    decision = sp.Decision(
        id="sp://decision/approval",
        act="runs.interrupt",
        subject="tool_permission",
        proposal=proposal.model_dump(mode="json"),
        status="pending",
        option_targets={},
        proposed_by="sp://actor/routing-agent",
        proposed_by_kind="agent",
        reason="the tool call requires a human answer",
        created_at="2026-07-13T00:00:00+00:00",
    )

    assert isinstance(decision.proposal, sp.InterruptProposal)
    assert decision.proposal.options == ["allow", "deny"]
    assert decision.option_targets == {}
    with pytest.raises(ValueError, match="target"):
        sp.InterruptProposal(
            kind="question",
            prompt="Malformed recipe",
            options=["answer"],
            payload={},
            response_key="answer",
            resume={},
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


def test_resolving_interrupt_changes_only_its_decision_row(tmp_path: Path) -> None:
    bootstrap = sp.init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    store.register_runnable(
        bootstrap.actor,
        name="refund",
        space_ref="tests.test_interrupts:refund_space",
        input_signature={},
        scope=sp.ROOT,
    )
    proposal = sp.InterruptProposal(
        kind="approval",
        prompt="May the agent issue the refund?",
        options=["allow", "deny"],
        payload={"refund_cents": 4200},
        response_key="refund_permission",
        resume={
            "target": "sp://runnable/refund",
            "values": {},
            "inputs": {},
            "seeds": {},
            "response_key": "refund_permission",
        },
    )
    unregistered = proposal.model_copy(
        update={
            "resume": {
                **proposal.resume,
                "target": "sp://runnable/not-registered",
            }
        }
    )
    with pytest.raises(sp.GateRefusal, match="not registered"):
        store.park_interrupt(
            bootstrap.actor,
            proposal=unregistered,
            scope=sp.ROOT,
            reason="registry-first recipes refuse unknown targets",
        )
    assert store.list_decisions() == []
    parked = store.park_interrupt(
        bootstrap.actor,
        proposal=proposal,
        scope=sp.ROOT,
        reason="a human must authorize the refund",
    )

    pending = pending_view(store.pending_work(bootstrap.actor)[0])
    assert isinstance(pending, KnownPending)
    assert isinstance(pending.payload, sp.InterruptProposal)
    assert [option.name for option in pending.options] == ["allow", "deny"]
    assert parked.option_targets == {}

    before = _table_bytes_except_decisions(store.database)
    resolved = store.apply_decision(
        bootstrap.actor,
        decision_id=parked.id,
        option="deny",
        reason="refund evidence is insufficient",
        answer={"approved": False, "note": "request an invoice"},
    )
    after = _table_bytes_except_decisions(store.database)

    assert after == before
    assert isinstance(resolved, sp.Decision)
    assert resolved.status == "resolved"
    assert resolved.resolution == {"option": "deny"}
    assert isinstance(resolved.application, sp.InterruptReceipt)
    assert resolved.application == sp.InterruptReceipt(
        option="deny",
        answer={"approved": False, "note": "request an invoice"},
    )
    assert repr(sp.InterruptReceipt(option="deny"))


@pytest.fixture()
def interrupt_world(
    tmp_path: Path, gate_server: InProcessGateServer
) -> tuple[object, sp.World, sp.Session, sp.Session]:
    data_dir = tmp_path / "gate"
    bootstrap = sp.init_gate(data_dir, operator="maya")
    store = GateStore(data_dir)
    for name in ("routing", "answer", "helpdesk-ingest", "route-case", "none"):
        store.register_runnable(
            bootstrap.actor,
            name=name,
            space_ref=f"tests.test_interrupts:{name}",
            input_signature={},
            scope=sp.ROOT,
        )
    process = gate_server.mount(data_dir)
    world = sp.connect(process.url)
    operator = world.login(bootstrap.credential)
    parker_receipt = operator.actors.add(
        name="routing-agent",
        kind="agent",
        role="agent",
        reason="T24 propose-only parker",
    )
    parker = world.login(parker_receipt.credential)
    try:
        yield process, world, operator, parker
    finally:
        world.close()
        process.terminate()


def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def test_public_sdk_interrupt_stories(
    interrupt_world: tuple[object, sp.World, sp.Session, sp.Session],
) -> None:
    _process, _world, maya, agent = interrupt_world

    approval = agent.interrupts.park(
        kind="approval",
        prompt="May the agent call the on-call engineer?",
        options=["allow", "deny"],
        payload={"tool": "call", "recipient": "on-call engineer"},
        response_key="tool_permission",
        source=sp.InterruptSource(
            resolution="sp://manifest/routing-resolution",
            trace="trace-approval",
            node="request_permission",
        ),
        resume={
            "target": "sp://runnable/routing",
            "values": {},
            "inputs": {},
            "seeds": {},
            "response_key": "tool_permission",
        },
        scope=sp.ROOT,
        reason="the agent needs human permission",
    )
    typed_pending = next(item for item in maya.pending() if item.decision == approval.id)
    assert isinstance(typed_pending, KnownPending)
    assert isinstance(typed_pending.payload, sp.InterruptProposal)
    assert [option.name for option in typed_pending.options] == ["allow", "deny"]
    with pytest.raises(sp.AuthorizationRefused, match="missing perform grant"):
        agent.decide(
            approval,
            option="deny",
            reason="a propose-only parker cannot resolve its own interrupt",
            answer={"approved": False},
        )
    denied = maya.decide(
        approval,
        option="deny",
        reason="do not place the call",
        answer={"approved": False, "instruction": "send a secure message"},
    )
    assert isinstance(denied, sp.Decision)
    assert denied.status == "resolved"
    assert denied.application == sp.InterruptReceipt(
        option="deny",
        answer={"approved": False, "instruction": "send a secure message"},
    )

    selection = maya.interrupts.park(
        kind="selection",
        prompt="Which sources should the answer cite?",
        options=["runbook", "formulary", "local-guidance"],
        payload={"minimum": 2, "multiple": True},
        response_key="selected_sources",
        resume={
            "target": "sp://runnable/answer",
            "values": {},
            "inputs": {},
            "seeds": {},
            "response_key": "selected_sources",
        },
        scope=sp.ROOT,
        reason="the source set requires a reviewer",
    )
    selected = maya.decide(
        selection,
        option="runbook",
        reason="cite both authoritative sources",
        answer={"selected": ["runbook", "local-guidance"]},
    )
    assert isinstance(selected, sp.Decision)
    assert selected.application == sp.InterruptReceipt(
        option="runbook",
        answer={"selected": ["runbook", "local-guidance"]},
    )

    optional_answer = maya.interrupts.park(
        kind="question",
        prompt="Should this case stay in the handbook queue?",
        options=["keep", "reroute"],
        payload={"case": "case-42"},
        response_key="queue_review",
        resume={
            "target": "sp://runnable/route-case",
            "values": {},
            "inputs": {},
            "seeds": {},
            "response_key": "queue_review",
        },
        scope=sp.ROOT,
        reason="prove answer is optional through the composed gate",
    )
    answered_by_option = maya.decide(
        optional_answer,
        option="keep",
        reason="the handbook queue is correct",
    )
    assert isinstance(answered_by_option, sp.Decision)
    assert answered_by_option.application == sp.InterruptReceipt(option="keep")

    paused_payload = {
        "node": "curate_duplicate",
        "payload": {"document": "sla-policy-2026.pdf", "matches": ["sla-policy-2024.pdf"]},
        "response_key": "curation_answer",
    }
    resume_recipe = {
        "target": "sp://runnable/helpdesk-ingest",
        "values": {"document_mode": "runbook"},
        "inputs": {"upload": "sp://upload/sla-policy-2026"},
        "seeds": {"classification": "runbook"},
        "response_key": "curation_answer",
    }
    curation = maya.interrupts.park(
        kind="curation",
        prompt="How should this duplicate document land?",
        options=["replace", "keep-both", "archive-old"],
        payload=paused_payload,
        response_key=paused_payload["response_key"],
        source=sp.InterruptSource(node=paused_payload["node"]),
        resume=resume_recipe,
        scope=sp.ROOT,
        reason="the ingestion run paused for curation",
    )
    maya.decide(
        curation,
        option="replace",
        reason="the 2026 runbook supersedes the old document",
        answer={"selected": "replace", "canonical": "sla-policy-2026.pdf"},
    )
    resumable = next(
        item for item in maya.interrupts.resumable(scope=sp.ROOT) if item.id == curation.id
    )
    assert isinstance(resumable.proposal, sp.InterruptProposal)
    assert _json_bytes(resumable.proposal.resume) == _json_bytes(resume_recipe)

    powerless_receipt = maya.actors.add(
        name="observer",
        kind="human",
        grants=[],
        reason="T24 unauthorized park witness",
    )
    powerless = _world.login(powerless_receipt.credential)
    with pytest.raises(sp.AuthorizationRefused, match="missing perform grant"):
        powerless.interrupts.park(
            kind="question",
            prompt="This actor cannot park an interrupt",
            options=["acknowledge"],
            payload={},
            response_key="unauthorized",
            resume={
                "target": "sp://runnable/none",
                "values": {},
                "inputs": {},
                "seeds": {},
                "response_key": "unauthorized",
            },
            scope=sp.ROOT,
            reason="prove parking requires authority",
        )


def test_interrupt_post_replays_one_decision(
    interrupt_world: tuple[object, sp.World, sp.Session, sp.Session],
) -> None:
    process, _world, operator, _agent = interrupt_world
    headers = {**mutating_headers(operator), "Content-Type": "application/json"}
    body = json.dumps(
        {
            "kind": "question",
            "prompt": "Which queue owns this case?",
            "options": ["handbook", "billing", "operations"],
            "payload": {"case": "case-42"},
            "response_key": "queue",
            "source": {"trace": "trace-routing"},
            "resume": {
                "target": "sp://runnable/route-case",
                "values": {},
                "inputs": {},
                "seeds": {},
                "response_key": "queue",
            },
            "scope": sp.ROOT,
            "reason": "routing needs a human answer",
        }
    ).encode("utf-8")

    first = httpx.post(f"{process.url}/interrupts", content=body, headers=headers)
    replay = httpx.post(f"{process.url}/interrupts", content=body, headers=headers)

    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.content == first.content
    assert replay.headers["idempotency-replayed"] == "true"
    decisions = operator.decisions.list(act="runs.interrupt")
    assert sum(item.id == first.json()["id"] for item in decisions) == 1
