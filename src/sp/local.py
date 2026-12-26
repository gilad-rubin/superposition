"""sp.local — cheap in-process worlds: the sandbox, servers, and bridges.

The public home of the machinery the suite, the notebooks, and demos share
(P14): ``sandbox(operator=…)`` spins a disposable local world over the SAME
in-process gate the test suite mounts — nothing here is a second
implementation. All of it runs on the core install; only the trace bridges
(``InMemoryBridge``, ``RecordedBridge``) need the ``phoenix`` extra.
"""

from __future__ import annotations

import atexit
import hashlib
import importlib
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import uvicorn
from fastapi import FastAPI

from sp.api import Credential, World, _in_process_door
from sp.gate import create_app as _create_core_app, init_gate
from sp.store import close_open_connections

if TYPE_CHECKING:
    from sp._local_bridges import (
        InMemoryBridge as InMemoryBridge,
        RecordedBridge as RecordedBridge,
        _InMemoryRunHooks as _InMemoryRunHooks,
    )

# Process/thread startup ceilings must be load-tolerant, not just short and
# fixed: under a loaded machine (parallel builds, `-n4` workers), a server
# thread can take far longer than a few seconds just to get its first
# scheduling slot. This is a ceiling on total patience, not an expected
# duration -- the poll loop returns the moment the server responds.
_STARTUP_DEADLINE_SECONDS = 120.0

_BRIDGE_NAMES = frozenset({"InMemoryBridge", "RecordedBridge", "_InMemoryRunHooks"})


def __getattr__(name: str) -> Any:
    """The trace bridges, loaded on first touch: they need the ``phoenix`` extra and nothing else here does."""
    if name in _BRIDGE_NAMES:
        return getattr(importlib.import_module("sp._local_bridges"), name)
    raise AttributeError(f"module 'sp.local' has no attribute {name!r}")


@dataclass(frozen=True)
class WorkerIdentity:
    data_dir_token: str
    phoenix_project: str


def session_credential(session: Any) -> Any:
    """Test-owned: reuse a live session's Credential on another world/mount."""
    return session._credential


def raw_api_key(subject: Any) -> str:
    """Test-owned escape hatch: the wire tier speaks raw Authorization headers.

    Session/Credential never show key material; tests that assert on the
    physical wire — bearer headers, sqlite hash witnesses — read the private
    field here, in exactly one place. Operator delivery surfaces instead use
    ActorCreated.reveal_credential(). Accepts a Credential or a Session.
    """
    credential = getattr(subject, "_credential", subject)
    return credential._key


def bearer_header(subject: Any) -> dict[str, str]:
    """The raw Authorization header for wire-tier requests."""
    return {"Authorization": f"Bearer {raw_api_key(subject)}"}


def mutating_headers(subject: Any) -> dict[str, str]:
    """Bearer plus a fresh Idempotency-Key — the wire tier's mutating POST
    headers (P14: every mutating request carries an actor-scoped key)."""
    return {**bearer_header(subject), "Idempotency-Key": uuid.uuid4().hex}


def worker_identity(*, worker: str, test: str) -> WorkerIdentity:
    """Derive collision-free filesystem and Phoenix names from worker + test."""

    digest = hashlib.sha256(f"{worker}\0{test}".encode()).hexdigest()[:16]
    return WorkerIdentity(
        data_dir_token=f"{worker}-{digest}",
        phoenix_project=f"superposition-{worker}-{digest}",
    )


def copy_world(source: Path, parent: Path, *, worker: str, test: str) -> Path:
    """Copy an immutable seed world to one uniquely owned writable directory."""

    database = source / "gate.db"
    assert not database.with_name(database.name + "-wal").exists()
    identity = worker_identity(worker=worker, test=test)
    destination = parent / identity.data_dir_token
    shutil.copytree(source, destination)
    return destination


def checkpoint_world(data_dir: Path) -> None:
    """Make a SQLite world copyable after all callers have gone quiescent."""

    database = data_dir / "gate.db"
    if database.exists():
        with sqlite3.connect(database) as connection:
            checkpoint = connection.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
            assert checkpoint is not None and checkpoint[0] == 0
            assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == (
                "delete",
            )
    assert not database.with_name(database.name + "-wal").exists()


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


@contextmanager
def _app_environment(values: dict[str, str | None]):
    previous = {name: os.environ.get(name) for name in values}
    try:
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@dataclass
class InProcessGate:
    """Process-shaped lifetime handle for one mount on the shared test server."""

    url: str
    data_dir: Path
    server: InProcessGateServer
    route: Any
    stopped: bool = False

    @property
    def args(self) -> list[str]:
        return ["in-process-uvicorn", self.url]

    @property
    def stdout(self) -> None:
        return None

    def terminate(self) -> None:
        if not self.stopped:
            self.server.unmount(self.route)
            # Unmounting drops the routes but not the gate store behind them,
            # and that store now POOLS its connections. Releasing them is what
            # makes a torn-down world quiescent: no descriptors accumulating
            # across the hundreds of worlds a suite boots, and a database that
            # can still be checkpointed out of WAL and copied.
            close_open_connections(self.data_dir / "gate.db")
            self.stopped = True

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self.terminate()
        return 0

    def poll(self) -> int | None:
        return 0 if self.stopped else None


class InProcessGateServer:
    """One physical HTTP listener hosting isolated per-world ASGI applications.

    ``app_factory`` builds the mounted gate app from a data_dir; it defaults
    to the core ``sp.gate.create_app``. Compositions (the handbook demo, the
    test suite via its conftest fixture) inject their own factory — sp.local
    never imports project code.
    """

    def __init__(
        self, *, app_factory: Callable[[str | Path], Any] | None = None
    ) -> None:
        self._app_factory = app_factory or _create_core_app
        self.app = FastAPI()

        @self.app.get("/__tier_health__")
        def health() -> dict[str, str]:
            return {"status": "ok"}

        self.port = _free_port()
        self.origin = f"http://127.0.0.1:{self.port}"
        self._lock = threading.Lock()
        self._server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                host="127.0.0.1",
                port=self.port,
                log_level="error",
                timeout_graceful_shutdown=0,
            )
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        # A fixed 20s ceiling flakes under machine load (parallel builds,
        # `-n4` test workers competing for CPU): the uvicorn thread is slow
        # to get scheduled, not stuck. Poll-until-ready stays; only the
        # ceiling grows, generously and load-independently (real failure,
        # 2026-07-11: "gate did not start within 20 seconds" under load).
        deadline = time.monotonic() + _STARTUP_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.origin}/__tier_health__", timeout=0.2).is_success:
                    return
            except httpx.HTTPError:
                time.sleep(0.01)
        raise AssertionError("shared in-process Gate server did not start")

    def stop(self) -> None:
        self._server.should_exit = True
        self._server.force_exit = True
        self._thread.join(timeout=10)
        assert not self._thread.is_alive()

    def mount(
        self,
        data_dir: Path,
        *,
        phoenix_url: str | None = None,
        phoenix_project: str | None = None,
        phoenix_api_key: str | None = None,
        trace_bridge: Any | None = None,
    ) -> InProcessGate:
        prefix = f"/world-{uuid.uuid4().hex}"
        with _app_environment(
            {
                "SP_PHOENIX_URL": phoenix_url,
                "SP_PHOENIX_PROJECT": phoenix_project,
                "SP_PHOENIX_API_KEY": phoenix_api_key,
            }
        ):
            child = self._app_factory(data_dir)
        # U10's trace reads attach the same way the Studio dev server
        # attaches them: on the gate app's state.
        if trace_bridge is not None:
            child.state.sp_trace_bridge = trace_bridge
        with self._lock:
            self.app.mount(prefix, child)
            route = self.app.routes[-1]
        return InProcessGate(
            url=self.origin + prefix,
            data_dir=data_dir,
            server=self,
            route=route,
        )

    def unmount(self, route: Any) -> None:
        with self._lock:
            if route in self.app.routes:
                self.app.routes.remove(route)


class Sandbox(World):
    """A disposable local world that owns its own gate (P14's public sandbox).

    It IS a World — same ``login()``, same verbs — whose gate storage and
    operator bootstrap it also owns. It rides ``sp.open``'s door: the Gate
    app runs in THIS process, so a sandbox never opens a listener at all.
    Three lifecycles, because notebooks span cells:

    - context manager: ``with sp.local.sandbox(operator="maya") as world:``
    - explicit: ``world.close()``
    - atexit fallback: a process that exits without closing leaves no
      sandbox-owned files.

    ``login()`` with no argument speaks the operator's bootstrap credential.
    ``close()`` is idempotent: it closes the client, quiesces the gate
    database, and removes the sandbox-owned temp directory (a caller-supplied
    ``data_dir`` is the caller's to keep).
    """

    def __init__(
        self,
        *,
        operator: str,
        data_dir: str | Path | None = None,
        app_factory: Callable[[str | Path], Any] | None = None,
        bridge: Any | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._owns_data_dir = data_dir is None
        self.data_dir = (
            Path(tempfile.mkdtemp(prefix="sp-sandbox-"))
            if data_dir is None
            else Path(data_dir)
        )
        try:
            receipt = init_gate(self.data_dir, operator=operator)
            # The same door sp.open builds — not a second implementation, and no
            # listener: the Gate app answers in this very process.
            url, client = _in_process_door(self.data_dir, app_factory)
        except BaseException:
            if self._owns_data_dir:
                shutil.rmtree(self.data_dir, ignore_errors=True)
            raise
        self.operator = receipt.actor
        self._operator_credential = receipt.credential
        super().__init__(
            url,
            bridge=bridge,
            timeout=timeout,
            client=client,
            data_dir=self.data_dir,
        )
        self._sandbox_closed = False
        atexit.register(self.close)

    def login(self, credential: Credential | None = None):
        """Default to the operator's bootstrap credential — the sandbox's
        whole point is a world that works in one line."""
        return super().login(
            credential if credential is not None else self._operator_credential
        )

    def close(self) -> None:
        if self._sandbox_closed:
            return
        self._sandbox_closed = True
        atexit.unregister(self.close)
        # World.close() closes the client and, because this world was built
        # with data_dir=, releases the store's pooled connections too.
        super().close()
        if self._owns_data_dir:
            shutil.rmtree(self.data_dir, ignore_errors=True)

    def __repr__(self) -> str:
        state = "closed" if self._sandbox_closed else "open"
        return (
            f"Sandbox(operator={self.operator.name!r}, url={self.url!r}, "
            f"data_dir={str(self.data_dir)!r}, {state})"
        )


def sandbox(
    operator: str,
    *,
    data_dir: str | Path | None = None,
    app_factory: Callable[[str | Path], Any] | None = None,
    bridge: Any | None = None,
    timeout: float = 30.0,
) -> Sandbox:
    """One line to a working local world: ``sp.local.sandbox(operator="maya")``.

    Initializes fresh gate storage (a temp directory unless ``data_dir``
    says otherwise), opens the Gate app in this process (``sp.open``'s door),
    and returns a :class:`Sandbox` — a World whose ``login()`` speaks the
    operator's bootstrap credential. See :class:`Sandbox` for the three
    lifecycles.
    """
    return Sandbox(
        operator=operator,
        data_dir=data_dir,
        app_factory=app_factory,
        bridge=bridge,
        timeout=timeout,
    )
