"""T09 — revocation in the gap refuses at every write-path shape (P17).

Each test arranges the adversary the atomic boundary exists for: the
actor's grant disappears AFTER the cheap pre-transaction authorization
succeeds but BEFORE the write commits. The binding in-transaction
evaluation reads grants on the write connection (the same BEGIN IMMEDIATE
snapshot the commit applies to), so the write must REFUSE and the store
must show zero new rows.

Two adversary flavors:

- ``_GapHook`` — wraps the local PDP so the FIRST pre-transaction
  evaluation of the target act triggers the revocation (the grant rows are
  deleted straight out of the database). This is the classic
  check-then-commit race.
- Grant rows deleted out from under a warm pre-transaction answer, before
  a path whose authorize already sat inside the transaction (decision
  apply, instantiation write phase). Before T09 those paths trusted the
  earlier answer and committed; the binding read on the write connection
  refuses.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from sp import GateRefusal, init_gate
from sp.identity import fingerprint_effective_configuration
from sp.records import Actor, Grant, ProvenanceEdge, ResolutionDraft
from sp.store import GateStore

ROOT = "sp://scope/root"


def _row_counts(data_dir: Path) -> dict[str, int]:
    with closing(sqlite3.connect(data_dir / "gate.db")) as connection:
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }


def _delete_act_grants(data_dir: Path, actor_id: str, act: str) -> None:
    with closing(sqlite3.connect(data_dir / "gate.db")) as connection:
        connection.execute(
            "DELETE FROM grants WHERE actor_id=? AND act=?", (actor_id, act)
        )
        connection.commit()


class _GapHook:
    """Revoke the acting actor's grant in the gap.

    Wraps the store's local PDP ``evaluate``: the first evaluation of
    ``act`` WITHOUT a connection (the cheap pre-transaction check) is
    allowed to succeed, then the grant rows for that act are deleted from
    the database — before the verb reaches BEGIN IMMEDIATE. The binding
    in-transaction evaluation must then refuse.
    """

    def __init__(self, store: GateStore, data_dir: Path, actor: Actor, act: str):
        self.store = store
        self.data_dir = data_dir
        self.actor = actor
        self.act = act
        self.fired = False
        self.counts_after_revocation: dict[str, int] | None = None
        self._original = store.pdp.evaluate

    def install(self) -> None:
        def wrapper(request: Any, **kwargs: Any) -> Any:
            response = self._original(request, **kwargs)
            if (
                not self.fired
                and kwargs.get("connection") is None
                and request.action.name == self.act
            ):
                self.fired = True
                _delete_act_grants(self.data_dir, self.actor.id, self.act)
                self.counts_after_revocation = _row_counts(self.data_dir)
            return response

        self.store.pdp.evaluate = wrapper  # type: ignore[method-assign]

    def assert_no_rows_since_revocation(self) -> None:
        assert self.fired, "the pre-transaction evaluation never ran"
        assert self.counts_after_revocation is not None
        after = _row_counts(self.data_dir)
        assert after == self.counts_after_revocation, (
            "the refused write left rows behind",
            self.counts_after_revocation,
            after,
        )


@pytest.fixture()
def gate(tmp_path: Path) -> tuple[GateStore, Actor, Path]:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    operator = store.actor_for_id(bootstrap.actor.id)
    assert operator is not None
    return store, operator, tmp_path


def _draft(runnable: str) -> ResolutionDraft:
    return ResolutionDraft(
        runnable=runnable,
        code_digest="3" * 64,
        configured_behavior_digest="4" * 64,
        effective_fingerprint=fingerprint_effective_configuration("4" * 64, []),
        submitted={},
        chosen={},
        defaulted={},
        branches=[],
        parameters=[],
    )


# --- Shape: direct create -------------------------------------------------


def test_gap_direct_create_scope(gate: tuple[GateStore, Actor, Path]) -> None:
    store, operator, data_dir = gate
    hook = _GapHook(store, data_dir, operator, "scopes.create")
    hook.install()
    with pytest.raises(GateRefusal, match="scopes.create"):
        store.create_scope(operator, parent=ROOT, path="north", reason="gap probe")
    hook.assert_no_rows_since_revocation()
    assert all(scope.id != "north" for scope in store.list_scopes())


def test_gap_direct_create_layer(gate: tuple[GateStore, Actor, Path]) -> None:
    store, operator, data_dir = gate
    store.register_runnable(
        operator, name="demo-qa", space_ref="tests:demo", input_signature={},
        scope=ROOT,
    )
    hook = _GapHook(store, data_dir, operator, "layers.create")
    hook.install()
    with pytest.raises(GateRefusal, match="layers.create"):
        store.create_layer(
            operator,
            name="north-config",
            scope=ROOT,
            space="demo-qa",
            overrides={"k": 1},
            reason="gap probe",
        )
    hook.assert_no_rows_since_revocation()


def test_gap_mint_resolution(gate: tuple[GateStore, Actor, Path]) -> None:
    store, operator, data_dir = gate
    store.register_runnable(
        operator, name="demo-qa", space_ref="tests:demo", input_signature={},
        scope=ROOT,
    )
    hook = _GapHook(store, data_dir, operator, "resolutions.mint")
    hook.install()
    with pytest.raises(GateRefusal, match="resolutions.mint"):
        store.mint_resolution(operator, _draft("demo-qa"))
    hook.assert_no_rows_since_revocation()


def test_gap_set_layer(gate: tuple[GateStore, Actor, Path]) -> None:
    """The restructured single-boundary site: mint + advance refuse as one."""
    store, operator, data_dir = gate
    store.register_runnable(
        operator, name="demo-qa", space_ref="tests:demo", input_signature={},
        scope=ROOT,
    )
    version = store.create_layer(
        operator,
        name="root-config",
        scope=ROOT,
        space="demo-qa",
        overrides={"k": 1},
        reason="setup",
    )
    hook = _GapHook(store, data_dir, operator, "layers.set")
    hook.install()
    with pytest.raises(GateRefusal, match="layers.set"):
        store.set_layer(
            operator,
            scope=ROOT,
            space="demo-qa",
            overrides={"k": 2},
            reason="gap probe",
        )
    hook.assert_no_rows_since_revocation()
    instance = store.get_instance("root-config", kind="layer")
    assert instance.current_manifest == version.id, "the layer advanced anyway"


def test_gap_renew_key(gate: tuple[GateStore, Actor, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """A right given elsewhere waits: it never lands between what the actor holds being read and its new key."""
    store, operator, data_dir = gate
    noa = store.mint_actor(operator, name="noa", kind="human", grants=[], reason="setup").actor
    read = store.permissions
    kept_out = []

    def race(actor_id: str) -> list[Grant]:
        with closing(sqlite3.connect(data_dir / "gate.db", timeout=0)) as another_server:
            with pytest.raises(sqlite3.OperationalError, match="locked") as locked:
                another_server.execute(
                    "INSERT INTO grants (actor_id, act, scope_id, effect) VALUES (?, 'scopes.create', ?, 'perform')",
                    (noa.id, ROOT),
                )
        kept_out.append(locked.value)
        return read(actor_id)

    monkeypatch.setattr(store, "permissions", race)
    store.renew_key(operator, actor_id=noa.id, reason="gap probe")
    assert kept_out


# --- Shape: edge write ----------------------------------------------------


def test_gap_edge_write(gate: tuple[GateStore, Actor, Path]) -> None:
    store, operator, data_dir = gate
    store.register_runnable(
        operator, name="demo-qa", space_ref="tests:demo", input_signature={},
        scope=ROOT,
    )
    child = store.create_scope(operator, parent=ROOT, path="north", reason="setup")
    store.create_layer(
        operator,
        name="north-config",
        scope=child.id,
        space="demo-qa",
        overrides={"k": 1},
        reason="setup",
    )
    hook = _GapHook(store, data_dir, operator, "edges.create")
    hook.install()
    with pytest.raises(GateRefusal, match="edges.create"):
        store.create_edge(
            operator,
            scope=ROOT,
            target="layer/north-config@v1",
            mode="pin",
            reason="gap probe",
        )
    hook.assert_no_rows_since_revocation()
    assert store.list_edges() == []


def test_gap_edge_repoint(gate: tuple[GateStore, Actor, Path]) -> None:
    """The T12 transition writer refuses as one unit: no transition decision
    row AND no edge mode/selector movement survive a gap revocation."""
    store, operator, data_dir = gate
    store.register_runnable(
        operator, name="demo-qa", space_ref="tests:demo", input_signature={},
        scope=ROOT,
    )
    child = store.create_scope(operator, parent=ROOT, path="north", reason="setup")
    version1 = store.create_layer(
        operator,
        name="north-config",
        scope=child.id,
        space="demo-qa",
        overrides={"k": 1},
        reason="setup",
    )
    store.create_edge(
        operator,
        scope=ROOT,
        target="layer/north-config@v1",
        mode="pin",
        reason="setup",
    )
    store.set_layer(
        operator, scope=child.id, space="demo-qa", overrides={"k": 2}, reason="v2"
    )
    hook = _GapHook(store, data_dir, operator, "edges.repoint")
    hook.install()
    with pytest.raises(GateRefusal, match="edges.repoint"):
        store.repoint_edge(
            operator,
            scope=ROOT,
            target="layer/north-config@v2",
            reason="gap probe",
        )
    hook.assert_no_rows_since_revocation()
    edge = store.list_edges()[0]
    assert (edge.mode, edge.selector) == ("pin", version1.id), (
        "the refused repoint moved the edge anyway"
    )


def test_gap_edge_repoint_sees_an_upgrade_parked_after_preflight(
    gate: tuple[GateStore, Actor, Path],
) -> None:
    """A suggestion committed after cheap authorization still blocks repoint."""
    store, operator, _data_dir = gate
    store.register_runnable(
        operator,
        name="demo-qa",
        space_ref="tests:demo",
        input_signature={},
        scope=ROOT,
    )
    child = store.create_scope(operator, parent=ROOT, path="north", reason="setup")
    version1 = store.create_layer(
        operator,
        name="north-config",
        scope=child.id,
        space="demo-qa",
        overrides={"k": 1},
        reason="setup",
    )
    store.move_tag(
        operator,
        address="layer/north-config@v1",
        tag="prod",
        reason="setup",
    )
    edge = store.create_edge(
        operator,
        scope=ROOT,
        target="layer/north-config@v1",
        mode="pin",
        reason="setup",
    )

    original = store.pdp.evaluate
    parked_id: str | None = None

    def park_upgrade_in_gap(request: Any, **kwargs: Any) -> Any:
        nonlocal parked_id
        response = original(request, **kwargs)
        if (
            parked_id is None
            and kwargs.get("connection") is None
            and request.action.name == "edges.repoint"
        ):
            store.set_layer(
                operator,
                scope=child.id,
                space="demo-qa",
                overrides={"k": 2},
                reason="park in the repoint gap",
            )
            pending = [
                decision
                for decision in store.list_decisions()
                if decision.act == "edges.upgrade" and decision.status == "pending"
            ]
            assert len(pending) == 1
            parked_id = pending[0].id
        return response

    store.pdp.evaluate = park_upgrade_in_gap  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="decide it, then repoint") as refusal:
        store.repoint_edge(
            operator,
            scope=ROOT,
            target="layer/north-config@prod",
            reason="gap probe",
        )

    assert parked_id is not None, "the pre-transaction gap hook never fired"
    assert parked_id in str(refusal.value)
    after = store.list_edges()[0]
    assert (after.id, after.mode, after.selector) == (edge.id, "pin", version1.id)
    assert [
        decision
        for decision in store.list_decisions()
        if decision.act == "edges.repoint"
    ] == []


# --- Shape: actor-plane write ----------------------------------------------


def test_gap_actor_plane_mint(gate: tuple[GateStore, Actor, Path]) -> None:
    store, operator, data_dir = gate
    hook = _GapHook(store, data_dir, operator, "actors.mint")
    hook.install()
    with pytest.raises(GateRefusal, match="actors.mint"):
        store.mint_actor(
            operator, name="ghost", kind="agent", grants=[], reason="gap witness"
        )
    hook.assert_no_rows_since_revocation()


def test_gap_actor_plane_grant(gate: tuple[GateStore, Actor, Path]) -> None:
    store, operator, data_dir = gate
    minted = store.mint_actor(
        operator, name="worker", kind="agent", grants=[], reason="gap witness"
    )
    hook = _GapHook(store, data_dir, operator, "actors.grant")
    hook.install()
    with pytest.raises(GateRefusal, match="actors.grant"):
        store.grant(
            operator,
            actor_id=minted.actor.id,
            grants=[Grant(act="scopes.create", scope_id=ROOT, effect="perform")],
            reason="gap witness",
        )
    hook.assert_no_rows_since_revocation()
    assert store.permissions(minted.actor.id) == []


# --- Shape: park-shape decision write ---------------------------------------


def test_gap_park_shape_propose(gate: tuple[GateStore, Actor, Path]) -> None:
    store, operator, data_dir = gate
    start = store.mint_manifest(
        subject="subject",
        role="instance-version",
        state={"version": 1},
        materials=[],
        provenance=[],
        principal=operator.id,
        authorization_decision=None,
        policy_version=None,
    )
    target = store.mint_manifest(
        subject="subject",
        role="instance-version",
        state={"version": 2},
        materials=[],
        provenance=[ProvenanceEdge(relation="parent", target=start.id)],
        principal=operator.id,
        authorization_decision=None,
        policy_version=None,
    )
    hook = _GapHook(store, data_dir, operator, "test-sets.admit-golden")
    hook.install()
    with pytest.raises(GateRefusal, match="test-sets.admit-golden"):
        store.propose_transition(
            operator,
            act="test-sets.admit-golden",
            subject="subject",
            proposal={},
            from_manifest=start.id,
            to_manifest=target.id,
            reason="gap probe",
        )
    hook.assert_no_rows_since_revocation()
    assert store.list_decisions() == []


# --- Shape: multi-transaction create (registry txn binds) -------------------


def test_gap_create_instance_registry(gate: tuple[GateStore, Actor, Path]) -> None:
    """instances.create revoked after the pre-check: the registry write
    refuses; the candidate manifests minted on the way (resolution + v1)
    remain, exactly as a legitimately parked proposal leaves them."""
    store, operator, data_dir = gate
    store.register_runnable(
        operator, name="demo-qa", space_ref="tests:demo", input_signature={},
        scope=ROOT,
    )
    before = _row_counts(data_dir)
    hook = _GapHook(store, data_dir, operator, "instances.create")
    hook.install()
    with pytest.raises(GateRefusal, match="instances.create"):
        store.create_instance(
            operator,
            name="ghost-set",
            kind="test-set",
            draft=_draft("demo-qa"),
            reason="gap probe",
            scope=ROOT,
        )
    after = _row_counts(data_dir)
    assert after["instances"] == before["instances"], "the instance registered anyway"
    assert after["decisions"] == before["decisions"], "a decision parked anyway"
    with pytest.raises(ValueError, match="not registered"):
        store.get_instance("ghost-set", kind="test-set")


# --- Shape: decision apply (warm pre-transaction answer) ---------------------


def test_gap_decision_apply_warm_answer(gate: tuple[GateStore, Actor, Path]) -> None:
    """The apply-side hole T09 closes: the authorize already sat inside the
    apply transaction, but it trusted an answer taken before the lock.
    Deleting the grant used to commit anyway; the binding read on the write
    connection refuses."""
    store, operator, data_dir = gate
    start = store.mint_manifest(
        subject="subject",
        role="instance-version",
        state={"version": 1, "kind": "test-set"},
        materials=[],
        provenance=[],
        principal=operator.id,
        authorization_decision=None,
        policy_version=None,
    )
    store.create_instance_registry(
        name="subject", kind="test-set", birth=start, current=start
    )
    target = store.mint_manifest(
        subject="subject",
        role="instance-version",
        state={"version": 2, "kind": "test-set"},
        materials=[],
        provenance=[ProvenanceEdge(relation="parent", target=start.id)],
        principal=operator.id,
        authorization_decision=None,
        policy_version=None,
    )
    decision = store.propose_transition(
        operator,
        act="test-sets.admit-golden",
        subject="subject",
        proposal={},
        from_manifest=start.id,
        to_manifest=target.id,
        reason="setup",
    )
    # The proposal already got its allow; now the grant vanishes from the
    # database — the store's rows are the only truth the commit may read.
    _delete_act_grants(data_dir, operator.id, "test-sets.admit-golden")
    before = _row_counts(data_dir)
    from sp.records import InstanceWritePin

    with pytest.raises(GateRefusal, match="test-sets.admit-golden"):
        store.apply_decision(
            operator,
            decision_id=decision.id,
            option="approve",
            selection=InstanceWritePin(
                kind="test-set", name="subject", version=start.id
            ),
        )
    assert _row_counts(data_dir) == before, "the refused apply changed rows"
    retained = store.get_decision(decision.id)
    assert retained.status == "pending"
    assert store.get_instance("subject", kind="test-set").current_manifest == start.id


# --- Shape: instantiation write phase (warm pre-transaction answer) ----------


def test_gap_instantiation_warm_answer(gate: tuple[GateStore, Actor, Path]) -> None:
    """T08 proved an explicit revocation refuses in the write phase; the
    residual hole was a revocation that landed after the plan phase's
    answer. The write phase's binding evaluations now read the write
    connection, so no earlier answer can vouch for a deleted grant."""
    store, operator, data_dir = gate
    store.register_runnable(
        operator, name="demo-qa", space_ref="tests:demo", input_signature={},
        scope=ROOT,
    )
    child = store.create_scope(operator, parent=ROOT, path="north", reason="setup")
    store.create_layer(
        operator,
        name="north-config",
        scope=child.id,
        space="demo-qa",
        overrides={"k": 1},
        reason="setup",
    )
    template = store.template_scope(operator, scope=child.id, reason="capture")
    plan = store._plan_instantiation(
        operator,
        template=template.id,
        parent=ROOT,
        path="south",
        reason="gap probe",
    )
    # Revoke after the plan phase already got its allow.
    _delete_act_grants(data_dir, operator.id, "layers.create")
    before = _row_counts(data_dir)
    with pytest.raises(GateRefusal, match="layers.create"):
        store._write_instantiation(operator, plan)
    assert _row_counts(data_dir) == before, "the refused instantiation left rows"
