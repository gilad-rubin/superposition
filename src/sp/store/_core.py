"""SQLite persistence for the Gate's registries, manifest spine, and decisions."""

from __future__ import annotations

import re
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from sp.address import format_address
from sp.authz import (
    PolicyDecisionPoint,
)
from sp.records import (
    Actor,
    utc_now,
)

from sp.store._actors import (
    ACTION_SPECS,
    ROLE_BUNDLES,
    IssuedActor,
    LocalPolicyDecisionPoint,
    _Actors,
    _mint_api_key,
    _require_api_key_shape,
    _require_safe_actor_name,
    _token_hash,
)
from sp.store._scopes import _Scopes
from sp.store._instances import _Instances
from sp.store._decisions import _Decisions
from sp.store._ledger import _Ledger
from sp.store._evals import _Evals
from sp.store._replay import _Replay
from sp.store._templates import _Templates
from sp.store._scope_transfers import _ScopeTransfers
from sp.store._base import (
    POLICY_VERSION,
    ROOT_SCOPE,
    SCHEMA,
    SCHEMA_MIGRATIONS,
    SCHEMA_VERSION,
    AlreadyInitializedError,
)
from sp.store._connections import ConnectionPool
from sp.store._s3 import S3Records, ShippingConnection, records_for


def initialize(
    data_dir: str | Path | S3Records,
    *,
    operator: str,
    operator_credential: str | None = None,
) -> IssuedActor:
    """Create policy, storage, and the first human operator exactly once.

    On S3 records the world is born in a local folder and becomes their first
    snapshot (`S3Records.create`), which refuses a world that exists already.
    """
    records = records_for(data_dir)
    if records is not None:
        if records.initialized():
            raise AlreadyInitializedError(
                f"gate records are already initialized: {records.url}"
            )
        with tempfile.TemporaryDirectory(prefix="sp-s3-") as folder:
            issued = initialize(
                folder, operator=operator, operator_credential=operator_credential
            )
            records.create(Path(folder) / "gate.db")
        return issued
    token = _mint_api_key() if operator_credential is None else operator_credential
    _require_api_key_shape(token)
    root = Path(data_dir)
    database = root / "gate.db"
    root.mkdir(parents=True, exist_ok=True)
    (root / "blobs").mkdir(exist_ok=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA)
        if connection.execute(
            "SELECT value FROM meta WHERE key = 'initialized'"
        ).fetchone():
            raise AlreadyInitializedError(
                f"gate data directory is already initialized: {root}"
            )
        connection.execute("PRAGMA journal_mode=WAL")
        _require_safe_actor_name(operator)
        actor_id = format_address("actor", uuid4().hex)
        created_at = utc_now()
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "INSERT INTO scopes (id, segment, parent_id) VALUES (?, '/', NULL)",
            (ROOT_SCOPE,),
        )
        connection.executemany(
            "INSERT INTO act_policies (act, scope_id, human_hand, four_eyes, version) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                (
                    spec.name,
                    ROOT_SCOPE,
                    int(spec.human_hand),
                    int(spec.four_eyes),
                    POLICY_VERSION,
                )
                for spec in ACTION_SPECS
            ),
        )
        connection.execute(
            "INSERT INTO actors (id, name, kind, role, created_at) VALUES (?, ?, 'human', 'operator', ?)",
            (actor_id, operator, created_at),
        )
        connection.execute(
            "INSERT INTO actor_keys (token_hash, actor_id) VALUES (?, ?)",
            (_token_hash(token), actor_id),
        )
        connection.executemany(
            "INSERT INTO grants (actor_id, act, scope_id, effect, expires_at) VALUES (?, ?, ?, ?, NULL)",
            (
                (actor_id, act, ROOT_SCOPE, effect)
                for act, effect in ROLE_BUNDLES["operator"]
            ),
        )
        connection.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            (
                ("initialized", created_at),
                ("schema_version", SCHEMA_VERSION),
                ("residence_id", format_address("residence", uuid4().hex)),
            ),
        )
        connection.execute(
            "INSERT INTO schema_migrations (from_version, to_version, applied_at) "
            "VALUES (NULL, ?, ?)",
            (SCHEMA_VERSION, created_at),
        )
        connection.commit()
    return IssuedActor(
        actor=Actor(
            id=actor_id,
            name=operator,
            kind="human",
            role="operator",
            created_at=created_at,
        ),
        key=token,
    )


class GateStore(
    _Actors, _Scopes, _Instances, _Decisions, _Ledger, _Evals, _Replay, _Templates, _ScopeTransfers
):
    """Transactional registry and record operations used only by the Gate process."""

    def __init__(
        self,
        data_dir: str | Path | S3Records,
        *,
        pdp: PolicyDecisionPoint | None = None,
    ) -> None:
        # On S3 records the folder is their local index (`sp.store._s3`), held
        # until this store closes: each commit ships to S3 first, through the
        # connections `connect` opens.
        self.records = records_for(data_dir)
        self._let_go: Callable[[], Any] | None = None
        if self.records is None:
            self.data_dir = Path(data_dir)
        else:
            self._let_go = self.records.hold(self)
            self.data_dir = self.records.materialize()
        self.database = self.data_dir / "gate.db"
        if not self.database.is_file():
            raise RuntimeError(
                f"gate is not initialized: {self.data_dir}; run gate init first"
            )
        # `connect` is resolved per open, never captured: a caller that swaps
        # it on the instance (the race tests install a trace callback that
        # way) would otherwise watch the pool open connections it cannot see.
        self._connections = ConnectionPool(self.database, lambda: self.connect())
        try:
            self._evolve_schema()
            self._require_current_schema()
            self._ensure_wal()
            self._reconcile_projections()
        except BaseException:
            self.close()
            raise
        self._local_pdp = (
            LocalPolicyDecisionPoint(self.borrow) if pdp is None else None
        )
        self.pdp = pdp or self._local_pdp

    def connect(self) -> sqlite3.Connection:
        """A fresh connection the caller owns and must close.

        Every seam reaches storage through :meth:`borrow` instead; this stays
        for callers that genuinely want a connection of their own.
        """
        if self.records is None:
            connection = sqlite3.connect(self.database, timeout=30.0)
        else:
            connection = sqlite3.connect(
                self.database, timeout=30.0, factory=ShippingConnection
            )
            connection.records, connection.root = self.records, self.data_dir
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    def borrow(self) -> AbstractContextManager[sqlite3.Connection]:
        """A pooled connection for the length of one store operation.

        Reused by this thread only, and handed back — never closed — when the
        block ends; an uncommitted transaction is rolled back on the way out,
        exactly as closing it did. On S3 records the outermost borrow holds
        this process's log position (`S3Records.one_position`): a refresh
        takes other servers' writes in only between verbs.
        """
        if self.records is None:
            return self._connections.borrow()
        return self._held()

    @contextmanager
    def _held(self) -> Iterator[sqlite3.Connection]:
        assert self.records is not None
        with self.records.one_position(), self._connections.borrow() as connection:
            yield connection

    def refresh(self) -> int | None:
        """Take in what other processes wrote to these records (`S3Records.refresh`), and return the log position
        reached. A folder's store reads its database itself, always current: it has no log position (None)."""
        return None if self.records is None else self.records.refresh()

    def follow(self) -> None:
        """Bring S3 records within their ``max_staleness`` (`S3Records.follow`); a folder's are always current."""
        if self.records is not None:
            self.records.follow()

    def close(self) -> None:
        """Release every connection this store pooled, and its hold on S3
        records' local index. Idempotent; a folder's store opens again on use."""
        self._connections.close()
        if self._let_go is not None:
            self._let_go()

    def __enter__(self) -> GateStore:
        return self

    def __exit__(self, *exception: object) -> None:
        self.close()

    def _ensure_wal(self) -> None:
        deadline = time.monotonic() + 30.0
        while True:
            with self.borrow() as connection:
                try:
                    row = connection.execute("PRAGMA journal_mode=WAL").fetchone()
                except sqlite3.OperationalError as error:
                    if (
                        "locked" not in str(error).lower()
                        or time.monotonic() >= deadline
                    ):
                        raise
                else:
                    if row is None or str(row[0]).lower() != "wal":
                        raise RuntimeError("gate storage could not enter WAL mode")
                    return
            time.sleep(0.01)

    def _evolve_schema(self) -> None:
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                try:
                    row = connection.execute(
                        "SELECT value FROM meta WHERE key='schema_version'"
                    ).fetchone()
                except sqlite3.OperationalError as error:
                    raise RuntimeError(
                        "incompatible store schema: schema metadata is missing"
                    ) from error
                if row is None:
                    raise RuntimeError(
                        "incompatible store schema: schema version is missing"
                    )

                starting_version = str(row["value"])
                version = starting_version
                path: list[tuple[str, str, tuple[str, ...]]] = []
                while version != SCHEMA_VERSION:
                    try:
                        version_number = int(version)
                        supported_number = int(SCHEMA_VERSION)
                    except ValueError as error:
                        raise RuntimeError(
                            f"incompatible store schema: unsupported version {version!r}"
                        ) from error
                    if version_number > supported_number:
                        raise RuntimeError(
                            "incompatible store schema: version "
                            f"{version} is newer than supported {SCHEMA_VERSION}"
                        )
                    if version not in SCHEMA_MIGRATIONS:
                        raise RuntimeError(
                            "incompatible store schema: no migration path from "
                            f"{starting_version} to {SCHEMA_VERSION}"
                        )
                    next_version, statements = SCHEMA_MIGRATIONS[version]
                    path.append((version, next_version, statements))
                    version = next_version

                for from_version, to_version, statements in path:
                    for statement in statements:
                        connection.execute(statement)
                    applied_at = utc_now()
                    connection.execute(
                        "INSERT INTO schema_migrations "
                        "(from_version, to_version, applied_at) VALUES (?, ?, ?)",
                        (from_version, to_version, applied_at),
                    )
                    connection.execute(
                        "UPDATE meta SET value=? WHERE key='schema_version'",
                        (to_version,),
                    )
                if path:
                    self._validate_current_schema(connection)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _validate_current_schema(self, connection: sqlite3.Connection) -> None:
        required_columns = {
            "schema_migrations": ("from_version", "to_version", "applied_at"),
            "actors": ("sponsor", "expires_at", "revoked_at"),
            "grants": ("expires_at", "attributes"),
            "act_policies": ("four_eyes",),
            "runnables": ("scope_id", "under"),
            "manifests": ("predecessor_digest",),
            "scopes": ("segment", "retired_at"),
            "instances": ("scope_id", "retired_at"),
            "instance_aliases": ("alias", "name", "created_at"),
            "edges": ("mode", "selector"),
            "idempotency_replays": ("request_hash", "completed_at"),
        }
        version = connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        if version is None or str(version["value"]) != SCHEMA_VERSION:
            raise RuntimeError(
                "incompatible store schema: expected version "
                f"{SCHEMA_VERSION}"
            )
        for table, columns in required_columns.items():
            for column in columns:
                try:
                    connection.execute(f"SELECT {column} FROM {table} LIMIT 0").fetchall()
                except sqlite3.OperationalError as error:
                    raise RuntimeError(
                        "incompatible store schema: required column "
                        f"{table}.{column} is missing; use a fresh data directory"
                    ) from error
        recorded_acts = {
            str(row["act"])
            for row in connection.execute(
                "SELECT act FROM act_policies WHERE scope_id=?", (ROOT_SCOPE,)
            ).fetchall()
        }
        missing_acts = [
            spec.name for spec in ACTION_SPECS if spec.name not in recorded_acts
        ]
        if missing_acts:
            raise RuntimeError(
                "incompatible store schema: native action policies are missing: "
                + ", ".join(missing_acts)
            )
        recorded = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE to_version=?",
            (SCHEMA_VERSION,),
        ).fetchone()
        if recorded is None:
            raise RuntimeError(
                "incompatible store schema: current migration is not recorded"
            )
        residence = connection.execute(
            "SELECT value FROM meta WHERE key='residence_id'"
        ).fetchone()
        if (
            residence is None
            or re.fullmatch(
                r"sp://residence/[0-9a-f]{32}", str(residence["value"])
            )
            is None
        ):
            raise RuntimeError(
                "incompatible store schema: Residence identity is missing or invalid"
            )

    def _require_current_schema(self) -> None:
        with self.borrow() as connection:
            self._validate_current_schema(connection)
