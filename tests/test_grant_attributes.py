"""L-14 — a Grant carries host data, and is never silently re-granted.

``Grant.attributes`` is opaque: sp stores it, hands it back through
``permissions()``, the authorization response context and a minted child's
grants, and never reads it to decide anything (ADR 0009). So a host that
needs a quota, a limit or a ticket id beside an authority needs no side
registry to keep them together.

The second half is the refusal. The grant key is
``(actor_id, act, scope_id, effect)``. Re-stating the same fact is a no-op;
re-stating it with DIFFERENT words is a conflict, because the row already on
file would otherwise outlive the words the caller just used.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

import sp
from sp import init_gate
from sp.local import InProcessGate, InProcessGateServer
from sp.records import Grant, Manifest, RecordFilter
from sp.store import SCHEMA_VERSION, GateStore
from tests.test_wave7_governance import _rewind_schema


@dataclass
class GrantWorld:
    data_dir: Path
    operator: sp.Session
    process: InProcessGate
    sp_world: sp.World


@pytest.fixture
def world(tmp_path: Path, gate_server: InProcessGateServer) -> GrantWorld:
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    current = GrantWorld(
        data_dir=data_dir,
        operator=sp_world.login(bootstrap.credential),
        process=process,
        sp_world=sp_world,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()


def _grant_rows(
    data_dir: Path, actor_id: str, act: str
) -> list[tuple[str, str | None, str]]:
    with sqlite3.connect(data_dir / "gate.db") as connection:
        return connection.execute(
            "SELECT effect, expires_at, attributes FROM grants "
            "WHERE actor_id=? AND act=? ORDER BY rowid",
            (actor_id, act),
        ).fetchall()


def test_attributes_ride_into_permissions_authorization_and_the_record(
    world: GrantWorld,
) -> None:
    """The quota a host states once comes back everywhere it is needed."""
    maya = world.operator
    dan = maya.actors.add(
        name="dan", kind="human", role="expert", reason="dan reviews the goldens"
    )
    # Maya's own recall grant carries no attributes, and she hands out one
    # that does: attenuation compares act, scope, effect and expiry only.
    assert [
        grant.attributes
        for grant in maya.permissions(maya.me.actor.id)
        if grant.act == "manifests.recall"
    ] == [{}]
    maya.grant(
        dan.actor.id,
        Grant(
            act="manifests.recall",
            scope_id=sp.ROOT,
            effect="perform",
            attributes={"quota": 10, "ticket": "OPS-412"},
        ),
        reason="dan may recall ten manifests this quarter",
    )

    held = {
        grant.act: grant
        for grant in maya.permissions(dan.actor.id)
        if grant.act == "manifests.recall"
    }
    assert held["manifests.recall"].attributes == {"quota": 10, "ticket": "OPS-412"}

    store = GateStore(world.data_dir)
    try:
        actor = store.actor_for_id(dan.actor.id)
        assert actor is not None
        response = store.authorize(actor, act="manifests.recall")
        assert response.decision is True
        assert response.context["grants"] == [
            {
                "act": "manifests.recall",
                "scope_id": sp.ROOT,
                "effect": "perform",
                "expires_at": None,
                "attributes": {"quota": 10, "ticket": "OPS-412"},
            }
        ]
    finally:
        store.close()

    # Falsifier: the actor manifest the grant minted states the attributes,
    # so the quota reads back out of the record spine, not out of the row.
    recorded = [
        Manifest.from_wire(payload)
        for payload in maya._query_records(
            RecordFilter(record="manifest", role="actor")
        )
        if payload["state"]["act"] == "actors.grant"
    ]
    assert [grant["attributes"] for manifest in recorded for grant in manifest.state["grants"]] == [
        {"quota": 10, "ticket": "OPS-412"}
    ]


def test_identical_re_grant_is_a_no_op_and_a_different_one_refuses(
    world: GrantWorld,
) -> None:
    """Same words, same fact. Different words, an explicit conflict."""
    maya = world.operator
    dan = maya.actors.add(
        name="dan", kind="human", role="expert", reason="dan reviews the goldens"
    )
    quota = Grant(
        act="manifests.recall",
        scope_id=sp.ROOT,
        effect="perform",
        attributes={"quota": 10},
    )
    maya.grant(dan.actor.id, quota, reason="dan may recall ten manifests")
    maya.grant(dan.actor.id, quota, reason="the same fact, stated twice")

    assert _grant_rows(world.data_dir, dan.actor.id, "manifests.recall") == [
        ("perform", None, '{"quota":10}')
    ]

    with pytest.raises(sp.Conflict, match="different expires_at/attributes"):
        maya.grant(
            dan.actor.id,
            quota.model_copy(update={"attributes": {"quota": 20}}),
            reason="a wider quota needs a revoke first",
        )
    with pytest.raises(sp.Conflict, match="different expires_at/attributes"):
        maya.grant(
            dan.actor.id,
            quota.model_copy(update={"expires_at": "2099-01-01T00:00:00+00:00"}),
            reason="a new expiry needs a revoke first",
        )

    # The refusal changed nothing: the standing row still says ten.
    assert _grant_rows(world.data_dir, dan.actor.id, "manifests.recall") == [
        ("perform", None, '{"quota":10}')
    ]
    assert [
        grant.attributes
        for grant in maya.permissions(dan.actor.id)
        if grant.act == "manifests.recall"
    ] == [{"quota": 10}]


def test_a_minted_child_carries_the_attributes_of_its_grants(
    world: GrantWorld,
) -> None:
    """Attenuation copies the grant whole — host data included."""
    maya = world.operator
    bot = maya.actors.add(
        name="ingest-bot",
        kind="agent",
        grants=[
            Grant(
                act="manifests.recall",
                scope_id=sp.ROOT,
                effect="perform",
                attributes={"quota": 3, "per": "day"},
            )
        ],
        reason="the ingest bot recalls three manifests a day",
    )
    assert [
        (grant.act, grant.attributes) for grant in maya.permissions(bot.actor.id)
    ] == [("manifests.recall", {"quota": 3, "per": "day"})]


def test_an_attribute_free_grant_behaves_exactly_as_before(
    world: GrantWorld,
) -> None:
    """No attributes is the empty object — never None, never a special case."""
    maya = world.operator
    dan = maya.actors.add(
        name="dan", kind="human", role="expert", reason="dan reviews the goldens"
    )
    plain = Grant(act="manifests.recall", scope_id=sp.ROOT, effect="perform")
    assert plain.attributes == {}
    maya.grant(dan.actor.id, plain, reason="dan may recall manifests")

    assert _grant_rows(world.data_dir, dan.actor.id, "manifests.recall") == [
        ("perform", None, "{}")
    ]
    assert [
        grant.attributes
        for grant in maya.permissions(dan.actor.id)
        if grant.act == "manifests.recall"
    ] == [{}]

    store = GateStore(world.data_dir)
    try:
        actor = store.actor_for_id(dan.actor.id)
        assert actor is not None
        response = store.authorize(actor, act="manifests.recall")
        assert response.decision is True
        assert response.context["grants"][0]["attributes"] == {}
    finally:
        store.close()


def test_a_typo_in_the_actor_id_is_missing_not_a_conflict(world: GrantWorld) -> None:
    with pytest.raises(sp.NotFound, match="actor is not registered"):
        world.operator.grant(
            "sp://actor/deadbeef",
            Grant(act="manifests.recall", scope_id=sp.ROOT, effect="perform"),
            reason="a typo names nobody",
        )


def test_a_store_migrated_from_15_reads_its_old_grants_as_empty(tmp_path) -> None:
    """Every grant written before schema 16 carries the empty object."""
    bootstrap = init_gate(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        # THE rewind: every migration since 15 added a column or a table, and
        # each one has to come away for the fixture to describe a store that
        # genuinely stood at 15. Hand-rolling the drops here re-springs that
        # trap on every new migration, so this borrows the one witness that
        # already knows the whole ladder.
        _rewind_schema(connection, "15")
        connection.execute(
            "UPDATE schema_migrations SET to_version='15' WHERE to_version=?",
            (SCHEMA_VERSION,),
        )
        connection.commit()

    store = GateStore(tmp_path)
    try:
        held = store.permissions(bootstrap.actor.id)
        assert held
        assert {
            tuple(sorted(grant.attributes.items())) for grant in held
        } == {()}
        actor = store.actor_for_id(bootstrap.actor.id)
        assert actor is not None
        response = store.authorize(actor, act="manifests.recall")
        assert response.context["grants"][0]["attributes"] == {}
    finally:
        store.close()

    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migrations ORDER BY rowid"
        ).fetchall() == [
            (None, "15"),
            ("15", "16"),
            ("16", "17"),
            ("17", "18"),
            ("18", SCHEMA_VERSION),
        ]
