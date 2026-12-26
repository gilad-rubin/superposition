"""Beneath the seams: DDL, versions, exceptions, cross-seam helpers."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sp.records import (
    DecisionOptionSchema,
    DecisionSchema,
    Json,
    KindColumn,
    KindManifest,
)


SCHEMA_VERSION = "19"


POLICY_VERSION = "1"


ROOT_SCOPE = "sp://scope/root"


class AlreadyInitializedError(RuntimeError):
    """The data directory already contains an initialized gate."""


class GateRefusal(RuntimeError):
    """The authenticated actor cannot perform an act under Gate policy."""

    def __init__(self, reason: str, *, context: Json | None = None) -> None:
        self.context: Json = {"reason": reason} if context is None else context
        super().__init__(reason)


MIGRATION_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    from_version TEXT,
    to_version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
"""


SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""
    + MIGRATION_TABLE_SCHEMA
    + """
CREATE TABLE IF NOT EXISTS scopes (
    id TEXT PRIMARY KEY,
    segment TEXT NOT NULL,
    parent_id TEXT REFERENCES scopes(id),
    retired_at TEXT,
    UNIQUE (parent_id, segment)
);
CREATE TABLE IF NOT EXISTS act_policies (
    act TEXT NOT NULL,
    scope_id TEXT NOT NULL REFERENCES scopes(id),
    human_hand INTEGER NOT NULL DEFAULT 0,
    four_eyes INTEGER NOT NULL DEFAULT 0,
    version TEXT NOT NULL,
    PRIMARY KEY (act, scope_id)
);
CREATE TABLE IF NOT EXISTS actors (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('human', 'agent')),
    role TEXT NOT NULL,
    sponsor TEXT REFERENCES actors(id),
    expires_at TEXT,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actor_aliases (
    actor_id TEXT NOT NULL REFERENCES actors(id),
    system TEXT NOT NULL,
    alias TEXT NOT NULL,
    PRIMARY KEY (actor_id, system),
    UNIQUE (system, alias)
);
CREATE TABLE IF NOT EXISTS actor_keys (
    token_hash TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL REFERENCES actors(id)
);
CREATE TABLE IF NOT EXISTS grants (
    actor_id TEXT NOT NULL REFERENCES actors(id),
    act TEXT NOT NULL,
    scope_id TEXT NOT NULL REFERENCES scopes(id),
    effect TEXT NOT NULL CHECK (effect IN ('perform', 'propose')),
    expires_at TEXT,
    attributes TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (actor_id, act, scope_id, effect)
);
CREATE TABLE IF NOT EXISTS runnables (
    name TEXT PRIMARY KEY,
    space_ref TEXT NOT NULL,
    input_signature TEXT NOT NULL,
    registered_by TEXT NOT NULL REFERENCES actors(id),
    registered_by_kind TEXT NOT NULL,
    scope_id TEXT NOT NULL DEFAULT 'sp://scope/root' REFERENCES scopes(id),
    under TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manifests (
    id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    role TEXT NOT NULL,
    body TEXT NOT NULL,
    body_digest TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    legacy_id TEXT UNIQUE,
    predecessor_digest TEXT
);
CREATE TABLE IF NOT EXISTS instances (
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    birth_manifest TEXT NOT NULL REFERENCES manifests(id),
    current_manifest TEXT NOT NULL REFERENCES manifests(id),
    scope_id TEXT NOT NULL DEFAULT 'sp://scope/root' REFERENCES scopes(id),
    created_at TEXT NOT NULL,
    retired_at TEXT,
    PRIMARY KEY (kind, name)
);
CREATE TABLE IF NOT EXISTS instance_aliases (
    kind TEXT NOT NULL,
    alias TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, alias),
    FOREIGN KEY (kind, name) REFERENCES instances(kind, name)
);
CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    act TEXT NOT NULL,
    subject TEXT NOT NULL,
    proposal TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'resolved')),
    binding_status TEXT NOT NULL CHECK (binding_status IN ('exact', 'unbound', 'observation')),
    from_manifest TEXT REFERENCES manifests(id),
    to_manifest TEXT REFERENCES manifests(id),
    option_targets TEXT NOT NULL DEFAULT '{}',
    scope_id TEXT NOT NULL DEFAULT 'sp://scope/root' REFERENCES scopes(id),
    proposed_by TEXT NOT NULL REFERENCES actors(id),
    proposed_by_kind TEXT NOT NULL,
    proposed_under TEXT NOT NULL DEFAULT '[]',
    proposal_authorization_decision TEXT,
    proposal_policy_version TEXT,
    reason TEXT NOT NULL,
    resolution TEXT,
    resolved_by TEXT,
    resolved_by_kind TEXT,
    resolved_under TEXT NOT NULL DEFAULT '[]',
    resolution_authorization_decision TEXT,
    resolution_policy_version TEXT,
    resolved_reason TEXT,
    application TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS edges (
    id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL REFERENCES scopes(id),
    target_kind TEXT NOT NULL,
    target_name TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('track', 'pin')),
    selector TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES actors(id),
    created_at TEXT NOT NULL,
    UNIQUE (scope_id, target_kind, target_name)
);
CREATE TABLE IF NOT EXISTS recalls (
    manifest_id TEXT PRIMARY KEY REFERENCES manifests(id),
    decision_id TEXT NOT NULL UNIQUE REFERENCES decisions(id),
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency_replays (
    actor_id TEXT NOT NULL REFERENCES actors(id),
    key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER,
    media_type TEXT,
    body BLOB,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY (actor_id, key)
);
"""
)


SCHEMA_MIGRATIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "9": ("10", (MIGRATION_TABLE_SCHEMA,)),
    "10": (
        "11",
        (
            "INSERT OR IGNORE INTO act_policies "
            "(act, scope_id, human_hand, version) VALUES "
            "('instances.publish', 'sp://scope/root', 0, '1')",
            "INSERT OR IGNORE INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "SELECT id, 'instances.publish', 'sp://scope/root', 'perform', NULL "
            "FROM actors WHERE role IN ('operator', 'expert')",
            "INSERT OR IGNORE INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "SELECT id, 'instances.publish', 'sp://scope/root', 'propose', NULL "
            "FROM actors WHERE role = 'agent'",
        ),
    ),
    "11": (
        "12",
        (
            "INSERT OR IGNORE INTO meta (key, value) VALUES "
            "('residence_id', 'sp://residence/' || lower(hex(randomblob(16))))",
        ),
    ),
    "12": (
        "13",
        (
            "UPDATE act_policies SET human_hand=1 "
            "WHERE act='releases.seal' AND scope_id='sp://scope/root'",
        ),
    ),
    # Persisted grant evolution is deliberately written here, never inferred
    # from actors.role at runtime. Existing operators gain the two operator
    # administration reads; expert and agent Actors do not widen.
    "13": (
        "14",
        (
            "INSERT OR IGNORE INTO act_policies "
            "(act, scope_id, human_hand, version) VALUES "
            "('actors.list', 'sp://scope/root', 0, '1')",
            "INSERT OR IGNORE INTO act_policies "
            "(act, scope_id, human_hand, version) VALUES "
            "('actors.permissions', 'sp://scope/root', 0, '1')",
            "INSERT OR IGNORE INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "SELECT id, 'actors.list', 'sp://scope/root', 'perform', NULL "
            "FROM actors WHERE role = 'operator'",
            "INSERT OR IGNORE INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "SELECT id, 'actors.permissions', 'sp://scope/root', 'perform', NULL "
            "FROM actors WHERE role = 'operator'",
        ),
    ),
    # Retiring a scope is soft and recorded: the row stays (so the segment is
    # never reborn under a fresh id), only the column and the manifest change.
    # Existing operators gain the verb; expert and agent Actors do not widen.
    "14": (
        "15",
        (
            "ALTER TABLE scopes ADD COLUMN retired_at TEXT",
            "INSERT OR IGNORE INTO act_policies "
            "(act, scope_id, human_hand, version) VALUES "
            "('scopes.retire', 'sp://scope/root', 0, '1')",
            "INSERT OR IGNORE INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "SELECT id, 'scopes.retire', 'sp://scope/root', 'perform', NULL "
            "FROM actors WHERE role = 'operator'",
        ),
    ),
    # A grant may carry opaque host attributes (a quota, a limit, a ticket
    # id). Existing grants carry none, so they widen to the empty object —
    # the column default — and no authority changes hands.
    "15": (
        "16",
        (
            "ALTER TABLE grants ADD COLUMN attributes TEXT NOT NULL DEFAULT '{}'",
        ),
    ),
    # Retiring an instance is the same soft, recorded end: the (kind, name)
    # row stays (so the name is never reborn), the terminal Instance Version
    # carries status='retired', and only the column moves. The verb belongs to
    # the hands that publish content — operator AND expert; an agent does not
    # widen (an agent may propose a publication, never end a life).
    "16": (
        "17",
        (
            "ALTER TABLE instances ADD COLUMN retired_at TEXT",
            "INSERT OR IGNORE INTO act_policies "
            "(act, scope_id, human_hand, version) VALUES "
            "('instances.retire', 'sp://scope/root', 0, '1')",
            "INSERT OR IGNORE INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "SELECT id, 'instances.retire', 'sp://scope/root', 'perform', NULL "
            "FROM actors WHERE role IN ('operator', 'expert')",
        ),
    ),
    # An act at a scope may demand that whoever resolves a Decision is not
    # the actor who proposed it. Off everywhere on arrival — the column
    # default — so no standing decision changes hands. The door that turns
    # it on (`policies.set`) is itself a human-hand act, seeded to existing
    # operators; expert and agent Actors do not widen.
    "17": (
        "18",
        (
            "ALTER TABLE act_policies ADD COLUMN four_eyes INTEGER NOT NULL DEFAULT 0",
            "INSERT OR IGNORE INTO act_policies "
            "(act, scope_id, human_hand, four_eyes, version) VALUES "
            "('policies.set', 'sp://scope/root', 1, 0, '1')",
            "INSERT OR IGNORE INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "SELECT id, 'policies.set', 'sp://scope/root', 'perform', NULL "
            "FROM actors WHERE role = 'operator'",
        ),
    ),
    # A second name for one instance. The alias lives in its own table, so a
    # real name can never be shadowed (the instances row always wins the
    # lookup) and the (kind, name) identity every record already stores is
    # untouched. Naming a thing is the hands that publish it — operator AND
    # expert; an agent does not widen.
    "18": (
        "19",
        (
            "CREATE TABLE IF NOT EXISTS instance_aliases ("
            "kind TEXT NOT NULL, "
            "alias TEXT NOT NULL, "
            "name TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "PRIMARY KEY (kind, alias), "
            "FOREIGN KEY (kind, name) REFERENCES instances(kind, name))",
            "INSERT OR IGNORE INTO act_policies "
            "(act, scope_id, human_hand, version) VALUES "
            "('instances.alias', 'sp://scope/root', 0, '1')",
            "INSERT OR IGNORE INTO grants "
            "(actor_id, act, scope_id, effect, expires_at) "
            "SELECT id, 'instances.alias', 'sp://scope/root', 'perform', NULL "
            "FROM actors WHERE role IN ('operator', 'expert')",
        ),
    ),
}


SEEDED_KIND_MANIFESTS: tuple[KindManifest, ...] = (
    KindManifest(
        kind="layer",
        family="document-payload",
        nav="parked",
        columns=[
            KindColumn(name="space", label="Target space", type="text"),
            KindColumn(name="overrides", label="Overrides", type="text"),
        ],
        lifecycle=["attached"],
        lifecycle_meanings={
            "attached": "Bound to its target space — its overrides apply there.",
        },
        icon="layers",
        actions=["layers.create", "layers.set", "layers.seed", "layers.promote"],
        decision_schemas=[
            DecisionSchema(
                act="layers.promote",
                options=[
                    DecisionOptionSchema(
                        name="promote",
                        label="Promote",
                        effect="move the override one layer up",
                    ),
                    DecisionOptionSchema(
                        name="reject",
                        label="Reject",
                        effect="leave both layers untouched",
                    ),
                ],
                source="authored",
            ),
            DecisionSchema(
                act="edges.upgrade",
                options=[
                    DecisionOptionSchema(
                        name="upgrade",
                        label="Upgrade",
                        effect="repoint the pin at the new version",
                    ),
                    DecisionOptionSchema(
                        name="keep",
                        label="Keep",
                        effect="stay on the pinned version",
                    ),
                ],
                source="authored",
            ),
        ],
        outcome_vocabulary=[],
        creation_operation=None,
    ),
    KindManifest(
        kind="knowledge-base",
        family="state-backed",
        columns=[
            KindColumn(name="documents", label="Docs", type="number"),
            KindColumn(name="version", label="Rev", type="number"),
            KindColumn(name="status", label="Status", type="text"),
        ],
        lifecycle=["empty", "prepared"],
        lifecycle_meanings={
            "empty": "Born — no documents ingested yet.",
            "prepared": "Documents ingested and indexed — ready to answer.",
        },
        icon="book",
        actions=["instances.create", "instances.upload", "instances.add-index"],
        decision_schemas=[
            DecisionSchema(
                act="instances.upload",
                options=[
                    DecisionOptionSchema(
                        name="replace",
                        label="Replace",
                        effect="supersede the colliding document",
                    ),
                    DecisionOptionSchema(
                        name="keep-both",
                        label="Keep both",
                        effect="retain both documents",
                    ),
                    DecisionOptionSchema(
                        name="archive-old",
                        label="Archive old",
                        effect="archive the prior document",
                    ),
                ],
                source="authored",
            ),
        ],
        outcome_vocabulary=[],
        meta={"station": "str"},
        # Born-first (ADR 0013): birth is the first step of the creation
        # operation; the Host registers this runnable at boot.
        creation_operation="create-knowledge-base",
    ),
    KindManifest(
        kind="product-variant",
        family="config-backed",
        nav="parked",
        columns=[
            KindColumn(name="model", label="Model", type="text"),
            KindColumn(name="version", label="Rev", type="number"),
            KindColumn(name="status", label="Status", type="text"),
        ],
        lifecycle=["draft", "released", "live"],
        lifecycle_meanings={
            "draft": "Being shaped — not yet released.",
            "released": "A version is cut — not serving anyone yet.",
            "live": "Serving a deployment right now.",
        },
        icon="box",
        actions=[
            "instances.create",
            "deployments.propose-live",
            "deployments.set-live",
        ],
        decision_schemas=[
            DecisionSchema(
                act="deployments.set-live",
                options=[
                    DecisionOptionSchema(
                        name="set-live",
                        label="Set live",
                        effect="fold this release into the deployment",
                    ),
                ],
                source="authored",
            ),
        ],
        outcome_vocabulary=["Cited", "Uncited", "No source", "Error"],
        creation_operation=None,
    ),
    KindManifest(
        kind="test-set",
        family="config-backed",
        # The record noun stays test-set; the product word is Datasets
        # (PRD 0014's vocabulary — gated, versioned, agents propose-only).
        label="Datasets",
        label_singular="Dataset",
        columns=[
            KindColumn(name="cases", label="Cases", type="number"),
            KindColumn(name="version", label="Rev", type="number"),
            KindColumn(name="status", label="Status", type="text"),
        ],
        lifecycle=["curating", "ready"],
        lifecycle_meanings={
            "curating": "Cases are still being gathered and admitted.",
            "ready": "Curated — stable enough to score against.",
        },
        icon="beaker",
        actions=["instances.create", "test-sets.admit-golden"],
        decision_schemas=[
            DecisionSchema(
                act="test-sets.admit-golden",
                options=[
                    DecisionOptionSchema(
                        name="admit",
                        label="Admit",
                        effect="add the curated case to the next version",
                    ),
                ],
                source="authored",
            ),
        ],
        outcome_vocabulary=[],
        creation_operation=None,
    ),
)


@contextmanager
def temporary_folder(prefix: str) -> Iterator[Path]:
    """A new temporary folder, kept when the block succeeds and removed when it raises."""
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield folder
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _scope_chain(connection: sqlite3.Connection, scope_id: str) -> list[str]:
    """The scope and its ancestors, leaf-first up to the root."""
    chain: list[str] = []
    current: str | None = scope_id
    while current is not None and current not in chain:
        chain.append(current)
        row = connection.execute(
            "SELECT parent_id FROM scopes WHERE id=?", (current,)
        ).fetchone()
        if row is None:
            break
        current = str(row["parent_id"]) if row["parent_id"] is not None else None
    return chain


def _scope_subtree(connection: sqlite3.Connection, scope_id: str) -> set[str]:
    """The scope and every scope beneath it, in one recursive read."""
    rows = connection.execute(
        "WITH RECURSIVE beneath(id) AS (SELECT ? UNION "
        "SELECT scopes.id FROM scopes JOIN beneath ON scopes.parent_id = beneath.id) "
        "SELECT id FROM beneath",
        (scope_id,),
    ).fetchall()
    return {str(row["id"]) for row in rows}
