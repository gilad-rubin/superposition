"""A scope moves between worlds with its people (ADR 0027).

ADR 0006 names a residence change: export a scope's subtree, and its addresses, history and grants survive. This is
that move for the people of a scope: who holds rights in it, with their keys (a key is only its hash in the records,
so it signs in the same in the world that takes it in), their rights there, and the decisions made there. A workspace
that ran its own world joins one world under its own scope, and each of its people keeps their key and record.

Export reads (a reading's records hold every row already, ADR 0017). Import is the root operator's: it registers
people whose keys it never saw, so no delegated right reaches it. Taking the same transfer in again writes nothing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from sp.records import (
    Actor,
    Json,
    ScopeTransfer,
    ScopeTransferActor,
    ScopeTransferGrant,
    ScopeTransferReceipt,
    ScopeTransferScope,
    utc_now,
)
from sp.store._actors import _require_safe_actor_name
from sp.store._base import GateRefusal

#: A decision that names a record moves with that record (its instance's transfer), never with a scope's people.
_ABOUT_A_RECORD = "from_manifest IS NOT NULL OR to_manifest IS NOT NULL OR option_targets != '{}'"


def _marks(values: Any) -> str:
    return ",".join("?" * len(values))


class _ScopeTransfers:
    """scope-transfer seam methods of GateStore (composed in sp.store._core)."""

    def export_scope_transfer(self, scope_id: str) -> ScopeTransfer:
        """The scope's people, their rights in it and the decisions made in it, as another world takes them in."""
        subtree = sorted(self.scope_descendants(scope_id))
        with self.borrow() as connection:
            top = self._display_path(connection, scope_id)

            def path_of(scope: str) -> str:
                return self._display_path(connection, scope).removeprefix(top).strip("/")

            scopes = [
                ScopeTransferScope(id=row["id"], path=path_of(row["id"]), retired_at=row["retired_at"])
                for row in connection.execute(f"SELECT * FROM scopes WHERE id IN ({_marks(subtree)})", subtree)
            ]
            paths = {scope.id: scope.path for scope in scopes}
            grants = [
                ScopeTransferGrant(
                    actor=row["actor_id"], act=row["act"], path=paths[row["scope_id"]], effect=row["effect"],
                    expires_at=row["expires_at"], attributes=json.loads(row["attributes"]),
                )
                for row in connection.execute(
                    f"SELECT * FROM grants WHERE scope_id IN ({_marks(subtree)}) ORDER BY actor_id, act, scope_id, effect",
                    subtree,
                )
            ]
            decisions: list[Json] = []
            for row in connection.execute(
                f"SELECT * FROM decisions WHERE scope_id IN ({_marks(subtree)}) AND NOT ({_ABOUT_A_RECORD}) "
                "ORDER BY created_at, id",
                subtree,
            ):
                decision = dict(row)
                decision["path"] = paths[decision.pop("scope_id")]
                decisions.append(decision)
            named = {grant.actor for grant in grants} | {
                who for decision in decisions for who in (decision["proposed_by"], decision["resolved_by"]) if who
            }
            actors = [
                ScopeTransferActor(
                    id=row["id"], name=row["name"], kind=row["kind"], created_at=row["created_at"],
                    expires_at=row["expires_at"], revoked_at=row["revoked_at"],
                    key_hashes=[] if row["role"] == "operator" and row["sponsor"] is None else [
                        key["token_hash"]
                        for key in connection.execute(
                            "SELECT token_hash FROM actor_keys WHERE actor_id = ? ORDER BY token_hash", (row["id"],)
                        )
                    ],
                )
                for row in (connection.execute(
                    f"SELECT * FROM actors WHERE id IN ({_marks(named)}) ORDER BY seq", sorted(named)
                ) if named else [])
            ]
            unsigned: Json = {
                "format_version": 1,
                "source_residence": self._residence_id(connection),
                "scope": top,
                "scopes": [scope.model_dump(mode="json") for scope in scopes],
                "actors": [actor.model_dump(mode="json") for actor in actors],
                "grants": [grant.model_dump(mode="json") for grant in grants],
                "decisions": decisions,
            }
        digest = hashlib.sha256(
            json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        return ScopeTransfer(**unsigned, digest=f"sha256:{digest}")

    def import_scope_transfer(
        self,
        acting: Actor,
        *,
        transfer: ScopeTransfer,
        under: str,
        names: dict[str, str],
        reason: str,
    ) -> ScopeTransferReceipt:
        """Take a scope's people, their rights and its decisions in under ``under``, all or nothing.

        The transfer's top is ``under``; each scope beneath it is the one at its path here, made where none is. Each
        person comes in with their keys, sponsored by the operator who takes them in, by ``names[id]`` where given,
        else by their own name; one already here (the same id) is not taken in again.

        Raises:
            GateRefusal: the acting actor is not the root operator.
            ValueError: the transfer was changed since export, comes from this same world, or brings a name or a key
                another actor holds here (each named; rename them with ``names``).
        """
        if not reason.strip():
            raise ValueError("a scope's move-in needs a reason")
        if transfer.digest != transfer.computed_digest():
            raise ValueError("scope transfer digest does not match its payload")
        if acting.sponsor is not None or acting.role != "operator":
            raise GateRefusal(
                "a scope's people move in only by the root operator: it registers keys no one here minted"
            )
        under = self.get_scope(under).id
        held = self.authorize(acting, act="actors.register")
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(acting, act="actors.register", connection=connection, held=held)
            residence = self._residence_id(connection)
            if residence == transfer.source_residence:
                raise ValueError("a scope moves in only from another world")
            here, scopes = self._scopes_here(connection, transfer, under=under, acting=acting, reason=reason, authz=authz)
            brought = self._people_here(connection, transfer, names=names, acting=acting, reason=reason, authz=authz)
            grants = 0
            for grant in transfer.grants:
                grants += connection.execute(
                    "INSERT OR IGNORE INTO grants (actor_id, act, scope_id, effect, expires_at, attributes) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (grant.actor, grant.act, here[grant.path], grant.effect, grant.expires_at,
                     json.dumps(grant.attributes, sort_keys=True, separators=(",", ":"), ensure_ascii=False)),
                ).rowcount
            decisions = self._decisions_here(connection, transfer, here=here)
            connection.commit()
        return ScopeTransferReceipt(
            transfer_digest=transfer.digest, destination_residence=residence, under=under, actors=brought,
            scopes=scopes, grants=grants, decisions=decisions,
        )

    def _scopes_here(
        self, connection: sqlite3.Connection, transfer: ScopeTransfer, *, under: str, acting: Actor, reason: str,
        authz: Any,
    ) -> tuple[dict[str, str], int]:
        """Each of the transfer's paths to its scope here, parents first, made where none is (keeping its id)."""
        here = {"": under}
        made = 0
        for scope in sorted(transfer.scopes, key=lambda each: (each.path.count("/"), each.path)):
            if not scope.path:
                continue
            parent_path, _, segment = scope.path.rpartition("/")
            parent = here[parent_path]
            row = connection.execute(
                "SELECT id FROM scopes WHERE parent_id = ? AND segment = ?", (parent, segment)
            ).fetchone()
            if row is not None:
                here[scope.path] = str(row["id"])
                continue
            taken = connection.execute("SELECT 1 FROM scopes WHERE id = ?", (scope.id,)).fetchone() is not None
            if taken:
                raise ValueError(f"scope {scope.id} is already here at another path: it cannot move under {parent}")
            connection.execute(
                "INSERT INTO scopes (id, segment, parent_id, retired_at) VALUES (?, ?, ?, ?)",
                (scope.id, segment, parent, scope.retired_at),
            )
            self._store_manifest(
                connection,
                subject=scope.id,
                role="scope",
                state={
                    "scope": scope.id,
                    "segment": segment,
                    "parent": parent,
                    "display_path": self._display_path(connection, scope.id),
                    "moved_from": transfer.source_residence,
                    "reason": reason,
                },
                materials=[],
                provenance=[],
                principal=acting.id,
                scope_id=scope.id,
                authorization_decision=authz.context.get("authorization_decision_id"),
                policy_version=authz.context.get("policy_version"),
                created_at=utc_now(),
                legacy_id=None,
            )
            here[scope.path] = scope.id
            made += 1
        return here, made

    def _people_here(
        self, connection: sqlite3.Connection, transfer: ScopeTransfer, *, names: dict[str, str], acting: Actor,
        reason: str, authz: Any,
    ) -> dict[str, str]:
        """Each person not yet here, registered with their keys under the operator; refuses every name or key taken."""
        coming = [
            (actor, names.get(actor.id, actor.name))
            for actor in transfer.actors
            if connection.execute("SELECT 1 FROM actors WHERE id = ?", (actor.id,)).fetchone() is None
        ]
        taken = [
            f"{name!r} ({actor.id})"
            for actor, name in coming
            if connection.execute("SELECT 1 FROM actors WHERE name = ?", (name,)).fetchone() is not None
        ]
        if taken:
            raise ValueError(f"names already held here, to rename with names=: {', '.join(taken)}")
        for actor, name in coming:
            _require_safe_actor_name(name)
            connection.execute(
                "INSERT INTO actors (id, name, kind, role, sponsor, expires_at, revoked_at, created_at) "
                "VALUES (?, ?, ?, 'minted', ?, ?, ?, ?)",
                (actor.id, name, actor.kind, acting.id, actor.expires_at, actor.revoked_at, actor.created_at),
            )
            for key in actor.key_hashes:
                try:
                    connection.execute("INSERT INTO actor_keys (token_hash, actor_id) VALUES (?, ?)", (key, actor.id))
                except sqlite3.IntegrityError as error:
                    raise ValueError(f"a key of {name!r} ({actor.id}) already signs another actor in here") from error
            self._record_actor_act(
                connection,
                acting,
                actor_id=actor.id,
                act="actors.move-in",
                reason=reason,
                facts={"id": actor.id, "name": name, "kind": actor.kind, "was": actor.name},
                authz=authz,
                moved_from=transfer.source_residence,
                scope=transfer.scope,
            )
        return {actor.id: name for actor, name in coming}

    @staticmethod
    def _decisions_here(connection: sqlite3.Connection, transfer: ScopeTransfer, *, here: dict[str, str]) -> int:
        """Each decision not yet here, as it was recorded, at its scope here."""
        columns = [row["name"] for row in connection.execute("PRAGMA table_info(decisions)")]
        written = 0
        for recorded in transfer.decisions:
            decision = dict(recorded)
            decision["scope_id"] = here[str(decision.pop("path"))]
            if set(decision) != set(columns):
                raise ValueError(f"decision {decision.get('id')} was recorded in another shape: {sorted(decision)}")
            written += connection.execute(
                f"INSERT OR IGNORE INTO decisions ({', '.join(columns)}) VALUES ({_marks(columns)})",
                [decision[column] for column in columns],
            ).rowcount
        return written
