"""The store borrows connections instead of opening one per operation.

Every store method used to run under ``closing(self.connect())`` — a fresh
``sqlite3.connect`` plus two PRAGMAs, then a close, for every single read and
write. These tests pin the properties the pool has to keep while that churn
goes away:

- **reuse**: N operations do not cost N connects.
- **nesting**: a borrow taken inside another borrow is a DIFFERENT connection,
  because that is what closing-per-operation always gave the PDP reading a
  scope chain beside an open ``BEGIN IMMEDIATE``.
- **one thread, one connection**: the Gate runs its plain-``def`` handlers in
  an anyio worker pool, and `sqlite3` connections are not thread-safe.
- **hand-back hygiene**: an operation that leaves a transaction open must not
  hand it to the next borrower — closing the connection used to roll it back.
- **no descriptor growth**: a pooled connection outlives its operation, so a
  torn-down world has to give its descriptors back; the host suites boot
  hundreds of worlds in one process.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

import sp
from sp import init_gate
from sp.store import GateStore

pytestmark = pytest.mark.integration


def _store(tmp_path: Path) -> GateStore:
    data_dir = tmp_path / "gate"
    init_gate(data_dir, operator="maya")
    return GateStore(data_dir)


def _descriptors(needle: str) -> int:
    listing = subprocess.run(
        ["lsof", "-p", str(os.getpid())], capture_output=True, text=True
    ).stdout
    return sum(1 for line in listing.splitlines() if needle in line)


def test_four_hundred_operations_open_no_new_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    opened = 0
    original = sqlite3.connect

    def counting_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        nonlocal opened
        opened += 1
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    for _ in range(200):
        assert store.list_scopes()
        assert store.list_actors()
    # The store was already holding this thread's connection from boot, so the
    # 400 operations cost zero opens. Before the pool they cost 400 connects,
    # 800 PRAGMAs and 400 closes.
    assert opened == 0


def test_a_nested_borrow_is_a_separate_connection(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.borrow() as outer, store.borrow() as inner:
        assert outer is not inner
        # The outer connection can hold the write lock while the inner one
        # reads — the shape the atomic authorization boundary depends on.
        outer.execute("BEGIN IMMEDIATE")
        assert inner.execute("SELECT COUNT(*) FROM actors").fetchone()[0] >= 1
        outer.rollback()
    # Both went back to the free list, and the next pair is the same pair.
    with store.borrow() as first, store.borrow() as second:
        assert {id(first), id(second)} == {id(outer), id(inner)}


def test_an_open_transaction_never_reaches_the_next_borrower(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    with store.borrow() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "INSERT INTO meta (key, value) VALUES ('abandoned', 'x')"
        )
    with store.borrow() as reused:
        assert not reused.in_transaction
        assert (
            reused.execute(
                "SELECT COUNT(*) FROM meta WHERE key='abandoned'"
            ).fetchone()[0]
            == 0
        )


def test_each_thread_borrows_its_own_connection(tmp_path: Path) -> None:
    store = _store(tmp_path)
    seen: dict[int, int] = {}
    together = threading.Barrier(4)

    def work() -> None:
        together.wait()
        with store.borrow() as connection:
            seen[threading.get_ident()] = id(connection)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(seen) == 4
    assert len(set(seen.values())) == 4


def test_closing_a_store_gives_its_descriptors_back(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.list_scopes()
    assert _descriptors(str(store.database)) > 0
    store.close()
    assert _descriptors(str(store.database)) == 0
    # Closing is not a one-way door: the store opens again on demand.
    assert store.list_scopes()
    store.close()


def test_a_run_of_worlds_does_not_accumulate_descriptors(tmp_path: Path) -> None:
    """Tearing a world down releases its connections — no drain call needed."""
    counts = []
    for round_number in range(8):
        world = sp.local.sandbox(
            operator="maya", data_dir=tmp_path / f"world-{round_number}"
        )
        session = world.login()
        session.scopes.create(parent=sp.ROOT, path="desk", reason="descriptor witness")
        world.close()
        # Only this test's worlds — the suite's own session-scoped gate holds
        # descriptors on databases that are none of this test's business.
        counts.append(_descriptors(str(tmp_path)))
    assert counts == [0] * 8
