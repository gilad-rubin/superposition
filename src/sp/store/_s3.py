"""Superposition's records in S3: each write lands there before its call returns, and an open reads them back.

A deployment whose disk is wiped on restart (a container host with no volume) keeps its records in a bucket. The
layout is Delta Lake's transaction log (its PROTOCOL.md: numbered commit files under one prefix, a checkpoint now and
then, put-if-absent on the next number as the one referee between writers), over the store's own SQLite schema:

    <prefix>/log/<seq>.json        one committed transaction: its writing statements and their parameters, in order
    <prefix>/snapshot/<seq>.db     the whole database as of <seq>, where an open starts reading
    <prefix>/blobs/<digest>.json   instance content, by its digest
    <prefix>/session_secret        the gate's cookie-signing secret

A write transaction ships its statements as ``log/<seq + 1>`` (``If-None-Match: *``) before SQLite commits it, so the
call returns only once S3 holds it. A process that wrote that number first makes this put fail: the transaction rolls
back and the call raises ``StoreMoved``, so a second writer can lose nothing. A put whose answer was lost is read back:
the bytes it sent are there, so it landed and is never written again. An open reads the newest snapshot and replays the
log after it into a local file. That file is only the index the store queries; nothing is ever copied to S3 from it,
except a snapshot, which is the log folded.

Servers sharing the records follow each other's writes (`S3Records.refresh`): each reads the entries after its
position, one GET each and one for the number not yet written, and applies them to its index as one SQLite
transaction, so a reader sees the position before the batch or after it, never part of it. Each store verb answers
from one position, a writing server's as a reading's (`S3Records.one_position`): a refresh takes its batch in only
between verbs, so a query's count and its rows, and the scopes it reads to check them, are read at one position.

Statements are replayed, not row images (rqlite's unit): the store writes only through ``execute``/``executemany`` on
its own connections, computes every clock and id in Python, and calls no non-deterministic SQL function, so the same
statements on the same state give the same state. A statement that changed no row is not shipped; DDL always is.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import secrets
import sqlite3
import tempfile
import threading
from collections.abc import Iterable, Sequence
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Any

from sp.errors import StoreMoved

logger = logging.getLogger("sp.store.s3")

#: A transaction that changed nothing reads as one of these, and is never shipped.
_READS = re.compile(
    r"^\s*(SELECT|PRAGMA|BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE|EXPLAIN|VALUES|ANALYZE|VACUUM|REINDEX)\b",
    re.IGNORECASE,
)
_DDL = re.compile(r"^\s*(CREATE|DROP|ALTER)\b", re.IGNORECASE)
#: How many shipped transactions an open may replay before the store folds them into a snapshot.
CHECKPOINT_EVERY = 200
#: How many log objects an open reads at once.
READS_AT_ONCE = 16
#: How long a refresh waits for a local write in flight to finish with the index (SQLite's busy timeout).
_LOCAL_WAIT_SECONDS = 30.0
_SEQ_DIGITS = 12
_PRECONDITION = {"PreconditionFailed", "412", "ConditionalRequestConflict"}
_MISSING = {"NoSuchKey", "404", "NotFound"}


def _code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        return str((response.get("Error") or {}).get("Code") or "")
    return ""


def _encode(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"b64": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        return {key: _encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"b64"}:
            return base64.b64decode(value["b64"])
        return {key: _decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode(item) for item in value]
    return value


def _seq_key(prefix: str, folder: str, seq: int, suffix: str) -> str:
    return f"{prefix}{folder}/{seq:0{_SEQ_DIGITS}d}{suffix}"


def _seq_of(key: str) -> int:
    return int(key.rsplit("/", 1)[1].split(".", 1)[0])


class S3Records:
    """Where one gate world keeps its records: a bucket and a prefix.

    Pass it wherever a data directory goes (``sp.init_gate``, ``sp.open``, ``create_app``), or an ``s3://bucket/prefix``
    URL, which builds one with boto3's default client. ``client`` is any boto3 S3 client, for an endpoint or keys of the
    host's own. One instance is one open world in this process: the stores built on it share its local index and its
    place in the log.

    ``writes=False`` is a reading's (`sp.read`): its local index takes the log as it stands and the store's own upkeep
    on open, and nothing of it ever reaches the bucket. Its one S3 write would be a put, and every put is refused.
    """

    def __init__(
        self,
        url: str | None = None,
        *,
        bucket: str | None = None,
        prefix: str = "",
        client: Any = None,
        writes: bool = True,
    ) -> None:
        if url is not None:
            if not url.startswith("s3://"):
                raise ValueError(f"not an s3:// URL: {url!r}")
            bucket, _, prefix = url.removeprefix("s3://").partition("/")
        if not bucket:
            raise ValueError("S3Records needs a bucket")
        self.bucket = bucket
        cleaned = prefix.strip("/")
        self.prefix = f"{cleaned}/" if cleaned else ""
        if client is None:
            import boto3

            client = boto3.client("s3")
        self.client = client
        self.writes = writes
        self._lock = threading.RLock()
        self._root: Path | None = None
        self._seq = 0
        self._checkpointed = 0
        self._broken: Exception | None = None
        self._verbs = _Verbs()

    def __repr__(self) -> str:
        return f"S3Records('s3://{self.bucket}/{self.prefix}')"

    @property
    def url(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}"

    # -- objects ------------------------------------------------------------

    def reading(self) -> S3Records:
        """These records again, for a reading: its own local index, and no write to the bucket."""
        return S3Records(bucket=self.bucket, prefix=self.prefix, client=self.client, writes=False)

    def _put(self, key: str, body: bytes, *, create: bool) -> bool:
        """Write one object; with ``create``, only where nothing is: False when something else already was.

        A create that fails is read back before it is believed: when the object holds exactly ``body``, this put
        landed and only its answer was lost (a timeout, or the client's own retry meeting its first try), so it counts
        as written."""
        if not self.writes:
            raise PermissionError(f"a reading never writes to the records it reads: {self.url}")
        guard = {"IfNoneMatch": "*"} if create else {}
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=body, **guard)
        except Exception as error:
            if not create:
                raise
            held = self._get(key)
            if held == body:
                logger.info("gate records at %s: %s landed though its answer was lost", self.url, key)
                return True
            if held is not None or _code(error) in _PRECONDITION:
                return False
            raise
        return True

    def _get(self, key: str) -> bytes | None:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
        except Exception as error:
            if _code(error) in _MISSING:
                return None
            raise
        return response["Body"].read()

    def _keys(self, folder: str, *, after: str | None = None) -> list[str]:
        """Each key under ``folder`` once, in order: some S3-compatible stores list a key again at the top of the next page."""
        keys: set[str] = set()
        paginator = self.client.get_paginator("list_objects_v2")
        pages = paginator.paginate(
            Bucket=self.bucket,
            Prefix=f"{self.prefix}{folder}/",
            **({"StartAfter": after} if after else {}),
        )
        for page in pages:
            keys.update(item["Key"] for item in page.get("Contents", []))
        return sorted(keys)

    # -- the world ----------------------------------------------------------

    def initialized(self) -> bool:
        return bool(self._keys("snapshot"))

    def create(self, database: Path) -> None:
        """Make ``database`` (a freshly initialized gate.db) the world's first snapshot, and adopt it as this process's
        index. A world that exists already refuses."""
        from sp.store._base import AlreadyInitializedError

        with closing(sqlite3.connect(database)) as connection:
            connection.execute(*_stamp_statement(0))
            connection.commit()
        if self.initialized() or not self._put(
            _seq_key(self.prefix, "snapshot", 0, ".db"), _image(database)[0], create=True
        ):
            raise AlreadyInitializedError(f"gate records are already initialized: {self.url}")
        with self._lock:
            self._root, self._seq, self._checkpointed = database.parent, 0, 0

    def materialize(self) -> Path:
        """The local folder this world's store reads, built once per process: the newest snapshot, then every
        transaction logged after it, replayed in order."""
        with self._lock:
            if self._root is not None:
                return self._root
            snapshots = self._keys("snapshot")
            if not snapshots:
                raise RuntimeError(f"gate is not initialized: {self.url}; run gate init first")
            base = _seq_of(snapshots[-1])
            image = self._get(snapshots[-1])
            if image is None:
                raise RuntimeError(f"gate snapshot vanished while opening: {snapshots[-1]}")
            root = Path(tempfile.mkdtemp(prefix="sp-s3-"))
            (root / "blobs").mkdir()
            database = root / "gate.db"
            database.write_bytes(image)
            logs = self._keys("log", after=_seq_key(self.prefix, "log", base, ".json"))
            with ThreadPoolExecutor(max_workers=READS_AT_ONCE) as pool:
                bodies = list(pool.map(self._get, logs))
            seq = base
            with closing(sqlite3.connect(database)) as connection:
                for key, body in zip(logs, bodies):
                    if body is None or _seq_of(key) != seq + 1:
                        raise RuntimeError(f"gate log has a gap after {seq}: {key}")
                    connection.execute("BEGIN")
                    _apply(connection, json.loads(body)["statements"])
                    connection.commit()
                    seq += 1
            self._root, self._seq, self._checkpointed = root, seq, base
        if seq - base >= CHECKPOINT_EVERY:
            self.checkpoint()
        return root

    @property
    def position(self) -> int:
        """The newest log entry this process's index holds: 0 for a world just born, and before it opens."""
        return self._seq

    def one_position(self) -> AbstractContextManager[None]:
        """Hold this process's position for one store verb: verbs run side by side, and a refresh waits for those in
        flight before it takes its batch in. The store's ``borrow`` holds it; a borrow nested inside one is free."""
        return self._verbs.verb()

    def refresh(self) -> int:
        """Bring this process's index up to the newest committed entry, and return that position.

        Reads only what comes after its position: one GET per new entry, and one for the number not yet written,
        never a listing of the log. The new entries apply to the index as one SQLite transaction, so a query sees
        the index before them or after them, never between, and only between store verbs (`one_position`), so no verb
        answers from two positions. A writer that met ``StoreMoved`` refreshes, then writes again; a write whose local
        commit failed after it landed in S3 comes back from the log here."""
        with self._lock:
            if self._root is None:
                self.materialize()
                return self._seq
            root, start = self._root, self._seq
        seq, fetched = start, []
        while (body := self._get(_seq_key(self.prefix, "log", seq + 1, ".json"))) is not None:
            seq += 1
            fetched.append((seq, json.loads(body)["statements"]))
        with (
            self._verbs.between(),
            closing(sqlite3.connect(root / "gate.db", timeout=_LOCAL_WAIT_SECONDS)) as connection,
        ):
            # The index's write lock before this world's lock: a transaction being shipped holds them in that order.
            connection.execute("BEGIN IMMEDIATE")
            with self._lock:
                for number, statements in fetched:
                    if number > self._seq:  # an entry this process wrote itself meanwhile is in its index already
                        _apply(connection, statements)
                connection.commit()
                self._seq = max(self._seq, seq)
                self._broken = None
                return self._seq

    def ship(self, connection: sqlite3.Connection, statements: list[Any], commit: Any) -> None:
        """Log one transaction as the next number, then commit it locally; both under this world's lock, so the log's
        order is the commit order. A refused put leaves the transaction open for the caller to roll back. A reading's
        transaction is only the store's upkeep of its own index on open: committed there, never logged."""
        if not self.writes:
            commit()
            return
        with self._lock:
            if self._broken is not None:
                raise StoreMoved(f"gate records stopped matching this process: {self._broken}; refresh")
            seq = self._seq + 1
            stamp = _stamp_statement(seq)
            sqlite3.Connection.execute(connection, *stamp)
            body = json.dumps({"seq": seq, "statements": [*statements, list(stamp)]}).encode("utf-8")
            if not self._put(_seq_key(self.prefix, "log", seq, ".json"), body, create=True):
                raise StoreMoved(
                    f"another process wrote gate record {seq} at {self.url} since this one last read it; refresh"
                )
            try:
                commit()
            except Exception as error:
                self._broken = error
                raise
            self._seq = seq
            due = seq - self._checkpointed >= CHECKPOINT_EVERY
        if due:
            try:
                self.checkpoint()
            except Exception:
                # The write is in S3 and committed; a missed fold only makes the next open replay more.
                logger.warning("gate records at %s: folding the log into a snapshot failed", self.url, exc_info=True)

    def checkpoint(self) -> None:
        """Fold the log into a snapshot at the number the database itself records, so an open reads one image and
        the short log after it. A reading leaves the folding to the world's writer."""
        if not self.writes:
            return
        image, seq = _image(self.materialize() / "gate.db")
        self._put(_seq_key(self.prefix, "snapshot", seq, ".db"), image, create=True)
        with self._lock:
            self._checkpointed = max(self._checkpointed, seq)

    # -- files beside the database -------------------------------------------

    def put_blob(self, digest: str, encoded: bytes) -> None:
        self._put(f"{self.prefix}blobs/{digest}.json", encoded, create=True)

    def get_blob(self, digest: str) -> bytes | None:
        return self._get(f"{self.prefix}blobs/{digest}.json")

    def session_secret(self) -> str:
        """The gate's cookie-signing secret: minted once for the world, by whichever process asks first."""
        key = f"{self.prefix}session_secret"
        held = self._get(key)
        if held is None:
            self._put(key, secrets.token_urlsafe(48).encode("utf-8"), create=True)
            held = self._get(key)
        assert held is not None
        return held.decode("utf-8").strip()


class _Verbs:
    """The store verbs in flight on one process's index, and the refresh that waits for them.

    A shared hold: verbs run side by side, each thread's outermost borrow counted once, and a refresh takes the index
    alone. A verb may start while a refresh waits, so nothing a verb waits on (the in-process gate's own thread
    answering it) can wait behind that refresh; a refresh waits at most for the verbs in flight, each milliseconds."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._running = 0
        self._refreshing = False
        self._depth = threading.local()

    @contextmanager
    def verb(self) -> Iterator[None]:
        depth = getattr(self._depth, "n", 0)
        if depth == 0:
            with self._changed:
                self._changed.wait_for(lambda: not self._refreshing)
                self._running += 1
        self._depth.n = depth + 1
        try:
            yield
        finally:
            self._depth.n = depth
            if depth == 0:
                with self._changed:
                    self._running -= 1
                    self._changed.notify_all()

    @contextmanager
    def between(self) -> Iterator[None]:
        if getattr(self._depth, "n", 0):
            raise RuntimeError("a refresh inside a store verb would answer that verb from two positions")
        with self._changed:
            self._changed.wait_for(lambda: not self._refreshing and not self._running)
            self._refreshing = True
        try:
            yield
        finally:
            with self._changed:
                self._refreshing = False
                self._changed.notify_all()


def _stamp_statement(seq: int) -> tuple[str, tuple[str]]:
    return (
        "INSERT INTO meta (key, value) VALUES ('s3_seq', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(seq),),
    )


def _image(database: Path) -> tuple[bytes, int]:
    """A consistent image of ``database``, its WAL included (read through SQLite's backup, never the file), and the
    log number it holds. The backup goes to a file, not ``serialize()``: SQLite builds without
    ``SQLITE_ENABLE_DESERIALIZE`` (RHEL 9's 3.34.1) give Python no ``Connection.serialize``."""
    with tempfile.TemporaryDirectory(prefix="sp-s3-image-") as folder:
        copy = Path(folder) / "gate.db"
        with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(copy)) as target:
            source.backup(target)
            row = target.execute("SELECT value FROM meta WHERE key = 's3_seq'").fetchone()
        return copy.read_bytes(), int(row[0])


def _apply(connection: sqlite3.Connection, statements: Iterable[Sequence[Any]]) -> None:
    """One logged transaction's statements, inside the caller's open transaction."""
    for statement in statements:
        sql, params, *many = statement
        if many and many[0] == "many":
            connection.executemany(sql, [_decode(row) for row in params])
        else:
            connection.execute(sql, _decode(params))


class ShippingConnection(sqlite3.Connection):
    """A store connection whose committed writes go to S3 first (`S3Records.ship`).

    The store writes only through ``execute`` and ``executemany``; each statement that changed a row, and each DDL, is
    kept until ``commit`` ships them as one transaction. ``executescript`` commits on its own inside SQLite, past
    this record, so it is refused here.
    """

    records: S3Records

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._pending: list[list[Any]] = []

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:  # type: ignore[override]
        before = self.total_changes
        cursor = super().execute(sql, parameters)
        self._keep(sql, before, [sql, _encode(parameters)])
        return cursor

    def executemany(self, sql: str, seq_of_parameters: Iterable[Any], /) -> sqlite3.Cursor:  # type: ignore[override]
        rows = [list(row) if isinstance(row, (list, tuple)) else row for row in seq_of_parameters]
        before = self.total_changes
        cursor = super().executemany(sql, rows)
        self._keep(sql, before, [sql, _encode(rows), "many"])
        return cursor

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:  # type: ignore[override]
        raise TypeError("a store on S3 writes through execute, never executescript: its commit would skip the log")

    def _keep(self, sql: str, before: int, statement: list[Any]) -> None:
        if _READS.match(sql) or (self.total_changes == before and not _DDL.match(sql)):
            return
        self._pending.append(statement)
        if not self.in_transaction:
            # Autocommitted already (DDL outside a transaction): log it as its own transaction.
            self.commit()

    def commit(self) -> None:
        pending, self._pending = self._pending, []
        if not pending:
            super().commit()
            return
        try:
            self.records.ship(self, pending, super().commit)
        except BaseException:
            self._pending = []
            raise

    def rollback(self) -> None:
        self._pending = []
        super().rollback()


_OPENED: dict[str, S3Records] = {}
_OPENED_LOCK = threading.Lock()


def records_for(data_dir: Any) -> S3Records | None:
    """The S3 records a data directory names: itself, one ``s3://`` URL opened once per process, or None for a path."""
    if isinstance(data_dir, S3Records):
        return data_dir
    if isinstance(data_dir, str) and data_dir.startswith("s3://"):
        url = data_dir.rstrip("/") + "/"
        with _OPENED_LOCK:
            if url not in _OPENED:
                _OPENED[url] = S3Records(url)
            return _OPENED[url]
    return None


def local_dir(data_dir: Any) -> Path:
    """The folder on this machine a store reads: the data directory itself, or the S3 records' local index."""
    records = records_for(data_dir)
    return records.materialize() if records is not None else Path(data_dir)
