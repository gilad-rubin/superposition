from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import sqlite3
from dataclasses import dataclass

import pytest
from hypster import HP
from projects.handbook_demo import load_serving_profile, split_serving_profile
from projects.handbook_demo.store import KnowledgeBaseStore

import sp
import sp.store._core as store_core
from sp.bridge import PhoenixBridge
from sp.gate import init_gate
from sp.records import AnswerTrace, Evaluation, EvaluationCase, MetricCell
from sp.store import SCHEMA_VERSION, GateRefusal, GateStore
from tests.test_slice4 import memory_golden_handbook_world, memory_world

# Fixtures re-exported for pytest collection; the names double as test
# parameters below, which is the fixture pattern, not a redefinition.
__all__ = ["memory_golden_handbook_world", "memory_world"]


COMPAT_OPTIONS = ["retained", "retired"]


def _rewind_schema(connection: sqlite3.Connection, version: str) -> None:
    """Make a fresh store look like a genuine on-disk store at ``version``.

    Version metadata alone is not enough once a migration adds a column or a
    table: schema 15 added ``scopes.retired_at``, schema 16 added
    ``grants.attributes``, schema 17 added ``instances.retired_at``, schema 18
    added ``act_policies.four_eyes`` and schema 19 added the
    ``instance_aliases`` table, so a rewind below any of them must take it
    away too — otherwise the ALTER/CREATE replays over something already
    there, and the fixture stops describing any store that ever existed.
    """
    connection.execute(
        "UPDATE meta SET value=? WHERE key='schema_version'", (version,)
    )
    if int(version) < 19:
        connection.execute("DROP TABLE instance_aliases")
    if int(version) < 18:
        connection.execute("ALTER TABLE act_policies DROP COLUMN four_eyes")
    if int(version) < 17:
        connection.execute("ALTER TABLE instances DROP COLUMN retired_at")
    if int(version) < 16:
        connection.execute("ALTER TABLE grants DROP COLUMN attributes")
    if int(version) < 15:
        connection.execute("ALTER TABLE scopes DROP COLUMN retired_at")


@dataclass
class CompatRuntime:
    mode: str
    input_signature = {"value": "str"}


def compat_space(hp: HP) -> CompatRuntime:
    return CompatRuntime(hp.select(COMPAT_OPTIONS, name="mode", default=COMPAT_OPTIONS[0], options_only=True))


def test_f1_compat_report_names_only_the_retired_option(memory_world) -> None:
    runnable = memory_world.operator.runnables.register(
        "compat-demo", space=compat_space, scope="sp://scope/root"
    )
    old = runnable.configure(values={"mode": "retired"}).resolution
    COMPAT_OPTIONS.remove("retired")
    try:
        report = runnable.compat_report(old.id)
    finally:
        COMPAT_OPTIONS.append("retired")
    assert [(item.key, item.status) for item in report.verdicts] == [("mode", "issue")]
    assert report.savedFp == old.effective_fingerprint


def _case(*, population: str, a: bool, b: bool) -> EvaluationCase:
    return EvaluationCase(
        golden_id=f"case-{population}-{a}-{b}", question="q", expected_answer="e", actual_answer="a",
        metrics=[MetricCell(metric="A", passed=a, explanation="A"), MetricCell(metric="B", passed=b, explanation="B")],
        answer_trace_id="trace", target_resolution="resolution", answer_content=[], population=population,
    )


def test_f3_f4_metric_vectors_and_production_rows_stay_separate() -> None:
    curated = [_case(population="curated", a=True, b=False)]
    before = PhoenixBridge.evaluation_aggregates(curated, metrics=["A", "B"])
    after = PhoenixBridge.evaluation_aggregates(
        [*curated, _case(population="production", a=False, b=True)], metrics=["A", "B"]
    )
    assert before == after
    assert [(item.metric, item.passed) for item in after] == [("A", 1), ("B", 0)]


def test_f3_comparison_selects_each_metric_truthfully(memory_world) -> None:
    runnable = memory_world.operator.runnables.register(
        "metric-compare", space=compat_space, scope="sp://scope/root"
    )
    before_resolution = runnable.configure(values={"mode": "retained"}).resolution
    after_resolution = runnable.configure(values={"mode": "retired"}).resolution
    before_case = _case(population="curated", a=False, b=True).model_copy(update={"target_resolution": before_resolution.id})
    after_case = _case(population="curated", a=True, b=False).model_copy(update={"golden_id": before_case.golden_id, "target_resolution": after_resolution.id})
    def evaluation(trace: str, resolution: str, case: EvaluationCase) -> Evaluation:
        aggregates = PhoenixBridge.evaluation_aggregates([case], metrics=["A", "B"])
        return Evaluation(trace_id=trace, target_resolution=resolution, test_set_version="test-set", judge_resolution="judge", metrics=["A", "B"], cases=[case], aggregates=aggregates)
    baseline = evaluation("before", before_resolution.id, before_case)
    candidate = evaluation("after", after_resolution.id, after_case)
    assert memory_world.operator.compare_evaluations(baseline, candidate, metric="A").cases[0].movement == "improved"
    assert memory_world.operator.compare_evaluations(baseline, candidate, metric="B").cases[0].movement == "regressed"


def test_f2_approve_uses_decider_edits_and_retire_requires_reason(memory_world) -> None:
    store = GateStore(memory_world.data_dir)
    agent = next(actor for actor in store.list_actors() if actor.role == "agent")
    expert = next(actor for actor in store.list_actors() if actor.role == "expert")
    kb_name, profile_values = split_serving_profile(load_serving_profile())
    memory_world.expert.instances.create(scope="sp://scope/root", kind="test-set", name="handbook-goldens", using="handbook-agent", values=profile_values, uses={"kb": memory_world.expert.instances.select(f"knowledge-base/{kb_name}")}, reason="birth wave 7 test set")
    answer = AnswerTrace(trace_id="wave7-run", question="draft question", answer="observed", resolution=memory_world.operator.list_resolutions()[0].id, content=[])
    with pytest.raises(GateRefusal) as parked:
        store.propose_golden(agent, instance="handbook-goldens", answer=answer, expected_answer="draft expected", reason="propose case")
    decision = store.get_decision(parked.value.context["access_request"]["id"])
    applied = memory_world.expert.instances.select("test-set/handbook-goldens").decide(
        decision.id, option="approve", reason="approve edited case",
        edits={"question": "edited question", "expected_answer": "edited expected"},
    )
    admitted = memory_world.expert.test_set(applied.id).goldens[-1]
    assert (admitted.question, admitted.expected_answer) == ("edited question", "edited expected")
    assert admitted.origin.model_dump() == {"kind": "run", "run": "wave7-run"}

    with pytest.raises(ValueError, match="requires a reason"):
        store.retire_golden(
            expert,
            instance="handbook-goldens",
            golden_id=admitted.id,
            reason="",
            selection=memory_world.expert.instances.select(
                "test-set/handbook-goldens"
            ).write_pin,
        )
    retired_version = memory_world.expert.instances.select(
        "test-set/handbook-goldens"
    ).retire_case(admitted.id, reason="case is obsolete")
    assert memory_world.expert.test_set(retired_version.id).goldens == []


def test_f5_chain_reports_the_exact_edited_manifest(memory_world) -> None:
    store = GateStore(memory_world.data_dir)
    assert store.verify_chain().valid
    with sqlite3.connect(store.database) as connection:
        row = connection.execute("SELECT id, body FROM manifests ORDER BY rowid LIMIT 1").fetchone()
        assert row is not None
        connection.execute("UPDATE manifests SET body=? WHERE id=?", (row[1] + " ", row[0]))
    broken = store.verify_chain()
    assert not broken.valid
    assert broken.first_break == row[0]


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("actors", "expires_at"),
        ("grants", "expires_at"),
        ("grants", "attributes"),
        ("runnables", "under"),
        ("manifests", "predecessor_digest"),
        ("scopes", "retired_at"),
        ("instances", "retired_at"),
        ("act_policies", "four_eyes"),
        # SQLite refuses to drop `alias` (half the primary key) and `name`
        # (named in the foreign key), so `created_at` is this table's
        # droppable witness — the validator requires all three.
        ("instance_aliases", "created_at"),
    ],
)
def test_store_refuses_schema_missing_required_column(
    tmp_path, table: str, column: str
) -> None:
    init_gate(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    with pytest.raises(
        RuntimeError,
        match=rf"incompatible store schema.*{table}\.{column}",
    ):
        GateStore(tmp_path)


def test_fresh_store_records_current_schema_birth_and_reopens_without_migration(
    tmp_path,
) -> None:
    init_gate(tmp_path, operator="maya")

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone() == (SCHEMA_VERSION,)
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [(None, SCHEMA_VERSION)]

    GateStore(tmp_path)
    GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [(None, SCHEMA_VERSION)]


def test_previous_schema_migrates_once_and_retains_gate_facts(tmp_path) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    retained = store.mint_manifest(
        subject="migration-witness",
        role="resolution",
        state={"mode": "retained"},
        materials=[],
        provenance=[],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        preserved = {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in ("actors", "grants", "manifests")
        }
        _rewind_schema(connection, "9")
        connection.execute("DROP TABLE schema_migrations")
        connection.commit()

    GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone() == (SCHEMA_VERSION,)
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            ("9", "10"),
            ("10", "11"),
            ("11", "12"),
            ("12", "13"),
            ("13", "14"),
            ("14", "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]
        assert {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in ("actors", "grants", "manifests")
        } == preserved
        assert connection.execute(
            "SELECT 1 FROM manifests WHERE id=?", (retained.id,)
        ).fetchone() == (1,)

    GateStore(tmp_path)
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            ("9", "10"),
            ("10", "11"),
            ("11", "12"),
            ("12", "13"),
            ("13", "14"),
            ("14", "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]


def test_concurrent_startup_migrates_previous_schema_once(tmp_path) -> None:
    init_gate(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        _rewind_schema(connection, "9")
        connection.execute("DROP TABLE schema_migrations")
        connection.commit()

    with ThreadPoolExecutor(max_workers=8) as executor:
        stores = list(executor.map(lambda _: GateStore(tmp_path), range(8)))

    assert len(stores) == 8
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone() == (SCHEMA_VERSION,)
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            ("9", "10"),
            ("10", "11"),
            ("11", "12"),
            ("12", "13"),
            ("13", "14"),
            ("14", "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]


def test_publication_authority_migration_updates_existing_role_bundles(tmp_path) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    expert = store.register_actor(
        bootstrap.actor,
        name="dan",
        kind="human",
        role="expert",
        reason="governance cast",
    )
    agent = store.register_actor(
        bootstrap.actor,
        name="noam",
        kind="agent",
        role="agent",
        reason="governance cast",
    )
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute("DELETE FROM grants WHERE act='instances.publish'")
        connection.execute("DELETE FROM act_policies WHERE act='instances.publish'")
        _rewind_schema(connection, "10")
        connection.execute(
            "UPDATE schema_migrations SET to_version='10' WHERE to_version=?",
            (SCHEMA_VERSION,),
        )
        connection.commit()

    GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT human_hand, version FROM act_policies "
            "WHERE act='instances.publish' AND scope_id=?",
            ("sp://scope/root",),
        ).fetchone() == (0, "1")
        assert connection.execute(
            "SELECT actor_id, effect FROM grants WHERE act='instances.publish' "
            "ORDER BY actor_id"
        ).fetchall() == sorted(
            [
                (bootstrap.actor.id, "perform"),
                (expert.actor.id, "perform"),
                (agent.actor.id, "propose"),
            ]
        )
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            (None, "10"),
            ("10", "11"),
            ("11", "12"),
            ("12", "13"),
            ("13", "14"),
            ("14", "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]


def test_operator_administration_migration_widens_only_existing_operators(
    tmp_path,
) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    expert = store.register_actor(
        bootstrap.actor,
        name="dan",
        kind="human",
        role="expert",
        reason="governance cast",
    )
    agent = store.register_actor(
        bootstrap.actor,
        name="noam",
        kind="agent",
        role="agent",
        reason="governance cast",
    )
    admin_acts = ("actors.list", "actors.permissions")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.executemany(
            "DELETE FROM grants WHERE act=?", ((act,) for act in admin_acts)
        )
        connection.executemany(
            "DELETE FROM act_policies WHERE act=?", ((act,) for act in admin_acts)
        )
        _rewind_schema(connection, "13")
        connection.execute(
            "UPDATE schema_migrations SET to_version='13' WHERE to_version=?",
            (SCHEMA_VERSION,),
        )
        connection.commit()

    GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT act, human_hand FROM act_policies WHERE act IN (?, ?) ORDER BY act",
            admin_acts,
        ).fetchall() == [("actors.list", 0), ("actors.permissions", 0)]
        assert connection.execute(
            "SELECT actor_id, act, effect FROM grants WHERE act IN (?, ?) "
            "ORDER BY actor_id, act",
            admin_acts,
        ).fetchall() == [
            (bootstrap.actor.id, "actors.list", "perform"),
            (bootstrap.actor.id, "actors.permissions", "perform"),
        ]
        assert not connection.execute(
            "SELECT 1 FROM grants WHERE actor_id IN (?, ?) AND act IN (?, ?)",
            (expert.actor.id, agent.actor.id, *admin_acts),
        ).fetchall()
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            (None, "13"),
            ("13", "14"),
            ("14", "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]


def test_scope_retirement_migration_widens_only_existing_operators(
    tmp_path, gate_server
) -> None:
    """A store migrated 14→15 hands its operators the retire verb itself."""
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    expert = store.register_actor(
        bootstrap.actor,
        name="dan",
        kind="human",
        role="expert",
        reason="the migration witness needs a non-operator",
    )
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute("DELETE FROM grants WHERE act='scopes.retire'")
        connection.execute("DELETE FROM act_policies WHERE act='scopes.retire'")
        _rewind_schema(connection, "14")
        connection.execute(
            "UPDATE schema_migrations SET to_version='14' WHERE to_version=?",
            (SCHEMA_VERSION,),
        )
        connection.commit()

    GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT act, human_hand FROM act_policies WHERE act='scopes.retire'"
        ).fetchall() == [("scopes.retire", 0)]
        assert connection.execute(
            "SELECT actor_id, effect FROM grants WHERE act='scopes.retire'"
        ).fetchall() == [(bootstrap.actor.id, "perform")]
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            (None, "14"),
            ("14", "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]

    # The migrated world hands the verb to the operator, and to nobody else.
    process = gate_server.mount(tmp_path)
    world = sp.connect(process.url)
    try:
        maya = world.login(bootstrap.credential)
        assert "scopes.retire" in {
            grant.act for grant in maya.permissions(maya.me.actor.id)
        }
        assert "scopes.retire" not in {
            grant.act for grant in maya.permissions(expert.actor.id)
        }
    finally:
        world.close()
        process.terminate()
        process.wait(timeout=10)


def test_instance_retirement_migration_widens_operators_and_experts(
    tmp_path, gate_server
) -> None:
    """A store migrated 16→17 hands retire to the hands that publish."""
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    expert = store.register_actor(
        bootstrap.actor,
        name="dan",
        kind="human",
        role="expert",
        reason="governance cast",
    )
    agent = store.register_actor(
        bootstrap.actor,
        name="noam",
        kind="agent",
        role="agent",
        reason="governance cast",
    )
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute("DELETE FROM grants WHERE act='instances.retire'")
        connection.execute("DELETE FROM act_policies WHERE act='instances.retire'")
        _rewind_schema(connection, "16")
        connection.execute(
            "UPDATE schema_migrations SET to_version='16' WHERE to_version=?",
            (SCHEMA_VERSION,),
        )
        connection.commit()

    GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT act, human_hand FROM act_policies WHERE act='instances.retire'"
        ).fetchall() == [("instances.retire", 0)]
        assert sorted(
            connection.execute(
                "SELECT actor_id, effect FROM grants WHERE act='instances.retire'"
            ).fetchall()
        ) == sorted(
            [(bootstrap.actor.id, "perform"), (expert.actor.id, "perform")]
        )
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            (None, "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]

    # The migrated world hands the verb to operator and expert, never an agent.
    process = gate_server.mount(tmp_path)
    world = sp.connect(process.url)
    try:
        maya = world.login(bootstrap.credential)
        assert "instances.retire" in {
            grant.act for grant in maya.permissions(maya.me.actor.id)
        }
        assert "instances.retire" in {
            grant.act for grant in maya.permissions(expert.actor.id)
        }
        assert "instances.retire" not in {
            grant.act for grant in maya.permissions(agent.actor.id)
        }
    finally:
        world.close()
        process.terminate()
        process.wait(timeout=10)


def test_residence_identity_migration_records_one_stable_address(tmp_path) -> None:
    init_gate(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute("DELETE FROM meta WHERE key='residence_id'")
        _rewind_schema(connection, "11")
        connection.execute(
            "UPDATE schema_migrations SET to_version='11' WHERE to_version=?",
            (SCHEMA_VERSION,),
        )
        connection.commit()

    GateStore(tmp_path)
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        residence = connection.execute(
            "SELECT value FROM meta WHERE key='residence_id'"
        ).fetchone()[0]
        assert residence.startswith("sp://residence/")
        assert len(residence) == len("sp://residence/") + 32
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            (None, "11"),
            ("11", "12"),
            ("12", "13"),
            ("13", "14"),
            ("14", "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]

    GateStore(tmp_path)
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT value FROM meta WHERE key='residence_id'"
        ).fetchone() == (residence,)


def test_release_seal_policy_migration_requires_a_human_hand(tmp_path) -> None:
    init_gate(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute(
            "UPDATE act_policies SET human_hand=0 WHERE act='releases.seal'"
        )
        _rewind_schema(connection, "12")
        connection.execute(
            "UPDATE schema_migrations SET to_version='12' WHERE to_version=?",
            (SCHEMA_VERSION,),
        )
        connection.commit()

    GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT human_hand FROM act_policies "
            "WHERE act='releases.seal' AND scope_id='sp://scope/root'"
        ).fetchone() == (1,)
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            (None, "12"),
            ("12", "13"),
            ("13", "14"),
            ("14", "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]


def test_failed_migration_rolls_back_schema_ledger_and_metadata(
    tmp_path, monkeypatch
) -> None:
    init_gate(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        _rewind_schema(connection, "9")
        connection.execute("DROP TABLE schema_migrations")
        connection.commit()

    monkeypatch.setitem(
        store_core.SCHEMA_MIGRATIONS,
        "9",
        (
            SCHEMA_VERSION,
            (
                "CREATE TABLE migration_witness (id TEXT PRIMARY KEY)",
                "INSERT INTO table_that_does_not_exist VALUES ('fail')",
            ),
        ),
    )

    with pytest.raises(sqlite3.OperationalError, match="table_that_does_not_exist"):
        GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone() == ("9",)
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "migration_witness" not in tables
        assert "schema_migrations" not in tables


def test_migration_rolls_back_when_legacy_structure_is_invalid(tmp_path) -> None:
    init_gate(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        _rewind_schema(connection, "9")
        connection.execute("DROP TABLE schema_migrations")
        connection.execute("ALTER TABLE actors DROP COLUMN sponsor")
        connection.commit()

    with pytest.raises(RuntimeError, match=r"actors\.sponsor is missing"):
        GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone() == ("9",)
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "schema_migrations" not in tables


@pytest.mark.parametrize(
    ("version", "message"),
    [
        ("8", "no migration path"),
        # One past the current schema — derived, so the next migration that
        # lands does not have to remember to bump a literal here.
        (str(int(SCHEMA_VERSION) + 1), "newer than supported"),
    ],
)
def test_unknown_schema_refuses_without_metadata_advance(
    tmp_path, version: str, message: str
) -> None:
    init_gate(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'", (version,)
        )
        connection.commit()
        tables_before = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        migrations_before = connection.execute(
            "SELECT * FROM schema_migrations ORDER BY rowid"
        ).fetchall()

    with pytest.raises(RuntimeError, match=message):
        GateStore(tmp_path)

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone() == (version,)
        assert connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall() == tables_before
        assert connection.execute(
            "SELECT * FROM schema_migrations ORDER BY rowid"
        ).fetchall() == migrations_before


def test_handbook_store_born_with_under_and_scope_id_columns(tmp_path) -> None:
    """Greenfield law: a fresh KnowledgeBaseStore carries `under`/`scope_id`
    on `uploads` and `kb_indexes` from birth — no lazy ALTER TABLE migration
    backfills them onto an existing table."""
    init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    KnowledgeBaseStore(store)
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        for table in ("uploads", "kb_indexes"):
            columns = {
                row[1]
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            assert {"under", "scope_id"} <= columns, f"{table} missing born-in columns"


def test_f6_recall_permanently_refuses_a_future_target(memory_world) -> None:
    runnable = memory_world.operator.runnables.register(
        "recall-demo", space=compat_space, scope="sp://scope/root"
    )
    current = runnable.configure(values={"mode": "retained"}).resolution
    condemned = runnable.configure(values={"mode": "retired"}).resolution
    recall = memory_world.operator.recall(condemned.id, reason="gives wrong guidance")
    store = GateStore(memory_world.data_dir)
    actor = next(actor for actor in store.list_actors() if actor.role == "operator")
    with pytest.raises(GateRefusal, match=recall.id):
        store.propose_option_transition(
            actor, act="decisions.resolve", subject="recall-demo", proposal={},
            from_manifest=current.id, option_targets={"ship": condemned.id}, reason="try again",
        )
