"""What an older gate left in its store, for acts that have no door any more."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

from sp.address import format_address, parse_address
from sp.records import utc_now
from sp.store import GateStore

ROOT = "sp://scope/root"


def insert_decision(
    data_dir: Path,
    *,
    act: str,
    subject: str,
    proposal: dict[str, Any],
    from_manifest: str | None = None,
    to_manifest: str | None = None,
    scope: str = ROOT,
    option_targets: dict[str, str] | None = None,
    resolution: str | None = None,
) -> str:
    """Write one decision row as raw SQL: resolved with ``resolution``, else pending."""
    decision_id = format_address("decision", uuid4().hex)
    now = utc_now()
    with closing(sqlite3.connect(data_dir / "gate.db")) as connection:
        actor, kind = connection.execute(
            "SELECT id, kind FROM actors WHERE role='operator' ORDER BY seq LIMIT 1"
        ).fetchone()
        row = {
            "id": decision_id,
            "act": act,
            "subject": subject,
            "proposal": json.dumps(proposal),
            "status": "pending",
            "binding_status": "exact",
            "from_manifest": from_manifest,
            "to_manifest": to_manifest,
            "option_targets": json.dumps(option_targets or {}),
            "scope_id": scope,
            "proposed_by": actor,
            "proposed_by_kind": kind,
            "reason": f"an older gate recorded {act}",
            "created_at": now,
        }
        if resolution is not None:
            row |= {
                "status": "resolved",
                "resolution": json.dumps({"option": resolution}),
                "resolved_by": actor,
                "resolved_by_kind": kind,
                "resolved_reason": f"an older gate resolved {act}",
                "resolved_at": now,
                "application": json.dumps(
                    {
                        "from_manifest": from_manifest,
                        "to_manifest": to_manifest,
                        "applied_by": actor,
                    }
                ),
            }
        connection.execute(
            f"INSERT INTO decisions ({', '.join(row)}) "
            f"VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
        connection.commit()
    return decision_id


def record_tag_move(data_dir: Path, address: str, tag: str) -> str:
    """Put ``tag`` on the version ``address`` selects, as a recorded ``tags.move``."""
    with GateStore(data_dir) as store:
        selection = store.select_instance(address)
        kind, name = selection.instance.kind, selection.instance.name
        previous = store.tag_position(kind=kind, name=name, tag=tag)
    return insert_decision(
        data_dir,
        act="tags.move",
        subject=f"{kind}/{name}",
        proposal={
            "kind": kind,
            "instance": name,
            "tag": tag,
            "from_version": previous,
            "to_version": selection.version.id,
        },
        from_manifest=previous,
        to_manifest=selection.version.id,
        scope=selection.instance.scope_id,
        resolution="move",
    )


def record_track_edge(data_dir: Path, *, scope: str, address: str) -> str:
    """Write one track edge as raw SQL: ``scope`` follows the tag ``address`` names."""
    with GateStore(data_dir) as store:
        instance = store.select_instance(address).instance
    edge_id = format_address("edge", uuid4().hex)
    with closing(sqlite3.connect(data_dir / "gate.db")) as connection:
        (actor,) = connection.execute(
            "SELECT id FROM actors WHERE role='operator' ORDER BY seq LIMIT 1"
        ).fetchone()
        connection.execute(
            "INSERT INTO edges (id, scope_id, target_kind, target_name, mode, "
            "selector, created_by, created_at) VALUES (?, ?, ?, ?, 'track', ?, ?, ?)",
            (
                edge_id,
                scope,
                instance.kind,
                instance.name,
                parse_address(address).selector,
                actor,
                utc_now(),
            ),
        )
        connection.commit()
    return edge_id
