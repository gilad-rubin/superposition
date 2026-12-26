from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
import uvicorn

from projects.handbook_demo import (
    HandbookSession as Gate,
    handbook_agent_space,
    handbook_judge_space,
    page_index_space,
    text_pdf_bytes,
)
from projects.handbook_demo.gate import create_app as create_handbook_app
import sp
from scripts.handbook_demo_loop import add_index, upload as run_upload
from sp import (
    AuthorizationRefused,
    Conflict,
    SetLiveProposal,
    SpError,
    StaleSubject,
    TransitionReceipt,
)
from sp.records import EvaluationCase, MaterialReference
from sp.store import GateStore
from sp.local import raw_api_key, session_credential

from tests.test_slice4 import (
    BoundaryModelProvider,
    World,
    _admit_one_golden,
    _park_golden,
    _prepare_handbook_world,
    _free_port,
    golden_handbook_world,
    memory_golden_handbook_world,
    memory_world,
    phoenix_world,
    world,
)
from sp.local import InProcessGateServer

__all__ = [
    "golden_handbook_world",
    "memory_golden_handbook_world",
    "memory_world",
    "phoenix_world",
    "world",
]

TARGET_VALUES = {"retrieval_limit": 1, "use_citations": False}
TransactionGeneration = tuple[int, int]

# See sp/local.py's _STARTUP_DEADLINE_SECONDS: a fixed 20s ceiling
# on the dedicated per-test uvicorn thread flakes under machine load. The
# poll-until-ready loop stays; only the ceiling grows.
_IN_PROCESS_GATE_STARTUP_DEADLINE_SECONDS = 120.0


class _AfterSelectConnection:
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        predicate: Any,
        after_select: Any,
        shared: dict[str, Any],
        final_predicate: Any | None,
        after_final: Any | None,
        after_early_close: Any | None,
    ) -> None:
        self._connection = connection
        self._predicate = predicate
        self._after_select = after_select
        self._shared = shared
        self._final_predicate = final_predicate
        self._after_final = after_final
        self._after_early_close = after_early_close
        self._serial = 0
        self._generation = 0
        self._active_generation: TransactionGeneration | None = None

    def _track_transaction(
        self,
        was_in_transaction: bool,
        *,
        closing_action: str | None = None,
        is_in_transaction: bool | None = None,
    ) -> None:
        if is_in_transaction is None:
            is_in_transaction = self._connection.in_transaction
        if not was_in_transaction and is_in_transaction:
            self._generation += 1
            self._active_generation = (id(self), self._generation)
            self._shared["transaction_events"].append(
                ("begin", self._active_generation)
            )
        elif was_in_transaction and not is_in_transaction:
            closed_generation = self._active_generation
            self._active_generation = None
            self._shared["transaction_events"].append(
                (closing_action or "close", closed_generation)
            )
            if self._shared["started"] and self._after_early_close is not None:
                self._after_early_close(closed_generation)

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        self._serial += 1
        action = (id(self), self._serial)
        was_in_transaction = self._connection.in_transaction
        cursor = self._connection.execute(sql, parameters)
        normalized = sql.strip().upper()
        closing_action = (
            "commit"
            if normalized in {"COMMIT", "END"}
            else "rollback"
            if normalized == "ROLLBACK"
            else None
        )
        self._track_transaction(was_in_transaction, closing_action=closing_action)
        if not self._shared["started"] and self._predicate(sql, parameters):
            self._shared["started"] = True
            self._shared["first_action"] = action
            self._shared["first_sql"] = sql
            self._after_select(
                self._connection.in_transaction,
                self._active_generation,
                sql,
            )
        elif (
            self._shared["started"]
            and action != self._shared["first_action"]
            and self._final_predicate is not None
            and self._final_predicate(sql, parameters)
        ):
            self._shared["final_seen"] = True
            if self._after_final is not None:
                self._after_final(
                    self._connection.in_transaction,
                    self._active_generation,
                    sql,
                )
        return cursor

    def commit(self) -> None:
        was_in_transaction = self._connection.in_transaction
        self._connection.commit()
        self._track_transaction(was_in_transaction, closing_action="commit")

    def rollback(self) -> None:
        was_in_transaction = self._connection.in_transaction
        self._connection.rollback()
        self._track_transaction(was_in_transaction, closing_action="rollback")

    def close(self) -> None:
        was_in_transaction = self._connection.in_transaction
        self._connection.close()
        self._track_transaction(
            was_in_transaction,
            closing_action="close",
            is_in_transaction=False,
        )

    def __enter__(self) -> _AfterSelectConnection:
        self._connection.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        was_in_transaction = self._connection.in_transaction
        result = self._connection.__exit__(*args)
        self._track_transaction(
            was_in_transaction,
            closing_action="commit" if not args or args[0] is None else "rollback",
        )
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


@contextmanager
def _in_process_gate(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    *,
    predicate: Any,
    after_select: Any,
    final_predicate: Any | None = None,
    after_final: Any | None = None,
    after_early_close: Any | None = None,
) -> Iterator[str]:
    original_connect = GateStore.connect
    activated = threading.Event()
    triggered = threading.Event()
    shared: dict[str, Any] = {
        "started": False,
        "first_action": None,
        "first_sql": None,
        "final_seen": False,
        "transaction_events": [],
    }

    def once(sql: str, parameters: Any) -> bool:
        if triggered.is_set() or not predicate(sql, parameters):
            return False
        triggered.set()
        return True

    def connect(store: GateStore) -> sqlite3.Connection:
        connection = original_connect(store)
        if store.database != world.data_dir / "gate.db" or not activated.is_set():
            return connection
        return _AfterSelectConnection(
            connection,
            predicate=once,
            after_select=after_select,
            shared=shared,
            final_predicate=final_predicate,
            after_final=after_final,
            after_early_close=after_early_close,
        )  # type: ignore[return-value]

    monkeypatch.setattr(GateStore, "connect", connect)
    if world.phoenix is None:
        monkeypatch.delenv("SP_PHOENIX_URL", raising=False)
        monkeypatch.delenv("SP_PHOENIX_PROJECT", raising=False)
        monkeypatch.delenv("SP_PHOENIX_API_KEY", raising=False)
    else:
        monkeypatch.setenv("SP_PHOENIX_URL", world.phoenix.url)
        monkeypatch.setenv("SP_PHOENIX_PROJECT", world.bridge.project_name)
        monkeypatch.setenv("SP_PHOENIX_API_KEY", world.phoenix.dan.api_key)
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            create_handbook_app(world.data_dir),
            host="127.0.0.1",
            port=port,
            log_level="error",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + _IN_PROCESS_GATE_STARTUP_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{url}/health", timeout=0.2).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:
        raise AssertionError("in-process Gate did not start")
    activated.set()
    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


def _instance_manifest(world: World, name: str) -> str:
    return next(
        item.current_manifest
        for item in world.operator.instances.list()
        if item.name == name
    )


def _index_row(world: World, name: str = "default") -> sqlite3.Row:
    connection = sqlite3.connect(world.data_dir / "gate.db")
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "SELECT * FROM kb_indexes WHERE instance_name='handbook-kb' AND name=?",
            (name,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return row


def _set_current_projection(
    world: World,
    manifest: str,
    index: sqlite3.Row,
    *,
    begin_entered: threading.Event | None = None,
) -> None:
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        if begin_entered is not None:
            connection.set_trace_callback(
                lambda sql: (
                    begin_entered.set()
                    if sql.strip().upper() == "BEGIN IMMEDIATE"
                    else None
                )
            )
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE instances SET current_manifest=? WHERE name='handbook-kb'",
            (manifest,),
        )
        connection.execute(
            "UPDATE kb_indexes SET prepared_id=?, resolution_id=?, instance_version=?, "
            "vector_count=?, dimensions=?, storage_ref=?, by_actor=?, by_kind=?, reason=?, "
            "trace_id=?, created_at=? WHERE instance_name='handbook-kb' AND name='default'",
            (
                index["prepared_id"],
                index["resolution_id"],
                index["instance_version"],
                index["vector_count"],
                index["dimensions"],
                index["storage_ref"],
                index["by_actor"],
                index["by_kind"],
                index["reason"],
                index["trace_id"],
                index["created_at"],
            ),
        )
        connection.commit()


def _content_digest(world: World, manifest_id: str) -> str:
    manifest = world.operator.resolve(manifest_id)
    digest = manifest.content_ref.removeprefix("sha256:")
    path = world.data_dir / "blobs" / f"{digest}.json"
    retained = path.read_text(encoding="utf-8")
    assert hashlib.sha256(retained.encode("utf-8")).hexdigest() == digest
    return digest


def _prepared_path(world: World, prepared_id: str) -> Path:
    digest = prepared_id.removeprefix("sp://prepared-index/")
    instance_digest = hashlib.sha256(b"handbook-kb").hexdigest()
    return (
        world.data_dir
        / "instances"
        / instance_digest
        / "indexes"
        / digest
        / "vectors.json"
    )


def _verified_prepared_payload(world: World, prepared_id: str) -> dict:
    digest = prepared_id.removeprefix("sp://prepared-index/")
    retained = (
        _prepared_path(world, prepared_id).read_text(encoding="utf-8").rstrip("\n")
    )
    assert hashlib.sha256(retained.encode("utf-8")).hexdigest() == digest
    payload = json.loads(retained)
    assert isinstance(payload, dict)
    return payload


def _assert_exact_release(world: World, release: object) -> None:
    assert getattr(release, "role") == "release"
    state = getattr(release, "state")
    kb = _instance_manifest(world, "handbook-kb")
    profile = _instance_manifest(world, "demo-workspace")
    index = _index_row(world)
    assert state["runnable"] == "handbook-agent"
    assert state["content"] == [kb, profile]
    assert world.operator.resolve(state["resolution"]).role == "resolution"
    assert state["prepared_index"] == {
        "name": "default",
        "id": index["prepared_id"],
        "resolution": index["resolution_id"],
        "instance_version": kb,
        "dimensions": index["dimensions"],
        "prepared_digest": index["prepared_id"].removeprefix("sp://prepared-index/"),
        "knowledge_base_digest": _content_digest(world, kb),
    }
    assert all(material.location is None for material in getattr(release, "materials"))
    assert {material.digest for material in getattr(release, "materials")} == {
        state["prepared_index"]["prepared_digest"],
        state["prepared_index"]["knowledge_base_digest"],
    }
    encoded = getattr(release, "canonical_json")()
    assert index["storage_ref"] not in encoded
    assert "content_ref" not in encoded
    assert "storage_ref" not in encoded


def _mint_release_resolution(
    world: World,
    runnable: Any,
    *,
    profile: str,
    values: dict[str, Any] | None,
) -> object:
    profile_manifest = _instance_manifest(world, profile)
    profile_version = world.operator.resolve(profile_manifest)
    profile_resolution = world.operator.resolve(profile_version.birth_resolution)
    # The candidate is configured against the KB the profile binds, at that
    # instance's current version — exactly what serving and sealing do.
    born_against = world.operator.resolve(profile_resolution.uses["kb"])
    return runnable.configure(
        values={**profile_resolution.submitted, **(values or {})},
        uses={"kb": world.operator.instances.select(born_against.ref)},
    ).resolution


def _evaluated_release(world: World):
    _source, runnable, _empty, test_set = _admit_one_golden(world)
    judge = world.operator.runnables.register(
        "handbook-judge", space=handbook_judge_space, scope=sp.ROOT
    )
    evaluation = runnable.evaluate(
        target_values=TARGET_VALUES,
        test_set_version=test_set.id,
        judge=judge,
        judge_values=None,
        profile="demo-workspace",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    release = world.operator.runnable(
        "handbook-agent", space=handbook_agent_space
    ).seal(
        profile="demo-workspace",
        values=TARGET_VALUES,
        reason="seal the evaluated candidate",
    )
    assert release.state["resolution"] == evaluation.target_resolution
    return runnable, release, evaluation


def _ship(world: World, *, name: str = "demo-prod"):
    runnable, release, evaluation = _evaluated_release(world)
    decision = world.agent.propose_live(
        name=name,
        release=release.id,
        evidence=[evaluation.trace_id],
        reason="propose the evaluated release",
    )
    world.operator.decide(
        decision.id, option="set-live", reason="ship the evaluated release"
    )
    return runnable, release, evaluation, decision


def _ask_live(world: World, runnable: object, *, deployment: str = "demo-prod"):
    return runnable.ask_live(
        deployment=deployment,
        question="What service credit does the SLA runbook specify?",
        end_user_id="slice5-integrity-test",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )


def test_k1_human_seals_configured_runnable_as_release(memory_world: World) -> None:
    world = memory_world
    _prepare_handbook_world(world)
    runnable = world.operator.runnable("handbook-agent", space=handbook_agent_space)
    _mint_release_resolution(
        world, runnable, profile="demo-workspace", values=TARGET_VALUES
    )

    first = runnable.seal(
        profile="demo-workspace",
        values=TARGET_VALUES,
        reason="seal the exact handbook candidate",
    )
    repeated = runnable.seal(
        profile="demo-workspace",
        values=TARGET_VALUES,
        reason="seal the exact handbook candidate",
    )

    assert first.id == repeated.id
    _assert_exact_release(world, first)
    assert first.state["reason"] == "seal the exact handbook candidate"

    changed_values = {**TARGET_VALUES, "retrieval_limit": 2}
    _mint_release_resolution(
        world, runnable, profile="demo-workspace", values=changed_values
    )
    changed_config = runnable.seal(
        profile="demo-workspace",
        values=changed_values,
        reason="seal a different configured candidate",
    )
    assert changed_config.id != first.id

    changed_reason = runnable.seal(
        profile="demo-workspace",
        values=TARGET_VALUES,
        reason="record a distinct sealing reason",
    )
    assert changed_reason.id != first.id
    assert changed_reason.state["reason"] == "record a distinct sealing reason"

    with pytest.raises(AuthorizationRefused, match="human"):
        world.agent.runnable("handbook-agent", space=handbook_agent_space).seal(
            profile="demo-workspace",
            values=TARGET_VALUES,
            reason="agent attempts to seal",
        )


def test_k1_atomic_seal_never_mixes_kb_and_prepared_index_snapshots(
    memory_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = memory_world
    _prepare_handbook_world(world)
    manifest_a = _instance_manifest(world, "handbook-kb")
    index_a = _index_row(world)
    run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="race addition.pdf",
        content=text_pdf_bytes(["A concurrent retained runbook page."]),
        meta={"station": "Ops"},
        reason="prepare projection B before the deterministic race",
        bridge=world.bridge,
    )
    manifest_b = _instance_manifest(world, "handbook-kb")
    index_b = _index_row(world)
    _set_current_projection(world, manifest_a, index_a)
    runnable = world.operator.runnable("handbook-agent", space=handbook_agent_space)
    _mint_release_resolution(
        world, runnable, profile="demo-workspace", values=TARGET_VALUES
    )

    mutation_done = threading.Event()
    mutation_begin_entered = threading.Event()
    first_generation: TransactionGeneration | None = None
    first_query_complete = False
    final_seen = False
    competitor_committed_before_final = False

    def advance_projection(
        in_transaction: bool, generation: TransactionGeneration | None, sql: str
    ) -> None:
        nonlocal first_generation, first_query_complete

        def mutate() -> None:
            _set_current_projection(
                world,
                manifest_b,
                index_b,
                begin_entered=mutation_begin_entered,
            )
            mutation_done.set()

        threading.Thread(target=mutate, daemon=True).start()
        assert mutation_begin_entered.wait(timeout=5)
        first_generation = generation
        first_query_complete = (
            "instances" in sql.lower() and "kb_indexes" in sql.lower()
        )
        if in_transaction:
            assert not mutation_done.is_set()
        else:
            assert mutation_done.wait(timeout=5)

    def final_source_read(
        in_transaction: bool,
        generation: TransactionGeneration | None,
        _sql: str,
    ) -> None:
        nonlocal final_seen, competitor_committed_before_final
        final_seen = True
        competitor_committed_before_final = mutation_done.is_set()
        if not competitor_committed_before_final:
            assert in_transaction
            assert generation == first_generation

    def source_or_index_read(sql: str, parameters: Any) -> bool:
        lowered = sql.lower()
        return (
            sql.lstrip().upper().startswith("SELECT")
            and ("instances" in lowered or "kb_indexes" in lowered)
            and "handbook-kb" in parameters
        )

    def transaction_closed_before_final(
        _generation: TransactionGeneration | None,
    ) -> None:
        assert mutation_done.wait(timeout=5)

    def first_kb_state_read(sql: str, parameters: Any) -> bool:
        lowered = sql.lower()
        return (
            sql.lstrip().upper().startswith("SELECT")
            and ("instances" in lowered or "kb_indexes" in lowered)
            and "handbook-kb" in parameters
        )

    with _in_process_gate(
        world,
        monkeypatch,
        predicate=first_kb_state_read,
        after_select=advance_projection,
        final_predicate=source_or_index_read,
        after_final=final_source_read,
        after_early_close=transaction_closed_before_final,
    ) as url:
        gate = Gate(sp.connect(url), session_credential(world.operator))
        runnable = gate.runnable("handbook-agent", space=handbook_agent_space)
        try:
            release = runnable.seal(
                profile="demo-workspace",
                values=TARGET_VALUES,
                reason="deterministic atomic composition race",
            )
        except SpError as error:
            assert "stale" in str(error) or "changed" in str(error)
        else:
            pair = (
                release.state["content"][0],
                release.state["prepared_index"]["id"],
            )
            if competitor_committed_before_final:
                assert pair == (manifest_b, index_b["prepared_id"])
            else:
                assert first_query_complete or final_seen
                assert pair == (manifest_a, index_a["prepared_id"])
            payload = _verified_prepared_payload(
                world, release.state["prepared_index"]["id"]
            )
            assert payload["instance_version"] == release.state["content"][0]
        assert first_query_complete or final_seen
    assert mutation_done.wait(timeout=5)
    assert _instance_manifest(world, "handbook-kb") == manifest_b


def test_k1_prepared_artifact_change_changes_release_identity(
    memory_world: World,
) -> None:
    world = memory_world
    _prepare_handbook_world(world)
    runnable = world.operator.runnable("handbook-agent", space=handbook_agent_space)
    _mint_release_resolution(
        world, runnable, profile="demo-workspace", values=TARGET_VALUES
    )
    before = runnable.seal(
        profile="demo-workspace", values=TARGET_VALUES, reason="seal local-a default"
    )
    world.operator.runnables.register(
        "page-index", space=page_index_space, scope=sp.ROOT
    )
    add_index(
        world.operator.instances.select("knowledge-base/handbook-kb"),
        using="page-index",
        name="default",
        values={"embedder": "local-b"},
        reason="replace only the named preparation",
        bridge=world.bridge,
    )
    after = runnable.seal(
        profile="demo-workspace", values=TARGET_VALUES, reason="seal local-b default"
    )

    assert before.state["content"] == after.state["content"]
    assert before.state["resolution"] == after.state["resolution"]
    assert before.state["prepared_index"]["id"] != after.state["prepared_index"]["id"]
    assert before.id != after.id


def test_k2_memory_release_material_digest_counterpart(memory_world: World) -> None:
    world = memory_world
    runnable = world.operator.runnable("handbook-agent", space=handbook_agent_space)
    _mint_release_resolution(
        world, runnable, profile="demo-workspace", values=TARGET_VALUES
    )
    release = runnable.seal(
        profile="demo-workspace",
        values=TARGET_VALUES,
        reason="retain exact bytes for the cheap integrity counterpart",
    )
    prepared = _prepared_path(world, release.state["prepared_index"]["id"])
    expected = release.state["prepared_index"]["prepared_digest"]
    retained = prepared.read_text(encoding="utf-8").rstrip("\n")
    assert hashlib.sha256(retained.encode()).hexdigest() == expected

    prepared.write_text(retained + "corrupt", encoding="utf-8")

    assert hashlib.sha256(prepared.read_bytes()).hexdigest() != expected


@pytest.mark.acceptance
def test_k2_live_read_refuses_corrupt_prepared_index_bytes(world: World) -> None:
    runnable, release, _evaluation, _decision = _ship(world)
    assert _ask_live(world, runnable).resolution == release.state["resolution"]
    index = _index_row(world, release.state["prepared_index"]["name"])
    assert index["prepared_id"] == release.state["prepared_index"]["id"]
    path = _prepared_path(world, release.state["prepared_index"]["id"])
    path.write_text('{"vectors":[]}\n', encoding="utf-8")

    with pytest.raises(Conflict, match="digest|corrupt"):
        _ask_live(world, runnable)


@pytest.mark.acceptance
def test_k2_live_read_refuses_corrupt_pinned_kb_bytes(world: World) -> None:
    runnable, release, _evaluation, _decision = _ship(world)
    kb = world.operator.resolve(release.state["content"][0])
    path = world.data_dir / "blobs" / f"{kb.content_ref.removeprefix('sha256:')}.json"
    path.write_text('{"documents":[]}\n', encoding="utf-8")

    with pytest.raises(Conflict, match="digest|corrupt"):
        _ask_live(world, runnable)


@pytest.mark.acceptance
def test_k2_live_read_refuses_missing_prepared_bytes(world: World) -> None:
    runnable, release, _evaluation, _decision = _ship(world)
    _prepared_path(world, release.state["prepared_index"]["id"]).unlink()
    with pytest.raises(Conflict, match="missing|not retained"):
        _ask_live(world, runnable)


@pytest.mark.acceptance
def test_k2_live_read_refuses_missing_pinned_kb_bytes(world: World) -> None:
    runnable, release, _evaluation, _decision = _ship(world)
    kb = world.operator.resolve(release.state["content"][0])
    (
        world.data_dir / "blobs" / f"{kb.content_ref.removeprefix('sha256:')}.json"
    ).unlink()
    with pytest.raises(Conflict, match="missing|not retained"):
        _ask_live(world, runnable)


@pytest.mark.acceptance
def test_k2_digest_valid_preparation_with_wrong_kb_composition_refuses(
    world: World,
) -> None:
    runnable, release_a, _evaluation = _evaluated_release(world)
    kb_a = release_a.state["content"][0]
    run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="composition B.pdf",
        content=text_pdf_bytes(["A distinct retained KB B preparation."]),
        meta={"station": "Ops"},
        reason="prepare a digest-valid artifact for KB B",
        bridge=world.bridge,
    )
    kb_b = _instance_manifest(world, "handbook-kb")
    index_b = _index_row(world)
    assert kb_b != kb_a
    payload_b = _verified_prepared_payload(world, index_b["prepared_id"])
    assert payload_b["instance_version"] == kb_b

    state = json.loads(json.dumps(release_a.state))
    state["prepared_index"] = {
        "name": "default",
        "id": index_b["prepared_id"],
        "resolution": index_b["resolution_id"],
        "instance_version": kb_b,
        "dimensions": index_b["dimensions"],
        "prepared_digest": index_b["prepared_id"].removeprefix("sp://prepared-index/"),
        "knowledge_base_digest": _content_digest(world, kb_a),
    }
    store = GateStore(world.data_dir)
    operator = store.actor_for_token(raw_api_key(world.operator))
    assert operator is not None
    mismatched = store.mint_manifest(
        subject=release_a.subject,
        role="release",
        state=state,
        materials=[
            MaterialReference(
                name="prepared-index",
                digest=state["prepared_index"]["prepared_digest"],
            ),
            MaterialReference(
                name="knowledge-base",
                digest=state["prepared_index"]["knowledge_base_digest"],
            ),
        ],
        provenance=release_a.provenance,
        principal=operator.id,
        authorization_decision=release_a.authorization_decision,
        policy_version=release_a.policy_version,
    )
    transition = store.propose_transition(
        operator,
        act="deployments.set-live",
        subject="mismatched-composition",
        proposal={
            "current_release": None,
            "proposed_release": mismatched.id,
            "evidence": [],
        },
        from_manifest=None,
        to_manifest=mismatched.id,
        reason="install an attacked release for live-read validation",
    )
    store.apply_decision(
        operator,
        decision_id=transition.id,
        option="set-live",
        reason="install attacked release",
    )

    with pytest.raises(Conflict, match="composition|instance version|knowledge base"):
        _ask_live(world, runnable, deployment="mismatched-composition")


def _forged_evaluation_trace(world: World, evaluation: object) -> str:
    original = evaluation.cases[0]
    forged = EvaluationCase(
        **{
            **original.model_dump(mode="json"),
            "question": "A forged question not present in the answer trace",
            "actual_answer": "A forged answer not present in the answer trace",
        }
    )
    aggregates = world.bridge.evaluation_aggregates(
        [forged], metrics=evaluation.metrics
    )
    aggregate = aggregates[0]
    with world.bridge.stamp(
        "handbook-agent.evaluation",
        resolution=evaluation.target_resolution,
        content=[evaluation.test_set_version],
        inputs={"case_ids": aggregate.case_ids},
        judge_resolution=evaluation.judge_resolution,
    ) as root:
        with world.bridge.stamp(
            "handbook-agent.evaluation.result",
            resolution=evaluation.target_resolution,
            content=[evaluation.test_set_version],
            inputs={"case_ids": aggregate.case_ids},
            judge_resolution=evaluation.judge_resolution,
        ) as result:
            result.set_attribute(
                "sp.evaluation.cases",
                json.dumps([forged.model_dump(mode="json")], sort_keys=True),
            )
            result.set_attribute(
                "sp.evaluation.aggregate",
                json.dumps(
                    [item.model_dump(mode="json") for item in aggregates],
                    sort_keys=True,
                ),
            )
        trace_id = format(root.get_span_context().trace_id, "032x")
    assert world.bridge.evaluation(trace_id).cases == [forged]
    return trace_id


def _variant_release(
    world: World,
    runnable: object,
    evaluation: object,
    values: dict,
    *,
    reason: str | None = None,
):
    judge = world.operator.runnable("handbook-judge", space=handbook_judge_space)
    variant_evaluation = runnable.evaluate(
        target_values=values,
        test_set_version=evaluation.test_set_version,
        judge=judge,
        judge_values=None,
        profile="demo-workspace",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    release = world.operator.runnable(
        "handbook-agent", space=handbook_agent_space
    ).seal(
        profile="demo-workspace",
        values=values,
        reason=reason or f"seal variant {values!r}",
    )
    assert release.state["resolution"] == variant_evaluation.target_resolution
    return release, variant_evaluation


@pytest.mark.acceptance
def test_k3_live_proposal_is_exact_evidence_bound_and_granted(world: World) -> None:
    runnable, release, evaluation = _evaluated_release(world)
    repeated_release, second_evaluation = _variant_release(
        world,
        runnable,
        evaluation,
        TARGET_VALUES,
        reason="seal the evaluated candidate",
    )
    assert repeated_release.id == release.id
    evidence = [second_evaluation.trace_id, evaluation.trace_id]
    decision = world.agent.propose_live(
        name="demo-prod",
        release=release.id,
        evidence=evidence,
        reason="propose the evaluated release",
    )

    assert decision.act == "deployments.set-live"
    assert decision.status == "pending"
    assert decision.from_manifest is None
    assert decision.to_manifest == release.id
    assert isinstance(decision.proposal, SetLiveProposal)
    assert decision.proposal.model_dump(mode="json") == {
        "current_release": None,
        "proposed_release": release.id,
        "evidence": evidence,
    }
    store = GateStore(world.data_dir)
    agent = store.actor_for_token(raw_api_key(world.agent))
    assert agent is not None
    grant = store.authorize(
        agent,
        act="deployments.propose-live",
        subject="demo-prod",
        resource_type="transition",
    )
    assert (
        decision.proposal_authorization_decision
        == grant.context["authorization_decision_id"]
    )
    assert decision.proposal_policy_version == grant.context["policy_version"]

    profile = _instance_manifest(world, "demo-workspace")
    with pytest.raises(Conflict, match="release"):
        world.agent.propose_live(
            name="not-a-release",
            release=profile,
            evidence=[evaluation.trace_id],
            reason="attempt a non-release target",
        )
    with pytest.raises(Conflict, match="trace|evidence|Phoenix"):
        world.agent.propose_live(
            name="fabricated-evidence",
            release=release.id,
            evidence=["0" * 32],
            reason="attempt fabricated evidence",
        )
    with pytest.raises(Conflict, match="evidence|one or more|empty"):
        world.agent.propose_live(
            name="empty-evidence",
            release=release.id,
            evidence=[],
            reason="attempt evidence-free proposal",
        )
    forged = _forged_evaluation_trace(world, evaluation)
    with pytest.raises(Conflict, match="answer trace|question|answer"):
        world.agent.propose_live(
            name="forged-evidence",
            release=release.id,
            evidence=[forged],
            reason="attempt self-consistent forged evaluation evidence",
        )

    _other_release, other_evaluation = _variant_release(
        world,
        runnable,
        evaluation,
        {**TARGET_VALUES, "retrieval_limit": 2},
    )
    assert other_evaluation.target_resolution != evaluation.target_resolution
    with pytest.raises(Conflict, match="target resolution|resolution"):
        world.agent.propose_live(
            name="wrong-resolution-evidence",
            release=release.id,
            evidence=[other_evaluation.trace_id],
            reason="attempt evidence for a different configured target",
        )

    run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="newer evidence.pdf",
        content=text_pdf_bytes(["A newer KB version changes only retained content."]),
        meta={"station": "Ops"},
        reason="advance content after release A",
        bridge=world.bridge,
    )
    newer_content_evaluation = runnable.evaluate(
        target_values=TARGET_VALUES,
        test_set_version=evaluation.test_set_version,
        judge=world.operator.runnable("handbook-judge", space=handbook_judge_space),
        judge_values=None,
        profile="demo-workspace",
        bridge=world.bridge,
        model_provider=BoundaryModelProvider(None),
    )
    # The knowledge base is part of the configured identity now, so the same
    # recipe over a NEWER corpus is a different recorded identity: newer
    # content can no longer wear the identity a release was sealed with.
    assert newer_content_evaluation.target_resolution != evaluation.target_resolution
    assert (
        newer_content_evaluation.cases[0].answer_content
        != evaluation.cases[0].answer_content
    )
    with pytest.raises(Conflict, match="content|knowledge base|profile|resolution"):
        world.agent.propose_live(
            name="wrong-content-evidence",
            release=release.id,
            evidence=[newer_content_evaluation.trace_id],
            reason="attempt same-resolution evidence over newer content",
        )


@pytest.mark.acceptance
def test_k3_current_fold_and_proposal_bind_are_atomic(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    runnable, release_a, evaluation_a = _evaluated_release(world)
    release_b, evaluation_b = _variant_release(
        world,
        runnable,
        evaluation_a,
        {**TARGET_VALUES, "retrieval_limit": 2},
    )
    release_c, evaluation_c = _variant_release(
        world,
        runnable,
        evaluation_a,
        {**TARGET_VALUES, "use_citations": True},
    )

    name = "atomic-proposal"
    first = world.agent.propose_live(
        name=name,
        release=release_a.id,
        evidence=[evaluation_a.trace_id],
        reason="establish release A",
    )
    world.operator.decide(first.id, option="set-live", reason="apply release A")
    advance = world.agent.propose_live(
        name=name,
        release=release_b.id,
        evidence=[evaluation_b.trace_id],
        reason="prepare A to B",
    )
    apply_done = threading.Event()
    apply_begin_entered = threading.Event()
    first_generation: TransactionGeneration | None = None
    final_seen = False
    competitor_committed_before_final = False
    apply_error: list[BaseException] = []
    competitor = GateStore(world.data_dir)
    operator = competitor.actor_for_token(raw_api_key(world.operator))
    assert operator is not None

    def direct_connect() -> sqlite3.Connection:
        connection = sqlite3.connect(world.data_dir / "gate.db", timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=30000")
        connection.set_trace_callback(
            lambda sql: (
                apply_begin_entered.set()
                if sql.strip().upper() == "BEGIN IMMEDIATE"
                else None
            )
        )
        return connection

    competitor.connect = direct_connect  # type: ignore[method-assign]
    # The store pools connections: drop the ones it opened before the swap so
    # every connection the race runs on carries the trace callback.
    competitor.close()

    def apply_advance(
        in_transaction: bool,
        generation: TransactionGeneration | None,
        _sql: str,
    ) -> None:
        nonlocal first_generation

        def apply() -> None:
            try:
                competitor.apply_decision(
                    operator,
                    decision_id=advance.id,
                    option="set-live",
                    reason="race A to B",
                )
            except BaseException as error:
                apply_error.append(error)
            finally:
                apply_done.set()

        threading.Thread(target=apply, daemon=True).start()
        assert apply_begin_entered.wait(timeout=5)
        first_generation = generation
        if in_transaction:
            assert not apply_done.is_set()
        else:
            assert apply_done.wait(timeout=5)

    def candidate_insert(sql: str, parameters: Any) -> bool:
        return (
            sql.lstrip().upper().startswith("INSERT INTO DECISIONS")
            and name in parameters
        )

    def inserted_candidate(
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

    def transaction_closed_before_insert(
        _generation: TransactionGeneration | None,
    ) -> None:
        assert apply_done.wait(timeout=5)

    def deployment_fold(sql: str, parameters: Any) -> bool:
        return (
            sql.lstrip().upper().startswith("SELECT")
            and "deployments.set-live" in sql.lower()
            and name in parameters
        )

    candidate = None
    with _in_process_gate(
        world,
        monkeypatch,
        predicate=deployment_fold,
        after_select=apply_advance,
        final_predicate=candidate_insert,
        after_final=inserted_candidate,
        after_early_close=transaction_closed_before_insert,
    ) as url:
        agent = Gate(sp.connect(url), session_credential(world.agent))
        try:
            candidate = agent.propose_live(
                name=name,
                release=release_c.id,
                evidence=[evaluation_c.trace_id],
                reason="deterministic proposal binding race",
            )
        except SpError as error:
            assert "stale" in str(error) or "changed" in str(error)

    assert apply_done.wait(timeout=5)
    assert apply_error == []
    assert final_seen or candidate is None
    assert world.operator.resolve(name).id == release_b.id
    if candidate is not None:
        assert isinstance(candidate.proposal, SetLiveProposal)
        assert candidate.proposal.current_release == candidate.from_manifest
        assert candidate.to_manifest == release_c.id
        if competitor_committed_before_final:
            assert candidate.from_manifest == release_b.id
        else:
            assert candidate.from_manifest == release_a.id


@pytest.mark.acceptance
def test_k4_restart_authority_reapply_wrong_act_and_stale_refuse_before_mutation(
    world: World, gate_server: InProcessGateServer
) -> None:
    runnable, release_a, evaluation_a = _evaluated_release(world)
    initial = world.agent.propose_live(
        name="restart-prod",
        release=release_a.id,
        evidence=[evaluation_a.trace_id],
        reason="retain proposal before restart",
    )
    with pytest.raises(
        AuthorizationRefused, match="actor .*deployments.set-live.*missing"
    ):
        world.agent.decide(
            initial.id, option="set-live", reason="agent attempts live apply"
        )
    assert (
        next(
            item for item in world.operator.decisions.list() if item.id == initial.id
        ).status
        == "pending"
    )

    restarted = gate_server.mount(
        world.data_dir,
        phoenix_url=world.phoenix.url,
        phoenix_project=world.bridge.project_name,
        phoenix_api_key=world.phoenix.dan.api_key,
    )
    fresh_sp = sp.connect(restarted.url)
    try:
        operator = Gate(fresh_sp, session_credential(world.operator))
        agent = Gate(fresh_sp, session_credential(world.agent))
        operator.decide(
            initial.id, option="set-live", reason="apply after Gate restart"
        )
        applied = next(
            item for item in operator.decisions.list() if item.id == initial.id
        )
        assert applied.status == "resolved"
        assert isinstance(applied.application, TransitionReceipt)
        assert applied.application.from_manifest is None
        assert applied.application.to_manifest == release_a.id
        assert operator.resolve("restart-prod").id == release_a.id

        with pytest.raises(Conflict, match="already resolved"):
            operator.decide(initial.id, option="set-live", reason="attempt reapply")

        golden = _park_golden(
            agent,
            operator,
            instance="handbook-goldens",
            source_trace_id=evaluation_a.cases[0].answer_trace_id,
            expected_answer="A wrong-act decision must not ship.",
            reason="create a retained non-live decision",
        )
        with pytest.raises(Conflict, match="set-live|wrong act"):
            operator.decide(
                golden.id, option="set-live", reason="attempt wrong decision act"
            )
        assert (
            next(
                item for item in operator.decisions.list() if item.id == golden.id
            ).status
            == "pending"
        )

        release_b, evaluation_b = _variant_release(
            world,
            runnable,
            evaluation_a,
            {**TARGET_VALUES, "retrieval_limit": 2},
        )
        release_c, evaluation_c = _variant_release(
            world,
            runnable,
            evaluation_a,
            {**TARGET_VALUES, "use_citations": True},
        )
        to_b = agent.propose_live(
            name="restart-prod",
            release=release_b.id,
            evidence=[evaluation_b.trace_id],
            reason="bind A to B",
        )
        stale_to_c = agent.propose_live(
            name="restart-prod",
            release=release_c.id,
            evidence=[evaluation_c.trace_id],
            reason="also bind A to C",
        )
        assert to_b.from_manifest == stale_to_c.from_manifest == release_a.id
        operator.decide(to_b.id, option="set-live", reason="move deployment to B")
        manifests_before = len(
            sqlite3.connect(world.data_dir / "gate.db")
            .execute("SELECT id FROM manifests")
            .fetchall()
        )
        with pytest.raises(StaleSubject, match="stale"):
            operator.decide(
                stale_to_c.id, option="set-live", reason="attempt stale A to C"
            )
        assert operator.resolve("restart-prod").id == release_b.id
        assert (
            next(
                item for item in operator.decisions.list() if item.id == stale_to_c.id
            ).status
            == "pending"
        )
        with sqlite3.connect(world.data_dir / "gate.db") as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
                == manifests_before
            )
    finally:
        fresh_sp.close()
        restarted.terminate()
        restarted.wait(timeout=10)
