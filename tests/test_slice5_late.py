from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from phoenix.client import Client

from projects.handbook_demo import (
    HandbookSession,
    handbook_agent_space,
    text_pdf_bytes,
)
import sp
from scripts.handbook_demo_loop import upload as run_upload
from sp import Conflict, NotFound, PhoenixBridge, TransitionReceipt
from sp.store import GateStore
from sp.local import raw_api_key, session_credential

from tests.test_slice4 import (
    BoundaryModelProvider,
    World,
    _free_port,
    _prepare_handbook_world,
    _wait_for_http,
    golden_handbook_world,
    phoenix_world,
    world,
)
from tests.test_slice5 import (
    TARGET_VALUES,
    TransactionGeneration,
    _ask_live,
    _evaluated_release,
    _in_process_gate,
    _ship,
    _variant_release,
)

__all__ = ["golden_handbook_world", "phoenix_world", "world"]

ROOT = Path(__file__).resolve().parents[1]

# A fixed 20s ceiling on subprocess startup flakes under machine load
# (parallel builds, `-n4` workers competing for CPU/process-spawn
# bandwidth): the child interpreter is slow to boot, not stuck. Poll-until
# -ready (in _wait_for_http, imported from test_slice4) stays; only the
# ceiling passed to it grows, generously and load-independently (real
# failure, 2026-07-11: "gate did not start within 20 seconds" under load).
_GATE_STARTUP_DEADLINE_SECONDS = 120.0

# Ceiling for in-process thread handshakes inside test_k5's race harness
# (no subprocess spawn involved, just Event/Barrier coordination between
# two Python threads under GIL contention) -- generous enough to survive
# heavy scheduling delay under `-n4` load, without masking a genuine hang.
_RACE_HANDSHAKE_TIMEOUT_SECONDS = 30.0


def _retained_files(data_dir: Path) -> dict[str, tuple[str, int]]:
    retained = [
        path
        for root in (data_dir / "blobs", data_dir / "instances")
        for path in root.rglob("*")
        if path.is_file()
    ]
    return {
        str(path.relative_to(data_dir)): (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_mtime_ns,
        )
        for path in retained
    }


def _start_physical_gate(
    data_dir: Path, *, environment: dict[str, str]
) -> tuple[subprocess.Popen[str], str]:
    port = _free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "projects.handbook_demo.gate",
            "serve",
            "--data-dir",
            str(data_dir),
            "--port",
            str(port),
        ],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}"
    _wait_for_http(process, f"{url}/health", _GATE_STARTUP_DEADLINE_SECONDS)
    return process, url


@pytest.fixture
def physical_restart_world(world: World) -> World:
    """Move the copied golden state behind the first real Gate process."""

    environment = os.environ.copy()
    environment.update(
        {
            "SP_PHOENIX_URL": world.phoenix.url,
            "SP_PHOENIX_PROJECT": world.bridge.project_name,
            "SP_PHOENIX_API_KEY": world.phoenix.dan.api_key,
        }
    )
    world.process.terminate()
    world.process.wait(timeout=10)
    process, url = _start_physical_gate(world.data_dir, environment=environment)
    physical_sp = sp.connect(url)
    current = World(
        data_dir=world.data_dir,
        operator=HandbookSession(physical_sp, session_credential(world.operator)),
        expert=HandbookSession(physical_sp, session_credential(world.expert)),
        agent=HandbookSession(physical_sp, session_credential(world.agent)),
        bridge=world.bridge,
        phoenix=world.phoenix,
        process=process,  # type: ignore[arg-type]
        sp_world=physical_sp,
    )
    try:
        yield current
    finally:
        physical_sp.close()
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


@pytest.mark.acceptance
def test_k5_live_is_ephemeral_fold_with_typed_decision_read(world: World) -> None:
    _runnable, release, _evaluation, ship = _ship(world)

    live = world.operator.live("demo-prod")

    assert live.release == release
    assert live.decision == ship.id
    assert world.operator.resolve("demo-prod") == release
    retained = world.operator.decision(ship.id)
    assert retained.id == ship.id
    assert retained.act == "deployments.set-live"
    assert retained.status == "resolved"
    assert retained.from_manifest is None
    assert retained.to_manifest == release.id
    assert isinstance(retained.application, TransitionReceipt)
    assert retained.application.from_manifest is None
    assert retained.application.to_manifest == release.id
    with pytest.raises(NotFound, match="not live|not found"):
        world.operator.live("missing-deployment")
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert "deployments" not in tables
    assert "releases" not in tables


@pytest.mark.acceptance
def test_k5_live_fold_and_applied_decision_are_one_snapshot(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    runnable, release_a, evaluation_a = _evaluated_release(world)
    release_b, evaluation_b = _variant_release(
        world,
        runnable,
        evaluation_a,
        {**TARGET_VALUES, "retrieval_limit": 2},
    )
    ship_a = world.agent.propose_live(
        name="coherent-live",
        release=release_a.id,
        evidence=[evaluation_a.trace_id],
        reason="ship A",
    )
    world.operator.decide(ship_a.id, option="set-live", reason="apply A")
    ship_b = world.agent.propose_live(
        name="coherent-live",
        release=release_b.id,
        evidence=[evaluation_b.trace_id],
        reason="prepare A to B",
    )

    apply_done = threading.Event()
    apply_begin_entered = threading.Event()
    # The old version of this harness *hoped* the reader thread would
    # notice apply_begin_entered and check `apply_done` before the writer
    # thread finished its transaction and committed -- a bare scheduling
    # race between "reader gets rescheduled off Event.wait()" and "writer
    # keeps running because it already has a CPU slot". Under machine load
    # the reader's reschedule can lag arbitrarily, so the writer can win
    # and finish first even though it "should" still be mid-transaction:
    # flaky "assert not apply_done.is_set()" (real failure, 2026-07-11).
    # Fix: park the writer *inside* its own trace callback, synchronously
    # on the writer thread, the instant it grabs the write lock -- it
    # physically cannot proceed to do any further work (let alone commit)
    # until the reader explicitly releases it below. This is a barrier,
    # not a serialization: the reader and writer are still two independent
    # connections/transactions racing for real once released; only the
    # "capture the writer mid-transaction" checkpoint is now guaranteed
    # instead of scheduling-luck-dependent -- strictly more adversarial,
    # since the intended race window is now hit on every run instead of
    # only when the reader happens to win the scheduling race.
    writer_may_continue = threading.Event()
    # sqlite3 swallows exceptions raised inside a trace callback (verified:
    # `execute()` returns normally either way) -- so a timeout while parked
    # must be recorded in a flag the main thread checks explicitly, not
    # asserted from inside the callback where it would vanish silently.
    writer_handshake_timed_out = threading.Event()
    first_generation: TransactionGeneration | None = None
    first_query_complete = False
    final_seen = False
    competitor_committed_before_final = False
    apply_error: list[BaseException] = []
    competitor = GateStore(world.data_dir)
    operator = competitor.actor_for_token(raw_api_key(world.operator))
    assert operator is not None

    def on_writer_trace(sql: str) -> None:
        if sql.strip().upper() == "BEGIN IMMEDIATE":
            apply_begin_entered.set()
            released = writer_may_continue.wait(timeout=_RACE_HANDSHAKE_TIMEOUT_SECONDS)
            if not released:
                writer_handshake_timed_out.set()

    def direct_connect() -> sqlite3.Connection:
        connection = sqlite3.connect(world.data_dir / "gate.db", timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=30000")
        connection.set_trace_callback(on_writer_trace)
        return connection

    competitor.connect = direct_connect  # type: ignore[method-assign]
    # The store pools connections: drop the ones it opened before the swap so
    # every connection the race runs on carries the trace callback.
    competitor.close()

    def apply_between_reads(
        in_transaction: bool, generation: TransactionGeneration | None, sql: str
    ) -> None:
        nonlocal first_generation, first_query_complete

        def apply() -> None:
            try:
                competitor.apply_decision(
                    operator,
                    decision_id=ship_b.id,
                    option="set-live",
                    reason="move A to B between live reads",
                )
            except BaseException as error:
                apply_error.append(error)
            finally:
                apply_done.set()

        threading.Thread(target=apply, daemon=True).start()
        assert apply_begin_entered.wait(timeout=_RACE_HANDSHAKE_TIMEOUT_SECONDS)
        first_generation = generation
        normalized = " ".join(sql.lower().split())
        first_query_complete = normalized.startswith("select * from decisions")
        # The writer is guaranteed to still be parked inside on_writer_trace
        # here -- it cannot have reached `finally: apply_done.set()` yet --
        # so this is now a deterministic check, not a race.
        if in_transaction:
            assert not apply_done.is_set()
        # Only now let the writer resume and actually commit its change,
        # so it genuinely races the rest of the reader's fold from here on.
        writer_may_continue.set()
        if not in_transaction and not first_query_complete:
            assert apply_done.wait(timeout=_RACE_HANDSHAKE_TIMEOUT_SECONDS)

    def applied_decision_read(sql: str, _parameters: Any) -> bool:
        normalized = " ".join(sql.lower().split())
        return normalized.startswith("select * from decisions where id")

    def read_applied_decision(
        in_transaction: bool,
        generation: TransactionGeneration | None,
        _sql: str,
    ) -> None:
        nonlocal final_seen, competitor_committed_before_final
        final_seen = True
        competitor_committed_before_final = apply_done.is_set()
        if not competitor_committed_before_final:
            assert in_transaction
            assert generation == first_generation

    def transaction_closed_before_decision_read(
        _generation: TransactionGeneration | None,
    ) -> None:
        assert apply_done.wait(timeout=_RACE_HANDSHAKE_TIMEOUT_SECONDS)

    def first_fold_read(sql: str, parameters: Any) -> bool:
        return (
            sql.lstrip().upper().startswith("SELECT")
            and "deployments.set-live" in sql.lower()
            and "coherent-live" in parameters
        )

    with _in_process_gate(
        world,
        monkeypatch,
        predicate=first_fold_read,
        after_select=apply_between_reads,
        final_predicate=applied_decision_read,
        after_final=read_applied_decision,
        after_early_close=transaction_closed_before_decision_read,
    ) as url:
        observed = HandbookSession(
            sp.connect(url), session_credential(world.operator)
        ).live("coherent-live")

    assert apply_done.wait(timeout=_RACE_HANDSHAKE_TIMEOUT_SECONDS)
    assert not writer_handshake_timed_out.is_set()
    assert apply_error == []
    pair = (observed.release.id, observed.decision)
    assert pair in {(release_a.id, ship_a.id), (release_b.id, ship_b.id)}
    assert first_query_complete or final_seen
    if competitor_committed_before_final:
        assert pair == (release_b.id, ship_b.id)
    elif not first_query_complete:
        assert pair == (release_a.id, ship_a.id)


@pytest.mark.acceptance
def test_k6_live_ask_derives_once_and_stamps_every_span(world: World) -> None:
    runnable, release, _evaluation, ship = _ship(world)
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        manifests_before = connection.execute(
            "SELECT COUNT(*) FROM manifests"
        ).fetchone()[0]

    assert set(inspect.signature(runnable.ask_live).parameters) == {
        "deployment",
        "question",
        "end_user_id",
        "bridge",
        "model_provider",
    }
    answer = _ask_live(world, runnable)

    assert answer.resolution == release.state["resolution"]
    assert answer.content == release.state["content"]
    trace = world.bridge.wait_for_trace(trace_id=answer.trace_id, timeout=3)
    assert trace.spans
    for span in trace.spans:
        assert span.attributes["sp.resolution"] == release.state["resolution"]
        assert span.attributes["sp.content"] == release.state["content"]
        assert span.attributes["sp.live-by"] == ship.id
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
            == manifests_before
        )

    preview = runnable.ask(
        question="What service credit does the SLA runbook specify?",
        end_user_id="slice5-preview-control",
        profile="demo-workspace",
        values=TARGET_VALUES,
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    assert all(
        "sp.live-by" not in span.attributes
        for span in world.bridge.wait_for_trace(
            trace_id=preview.trace_id, timeout=3
        ).spans
    )


@pytest.mark.acceptance
def test_k6_live_boundary_folds_deployment_exactly_once(world: World) -> None:
    _runnable, release, _evaluation, ship = _ship(world)

    class OneFoldGate(HandbookSession):
        # Sessions are frozen: the spy counts on the CLASS, never the instance.
        live_calls = 0

        def live(self, name: str):
            type(self).live_calls += 1
            if self.live_calls > 1:
                raise AssertionError("live execution folded the deployment twice")
            return super().live(name)

    gate = OneFoldGate(world.sp_world, session_credential(world.operator))
    runnable = gate.runnable("handbook-agent", space=handbook_agent_space)
    answer = _ask_live(world, runnable)

    assert gate.live_calls == 1
    assert answer.resolution == release.state["resolution"]
    assert all(
        span.attributes["sp.live-by"] == ship.id
        for span in world.bridge.wait_for_trace(
            trace_id=answer.trace_id, timeout=3
        ).spans
    )


@pytest.mark.acceptance
def test_k6_replays_only_original_submitted_recipe_with_real_defaults(
    world: World,
) -> None:
    _prepare_handbook_world(world)
    world.expert.instances.create(
        scope=sp.ROOT,
        kind="product-variant",
        name="defaulted-profile",
        using="handbook-agent",
        values={"use_citations": False},
        uses={"kb": world.expert.instances.select("knowledge-base/handbook-kb")},
        reason="retain a profile with real defaulted parameters",
    )
    release = world.operator.runnable(
        "handbook-agent", space=handbook_agent_space
    ).seal(
        profile="defaulted-profile",
        values=None,
        reason="seal the default-bearing resolution",
    )
    resolution = world.operator.resolve(release.state["resolution"])
    assert any(parameter.source == "defaulted" for parameter in resolution.parameters)
    merged_effective = {**resolution.defaulted, **resolution.chosen}
    assert resolution.submitted != merged_effective

    store = GateStore(world.data_dir)
    operator = store.actor_for_token(raw_api_key(world.operator))
    assert operator is not None
    transition = store.propose_transition(
        operator,
        act="deployments.set-live",
        subject="defaulted-replay",
        proposal={
            "current_release": None,
            "proposed_release": release.id,
            "evidence": [],
        },
        from_manifest=None,
        to_manifest=release.id,
        reason="install the replay acceptance release",
    )
    store.apply_decision(
        operator,
        decision_id=transition.id,
        option="set-live",
        reason="apply the replay acceptance release",
    )

    resolutions_before = world.operator.list_resolutions()
    serving = world.operator.runnable("handbook-agent", space=handbook_agent_space)
    answer = _ask_live(world, serving, deployment="defaulted-replay")

    # Serving REPLAYS the exact resolution the deployment Decision selected:
    # the same identity answers, and no second identity is minted for a run
    # nobody re-configured.
    assert answer.resolution == resolution.id
    assert world.operator.list_resolutions() == resolutions_before
    # The replay is the original recipe, not the merged effective map: the
    # submitted values and every real default come back exactly as sealed,
    # and the KB the release pinned is the one the resolution bound.
    replayed = world.operator.resolve(answer.resolution)
    assert replayed.submitted == resolution.submitted
    assert replayed.submitted != merged_effective
    assert [
        (parameter.path, parameter.source, parameter.selected)
        for parameter in replayed.parameters
    ] == [
        (parameter.path, parameter.source, parameter.selected)
        for parameter in resolution.parameters
    ]
    assert replayed.uses == {"kb": release.state["content"][0]}


@pytest.mark.acceptance
def test_k7_a_to_b_to_a_rollback_rebuilds_nothing(
    physical_restart_world: World,
) -> None:
    world = physical_restart_world
    assert isinstance(world.process, subprocess.Popen)
    runnable, release_a, evaluation_a = _evaluated_release(world)
    release_b, evaluation_b = _variant_release(
        world,
        runnable,
        evaluation_a,
        {**TARGET_VALUES, "retrieval_limit": 2},
    )
    to_a = world.agent.propose_live(
        name="rollback-prod",
        release=release_a.id,
        evidence=[evaluation_a.trace_id],
        reason="ship A",
    )
    world.operator.decide(to_a.id, option="set-live", reason="apply A")
    to_b = world.agent.propose_live(
        name="rollback-prod",
        release=release_b.id,
        evidence=[evaluation_b.trace_id],
        reason="ship B",
    )
    world.operator.decide(to_b.id, option="set-live", reason="apply B")

    run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="mutable replacement view.pdf",
        content=text_pdf_bytes(["Mutable later evidence must not affect rollback A."]),
        meta={"station": "Ops"},
        reason="overwrite the mutable KB and named-index view",
        bridge=world.bridge,
    )
    retained_before = _retained_files(world.data_dir)
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        manifests_before = connection.execute(
            "SELECT COUNT(*) FROM manifests"
        ).fetchone()[0]

    environment = os.environ.copy()
    environment.update(
        {
            "SP_PHOENIX_URL": world.phoenix.url,
            "SP_PHOENIX_PROJECT": world.bridge.project_name,
            "SP_PHOENIX_API_KEY": world.phoenix.dan.api_key,
        }
    )
    world.process.terminate()
    world.process.wait(timeout=10)
    assert world.process.poll() is not None
    second_process, url = _start_physical_gate(
        world.data_dir,
        environment=environment,
    )
    second_sp = sp.connect(url)
    try:
        operator = HandbookSession(second_sp, session_credential(world.operator))
        agent = HandbookSession(second_sp, session_credential(world.agent))
        rollback = agent.propose_live(
            name="rollback-prod",
            release=release_a.id,
            evidence=[evaluation_a.trace_id],
            reason="roll B back to exact retained A",
        )
        assert rollback.from_manifest == release_b.id
        assert rollback.to_manifest == release_a.id
        operator.decide(rollback.id, option="set-live", reason="apply exact rollback")

        assert operator.resolve("rollback-prod") == release_a
        live = operator.live("rollback-prod")
        assert live.release == release_a
        assert live.decision == rollback.id
        assert _retained_files(world.data_dir) == retained_before
        with sqlite3.connect(world.data_dir / "gate.db") as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
                == manifests_before
            )

        live_runnable = operator.runnable("handbook-agent", space=handbook_agent_space)
        answer = _ask_live(world, live_runnable, deployment="rollback-prod")
        assert answer.resolution == release_a.state["resolution"]
        assert answer.content == release_a.state["content"]
        assert "Service credit 5 USD/seat by EOD" in answer.answer
        assert "no credit amount" not in answer.answer
        for span in world.bridge.wait_for_trace(
            trace_id=answer.trace_id, timeout=3
        ).spans:
            assert span.attributes["sp.resolution"] == release_a.state["resolution"]
            assert span.attributes["sp.content"] == release_a.state["content"]
            assert span.attributes["sp.live-by"] == rollback.id
        assert _retained_files(world.data_dir) == retained_before
        with sqlite3.connect(world.data_dir / "gate.db") as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
                == manifests_before
            )
    finally:
        second_sp.close()
        second_process.terminate()
        second_process.wait(timeout=10)


@pytest.mark.acceptance
def test_k8_authenticated_text_date_query_and_traceback_story(world: World) -> None:
    runnable, release, evaluation = _evaluated_release(world)
    repeated_release, second_evaluation = _variant_release(
        world,
        runnable,
        evaluation,
        TARGET_VALUES,
        reason="seal the evaluated candidate",
    )
    assert repeated_release == release
    ordered_evidence = [second_evaluation.trace_id, evaluation.trace_id]
    ship = world.agent.propose_live(
        name="demo-prod",
        release=release.id,
        evidence=ordered_evidence,
        reason="ship A with ordered evidence",
    )
    world.operator.decide(ship.id, option="set-live", reason="apply A")
    start = datetime.now(timezone.utc)
    answer = _ask_live(world, runnable)
    end = datetime.now(timezone.utc)

    discovered = world.bridge.wait_for_trace(
        text="Service credit", start=start, end=end, timeout=3
    )
    assert discovered.trace_id == answer.trace_id

    found = world.bridge.find_traces(
        text="Service credit",
        start=start,
        end=end,
    )
    assert [item.trace_id for item in found] == [answer.trace_id]
    assert (
        world.bridge.find_traces(
            text="Service credit",
            start=end + timedelta(days=1),
            end=end + timedelta(days=2),
        )
        == []
    )
    assert (
        world.bridge.find_traces(text="not in this answer", start=start, end=end) == []
    )

    release_b, evaluation_b = _variant_release(
        world,
        runnable,
        evaluation,
        {**TARGET_VALUES, "retrieval_limit": 2},
    )
    ship_b = world.agent.propose_live(
        name="demo-prod",
        release=release_b.id,
        evidence=[evaluation_b.trace_id],
        reason="advance current live state to B after trace A",
    )
    world.operator.decide(ship_b.id, option="set-live", reason="apply B after trace A")
    assert world.operator.resolve("demo-prod") == release_b

    story = world.operator.trace_back(answer.trace_id, bridge=world.bridge)
    assert story.trace_id == answer.trace_id
    assert story.resolution.id == release.state["resolution"]
    assert story.release == release
    assert story.content == release.state["content"]
    assert story.ship_decision.id == ship.id
    assert story.ship_decision.resolved_by == next(
        actor.id for actor in world.operator.list_actors() if actor.name == "maya"
    )
    assert story.ship_decision.resolved_by_kind == "human"
    assert story.evidence == ordered_evidence
    knowledge_base = world.operator.resolve(release.state["content"][0])
    profile = world.operator.resolve(release.state["content"][1])
    assert story.knowledge_base == knowledge_base
    assert story.profile == profile
    assert story.knowledge_base.principal == knowledge_base.principal
    assert (
        story.knowledge_base.authorization_decision
        == knowledge_base.authorization_decision
    )
    assert story.profile.principal == profile.principal
    assert story.profile.authorization_decision == profile.authorization_decision
    assert [document.title for document in story.documents] == [
        "Support Ops - SLA credits and escalation"
    ]
    rendered = story.markdown
    for required in (
        "retrieval_limit",
        "default",
        "Support Ops - SLA credits and escalation",
        "page 1",
        knowledge_base.principal,
        str(knowledge_base.authorization_decision),
        profile.principal,
        str(profile.authorization_decision),
        str(story.ship_decision.resolved_by),
        ship.id,
        *ordered_evidence,
    ):
        assert required in rendered

    with pytest.raises(
        (ValueError, httpx.HTTPStatusError), match="auth|credential|401"
    ):
        PhoenixBridge(
            world.phoenix.url,
            project_name=world.bridge.project_name,
        ).find_traces(text="Service credit", start=start, end=end)
    with pytest.raises(
        (ValueError, httpx.HTTPStatusError), match="auth|credential|401"
    ):
        PhoenixBridge(
            world.phoenix.url,
            project_name=world.bridge.project_name,
            api_key="not-a-real-phoenix-key",
        ).find_traces(text="Service credit", start=start, end=end)

    preview = runnable.ask(
        question="What service credit does the SLA runbook specify?",
        end_user_id="traceback-preview-control",
        profile="demo-workspace",
        values=TARGET_VALUES,
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    with pytest.raises(Conflict, match="live-by|preview"):
        world.operator.trace_back(preview.trace_id, bridge=world.bridge)

    with pytest.raises((Conflict, ValueError), match="not present|unknown|not found"):
        world.operator.trace_back("0" * 32, bridge=world.bridge)

    with world.bridge.stamp(
        "handbook-agent.run",
        resolution=release.state["resolution"],
        content=release.state["content"],
        inputs={"question": "inconsistent pins", "end_user_id": "attack"},
        live_by=ship.id,
    ) as inconsistent_root:
        with world.bridge.stamp(
            "handbook-agent.result",
            resolution=evaluation.judge_resolution,
            content=list(reversed(release.state["content"])),
            inputs={"question": "inconsistent pins", "end_user_id": "attack"},
            live_by=ship.id,
        ) as inconsistent_result:
            inconsistent_result.set_attribute("output.value", "forged")
        inconsistent_trace = format(
            inconsistent_root.get_span_context().trace_id, "032x"
        )
    world.bridge.wait_for_trace(
        trace_id=inconsistent_trace, span_count=2, timeout=10
    )
    with pytest.raises((Conflict, ValueError), match="inconsistent|resolution|content"):
        world.operator.trace_back(inconsistent_trace, bridge=world.bridge)

    multiple_root_trace = secrets.token_hex(16)
    now = datetime.now(timezone.utc).isoformat()
    Client(
        base_url=world.phoenix.url,
        api_key=world.phoenix.dan.api_key,
    ).spans.log_spans(
        project_identifier=world.bridge.project_name,
        spans=[
            {
                "name": f"handbook-agent.root-{index}",
                "context": {
                    "trace_id": multiple_root_trace,
                    "span_id": secrets.token_hex(8),
                },
                "parent_id": None,
                "span_kind": "CHAIN",
                "start_time": now,
                "end_time": now,
                "status_code": "OK",
                "attributes": {
                    "sp.resolution": release.state["resolution"],
                    "sp.content": release.state["content"],
                    "sp.live-by": ship.id,
                },
            }
            for index in range(2)
        ],
    )
    with pytest.raises(ValueError, match="2 root"):
        world.bridge.wait_for_trace(
            trace_id=multiple_root_trace, span_count=2, timeout=10
        )
    with pytest.raises((Conflict, ValueError), match="2 root|multiple root"):
        world.operator.trace_back(multiple_root_trace, bridge=world.bridge)


@pytest.mark.acceptance
def test_k9_deterministic_walkthrough_runs_without_provider_key(
    world: World, tmp_path: Path
) -> None:
    assert all(not (path / ".git").exists() for path in [tmp_path, *tmp_path.parents])
    environment = os.environ.copy()
    environment.pop("OPENAI_API_KEY", None)
    project_name = f"{world.bridge.project_name}-walkthrough"
    environment.update(
        {
            "SP_PHOENIX_URL": world.phoenix.url,
            "SP_PHOENIX_PROJECT": project_name,
            "SP_PHOENIX_API_KEY": world.phoenix.dan.api_key,
            "PYTHONPATH": os.pathsep.join(
                (
                    str(ROOT),
                    str(ROOT / "src"),
                    str(ROOT.parent / "hypster"),
                    str(ROOT.parent / "hypergraph"),
                    str(ROOT.parent / "hyperrules"),
                )
            ),
        }
    )
    data_dir = tmp_path / "walkthrough-gate"
    started = datetime.now(timezone.utc)
    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "walkthrough.py"),
            "--deterministic-model",
            "--data-dir",
            str(data_dir),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    finished = datetime.now(timezone.utc)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    for beat in (
        "# Superposition",
        "agent proposal",
        "human apply",
        "live answer",
        "rollback",
        "trace-back",
    ):
        assert beat.lower() in completed.stdout.lower()

    with sqlite3.connect(data_dir / "gate.db") as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT * FROM decisions WHERE act='deployments.set-live' "
            "AND status='resolved' ORDER BY resolved_at, id"
        ).fetchall()
    assert len(rows) == 3
    deployment = str(rows[0]["subject"])
    assert {str(row["subject"]) for row in rows} == {deployment}
    release_a = str(rows[0]["to_manifest"])
    release_b = str(rows[1]["to_manifest"])
    assert release_a != release_b
    assert [row["from_manifest"] for row in rows] == [None, release_a, release_b]
    assert [row["to_manifest"] for row in rows] == [release_a, release_b, release_a]
    assert GateStore(data_dir).resolve(deployment).id == release_a
    for row in rows:
        proposal = json.loads(row["proposal"])
        assert proposal["current_release"] == row["from_manifest"]
        assert proposal["proposed_release"] == row["to_manifest"]
        assert proposal["evidence"]

    retained_bridge = PhoenixBridge(
        world.phoenix.url,
        project_name=project_name,
        api_key=world.phoenix.dan.api_key,
    )
    candidates = retained_bridge.find_traces(
        text="Service credit",
        start=started,
        end=finished,
    )
    live_traces = []
    for candidate in candidates:
        trace = retained_bridge.wait_for_trace(trace_id=candidate.trace_id, timeout=3)
        root = next(span for span in trace.spans if span.parent_id is None)
        if root.attributes.get("sp.live-by") is not None:
            live_traces.append((trace, root))
    assert live_traces
    live_trace, live_root = live_traces[-1]
    assert live_root.attributes["sp.live-by"] in {str(row["id"]) for row in rows}
    assert live_root.attributes["sp.resolution"]
    assert len(live_root.attributes["sp.content"]) == 2
    assert live_trace.trace_id in completed.stdout
    assert str(live_root.attributes["sp.live-by"]) in completed.stdout
    assert "Support Ops - SLA credits and escalation" in completed.stdout


@pytest.mark.acceptance
def test_k9_default_walkthrough_fails_fast_without_openai_key(
    tmp_path: Path,
) -> None:
    environment = os.environ.copy()
    environment.pop("OPENAI_API_KEY", None)
    environment["PYTHONPATH"] = os.pathsep.join((str(ROOT), str(ROOT / "src")))
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "walkthrough.py")],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode != 0
    assert "OPENAI_API_KEY" in completed.stdout + completed.stderr
    assert "--deterministic-model" in completed.stdout + completed.stderr


def test_k9_readme_documents_git_setup_and_containerless_phoenix() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    for required in (
        "uv sync --frozen",
        "Hypster",
        "Hypergraph",
        "Hyperrules",
        "Hypernote",
        "Git",
        "uv.lock",
        "phoenix serve",
        "scripts/walkthrough.py",
        "--deterministic-model",
    ):
        assert required in readme
    assert "docker" not in readme.lower()
    assert "container" not in readme.lower()


@pytest.mark.acceptance
def test_k10_storage_remains_on_existing_spines(world: World) -> None:
    _ship(world)
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert tables == {
        "meta",
        # PRD 0020 (T01): Gate schema evolution records every applied version.
        "schema_migrations",
        "scopes",
        "act_policies",
        "actors",
        "actor_aliases",
        "actor_keys",
        "grants",
        "runnables",
        "manifests",
        "instance_aliases",
        "instances",
        "decisions",
        "recalls",
        "uploads",
        "kb_indexes",
        # PRD 0013 (S3): cross-layer references carry a mode; the edge
        # registry is the wave's one new spine table.
        "edges",
        # P14 (T15): the idempotency-replay ledger — the transport-honesty
        # wave's one sanctioned schema addition.
        "idempotency_replays",
        "sqlite_sequence",
    }


def test_k10_runtime_scope_and_git_optional_structure(tmp_path: Path) -> None:
    source_files = [
        *sorted((ROOT / "src").rglob("*.py")),
        *sorted((ROOT / "projects" / "handbook_demo").rglob("*.py")),
        *sorted((ROOT / "scripts").rglob("*.py")),
    ]
    source = "\n".join(path.read_text(encoding="utf-8") for path in source_files)
    assert source.count("INSERT INTO manifests") == 1
    assert len(re.findall(r"def effective_configuration_key\(", source)) == 1
    comparison_source = (ROOT / "src" / "sp" / "evaluation.py").read_text(
        encoding="utf-8"
    )
    assert (
        "baseline.target_resolution == candidate.target_resolution"
        not in comparison_source
    )
    assert (
        "baseline.target_resolution != candidate.target_resolution"
        not in comparison_source
    )
    assert re.search(r"\b(?:subprocess\.)?(?:run|Popen)\([^\n]*\bgit\b", source) is None
    for forbidden in (
        "CREATE TABLE releases",
        "CREATE TABLE deployments",
        "CREATE TABLE runs",
        "CREATE TABLE evaluations",
        "CREATE TABLE verdicts",
        "erasure",
        "is incompatible with splitter",
    ):
        assert forbidden not in source

    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")
    environment["PATH"] = str(Path(sys.executable).parent)
    help_result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "walkthrough.py"), "--help"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert help_result.returncode == 0, help_result.stdout + help_result.stderr
