"""The idempotency-replay ledger seam (P14 — transport honesty).

One table, three verbs. Every mutating request the gate accepts is keyed by
(actor, Idempotency-Key) and bound to its canonical request hash; the ledger
arbitrates exactly-once execution:

- ``begin_replay`` atomically claims the key (BEGIN IMMEDIATE): exactly one
  concurrent caller wins the claim and executes; everyone else learns the
  truth — a stored response to re-deliver, a payload mismatch to refuse, or
  a still-in-flight original to wait on.
- ``complete_replay`` stores the final response bytes (secret-minting routes
  store them already redacted — the secret never enters this table).
- ``fail_replay`` records a synthetic 500 for a crashed handler so a same-key
  retry re-delivers the failure instead of executing a second time.

Retention: completed rows older than ``_RETENTION_HOURS`` are swept
opportunistically inside each claim transaction. Keys are per-logical-call
UUIDs minted by the client, so the window only has to cover a retry burst.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

_RETENTION_HOURS = 24


@dataclass(frozen=True)
class StoredReplay:
    """One ledger row, read back for arbitration or re-delivery."""

    request_hash: str
    status_code: int | None
    media_type: str | None
    body: bytes | None
    completed: bool


@dataclass(frozen=True)
class ReplayClaim:
    """The outcome of claiming (actor, key) for one request hash."""

    outcome: Literal["execute", "replay", "mismatch", "in-flight"]
    stored: StoredReplay | None = None


class _Replay:
    """GateStore seam: the idempotency-replay ledger."""

    def borrow(
        self,
    ) -> AbstractContextManager[sqlite3.Connection]:  # provided by GateStore
        raise NotImplementedError

    def begin_replay(
        self, *, actor_id: str, key: str, request_hash: str
    ) -> ReplayClaim:
        """Atomically claim (actor, key); the claim decides who executes."""
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(hours=_RETENTION_HOURS)).isoformat()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM idempotency_replays "
                "WHERE completed_at IS NOT NULL AND created_at < ?",
                (cutoff,),
            )
            row = connection.execute(
                "SELECT request_hash, status_code, media_type, body, completed_at "
                "FROM idempotency_replays WHERE actor_id = ? AND key = ?",
                (actor_id, key),
            ).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO idempotency_replays "
                    "(actor_id, key, request_hash, created_at) VALUES (?, ?, ?, ?)",
                    (actor_id, key, request_hash, now.isoformat()),
                )
                connection.commit()
                return ReplayClaim(outcome="execute")
            connection.commit()
        stored = _stored(row)
        if stored.request_hash != request_hash:
            return ReplayClaim(outcome="mismatch", stored=stored)
        if not stored.completed:
            return ReplayClaim(outcome="in-flight", stored=stored)
        return ReplayClaim(outcome="replay", stored=stored)

    def replay_row(self, *, actor_id: str, key: str) -> StoredReplay | None:
        """Read one ledger row (the in-flight waiter's poll)."""
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT request_hash, status_code, media_type, body, completed_at "
                "FROM idempotency_replays WHERE actor_id = ? AND key = ?",
                (actor_id, key),
            ).fetchone()
        return None if row is None else _stored(row)

    def complete_replay(
        self,
        *,
        actor_id: str,
        key: str,
        status_code: int,
        media_type: str | None,
        body: bytes,
    ) -> None:
        """Store the final response for (actor, key) — the replayed bytes."""
        with self.borrow() as connection:
            connection.execute(
                "UPDATE idempotency_replays SET status_code = ?, media_type = ?, "
                "body = ?, completed_at = ? WHERE actor_id = ? AND key = ?",
                (
                    status_code,
                    media_type,
                    body,
                    datetime.now(timezone.utc).isoformat(),
                    actor_id,
                    key,
                ),
            )
            connection.commit()

    def release_replay(self, *, actor_id: str, key: str) -> None:
        """Free an unanswered claim whose act wrote nothing (it met
        ``StoreMoved``): a retry with the same key executes, once."""
        with self.borrow() as connection:
            connection.execute(
                "DELETE FROM idempotency_replays "
                "WHERE actor_id = ? AND key = ? AND completed_at IS NULL",
                (actor_id, key),
            )
            connection.commit()

    def fail_replay(self, *, actor_id: str, key: str) -> None:
        """Seal a crashed attempt: a same-key retry re-delivers this 500
        instead of executing a second time (no double-mint even when the
        crash landed after a commit)."""
        body = json.dumps(
            {
                "detail": (
                    "the original request with this Idempotency-Key raised "
                    "before a response was stored; its outcome is unknown — "
                    "inspect the records, then retry with a NEW key if the "
                    "act did not happen"
                )
            }
        ).encode("utf-8")
        self.complete_replay(
            actor_id=actor_id,
            key=key,
            status_code=500,
            media_type="application/json",
            body=body,
        )


def _stored(row: sqlite3.Row) -> StoredReplay:
    return StoredReplay(
        request_hash=str(row["request_hash"]),
        status_code=(
            int(row["status_code"]) if row["status_code"] is not None else None
        ),
        media_type=(
            str(row["media_type"]) if row["media_type"] is not None else None
        ),
        body=bytes(row["body"]) if row["body"] is not None else None,
        completed=row["completed_at"] is not None,
    )
