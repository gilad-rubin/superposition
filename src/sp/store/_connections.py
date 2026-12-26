"""Beneath the seams: the store's per-thread connection pool.

Every store operation used to open a brand-new `sqlite3.connect` plus two
PRAGMAs and close it again — 12,650 connect/close cycles for eight API tests
in one host's suite, pure churn against a database that is already WAL. A
store now *borrows* a connection instead, and gives it back.

Two properties decide the shape:

- **Connections never cross threads.** The Gate's route handlers are plain
  `def`, so Starlette runs every one of them in an anyio worker thread, and
  the idempotency middleware reaches the store through
  `to_thread.run_sync` — the server is a thread pool, not a single event
  loop. `sqlite3` connections are not thread-safe, so the idle set is
  thread-local: a connection is only ever reused by the thread that opened
  it, and `check_same_thread` stays at its safe default.
- **A nested borrow gets a DIFFERENT connection**, because that is what
  closing-per-operation always gave. The PDP reads a scope chain on its own
  connection while the caller holds `BEGIN IMMEDIATE` on another; one
  connection per thread would have turned that read into a peek at the
  caller's uncommitted write, and a nested `BEGIN IMMEDIATE` into an error.
  So the pool is a per-thread free list, not a per-thread singleton, and it
  grows to the deepest nesting a thread actually reaches.

Handing a connection back mirrors what closing it did: an uncommitted
transaction is rolled back, so no operation can leak a half-written
transaction into the next borrower even though the connection survives.

Because a pooled connection outlives the operation, a store now holds file
descriptors, and something has to let go of them: `GateStore.close()`, and
`close_open_connections(database)` for a caller that owns a world but not the
store behind it — `sp.local`'s teardown, which both keeps descriptors flat
across the hundreds of worlds a suite boots and lets a database leave WAL to
be copied, neither of which is possible while a connection is open.
"""

from __future__ import annotations

import gc
import sqlite3
import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

_POOLS: weakref.WeakSet[ConnectionPool] = weakref.WeakSet()
_POOLS_LOCK = threading.Lock()


def close_open_connections(database: str | Path) -> None:
    """Release every pooled connection this process holds on ``database``.

    For a caller that owns the world but not the store. Call it only when
    the world is quiescent — a connection borrowed right now belongs to its
    borrower and is left alone.
    """
    target = Path(database).resolve()
    with _POOLS_LOCK:
        pools = [pool for pool in _POOLS if pool.database == target]
    for pool in pools:
        pool.close()


class ConnectionPool:
    """Per-thread reusable connections, opened through the store's factory."""

    def __init__(
        self, database: str | Path, open_connection: Callable[[], sqlite3.Connection]
    ) -> None:
        self.database = Path(database).resolve()
        self._open_connection = open_connection
        # The fast path is thread-local (no lock); `_shared` holds the SAME
        # list objects so `close()` can empty another thread's free list from
        # here. Keying on the Thread makes a dead thread's entry disappear on
        # its own — no ident recycling, no reaper.
        self._local = threading.local()
        self._lock = threading.Lock()
        self._shared: weakref.WeakKeyDictionary[
            threading.Thread, list[sqlite3.Connection]
        ] = weakref.WeakKeyDictionary()
        with _POOLS_LOCK:
            _POOLS.add(self)

    @contextmanager
    def borrow(self) -> Iterator[sqlite3.Connection]:
        """One connection for the duration of one store operation."""
        idle = self._idle()
        connection = idle.pop() if idle else self._open_connection()
        try:
            yield connection
        finally:
            _return(connection, idle)

    def close(self) -> None:
        """Drop every idle connection, on every thread. Idempotent.

        A connection some other thread opened is released by letting go of
        the last reference, never by calling `close()` on it: `sqlite3`
        raises from the wrong thread, and that traceback would pin the very
        connection inside a frame cycle the descriptor then waits on.
        Emptying the free lists IS the release; a store used again simply
        opens fresh connections.
        """
        current = threading.current_thread()
        with self._lock:
            entries = list(self._shared.items())
        released_elsewhere = False
        for thread, idle in entries:
            if thread is current:
                while idle:
                    idle.pop().close()
            else:
                released_elsewhere = released_elsewhere or bool(idle)
                idle.clear()
        if released_elsewhere:
            # A Connection keeps its statement cache in a reference cycle, so
            # letting go of the last reference is not enough — the collector
            # is what finally closes the descriptor, and a world cannot leave
            # WAL until every one of them is gone.
            gc.collect()

    def _idle(self) -> list[sqlite3.Connection]:
        idle: list[sqlite3.Connection] | None = getattr(self._local, "idle", None)
        if idle is None:
            idle = []
            self._local.idle = idle
            with self._lock:
                self._shared[threading.current_thread()] = idle
        return idle


def _return(connection: sqlite3.Connection, idle: list[sqlite3.Connection]) -> None:
    """Hand a connection back the way closing it used to leave the database."""
    if connection.in_transaction:
        connection.rollback()
    idle.append(connection)
