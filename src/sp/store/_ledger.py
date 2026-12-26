"""The decisions/ledger seam, read half: query, pending work, live."""

from __future__ import annotations

import base64
import json
import sqlite3

from sp.records import (
    SetLiveProposal,
    Actor,
    Decision,
    DecisionSchema,
    InstanceCreationProposal,
    InstancePublicationProposal,
    InterruptProposal,
    LiveDeployment,
    PendingOption,
    PendingWorkItem,
    QueryResult,
    RecordFilter,
    RecordRow,
    PromotionProposal,
)

from sp.store._decisions import SINGLE_OPTION_BY_ACT
from sp.store._base import (
    GateRefusal,
)


def encode_cursor(created_at: str, row_id: str) -> str:
    """One opaque keyset token over (created_at, id) — never an offset."""
    payload = json.dumps([created_at, row_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        created_at, row_id = decoded
        if not isinstance(created_at, str) or not isinstance(row_id, str):
            raise TypeError
    except Exception as error:
        raise ValueError(f"invalid query cursor: {cursor!r}") from error
    return created_at, row_id


# The decisions plane's kind, derived exactly as records are read: the
# proposal's declared kind, else the from/to manifest's state kind, else the
# unique instance sharing the subject name.
_DECISION_KIND_SQL = """coalesce(
    json_extract(decisions.proposal, '$.kind'),
    (SELECT json_extract(m.body, '$.state.kind') FROM manifests m
      WHERE m.id = decisions.from_manifest),
    (SELECT json_extract(m.body, '$.state.kind') FROM manifests m
      WHERE m.id = decisions.to_manifest),
    (SELECT i.kind FROM instances i WHERE i.name = decisions.subject
      AND (SELECT count(*) FROM instances i2
            WHERE i2.name = decisions.subject) = 1)
)"""

_MANIFEST_KIND_SQL = "json_extract(manifests.body, '$.state.kind')"
_MANIFEST_SCOPE_SQL = (
    "coalesce(json_extract(manifests.body, '$.scope_id'), 'sp://scope/root')"
)


class _Ledger:
    """ledger seam methods of GateStore (composed in sp.store._core)."""

    def _deployment_manifest_id(
        self, connection: sqlite3.Connection, name: str
    ) -> str | None:
        rows = connection.execute(
            "SELECT * FROM decisions WHERE act='deployments.set-live' AND subject=? "
            "AND status='resolved' ORDER BY resolved_at, id",
            (name,),
        ).fetchall()
        current, _decision = self._fold_deployment(rows)
        return current

    @staticmethod
    def _fold_deployment(
        rows: list[sqlite3.Row],
    ) -> tuple[str | None, sqlite3.Row | None]:
        """Fold one name's applied set-live decisions to (release, decision).

        `(None, None)` = never live. `(None, row)` = taken off by `row`.
        """
        current: str | None = None
        applied: sqlite3.Row | None = None
        for row in rows:
            if row["binding_status"] != "exact" or row["status"] != "resolved":
                raise GateRefusal(
                    f"deployment fold requires exact applied transitions: {row['id']}"
                )
            resolved_by = row["resolved_by"]
            if (
                not isinstance(resolved_by, str)
                or not resolved_by
                or row["resolved_by_kind"] != "human"
            ):
                raise GateRefusal(
                    f"deployment transition requires a human resolver: {row['id']}"
                )
            if not all(
                isinstance(row[column], str) and row[column]
                for column in (
                    "resolution_authorization_decision",
                    "resolution_policy_version",
                )
            ):
                raise GateRefusal(
                    "deployment transition has no resolution authorization receipt: "
                    f"{row['id']}"
                )
            # A NULL target IS the transition to absence — the decision that
            # takes the name off (ADR 0002, ADR 0014). Nothing is loosened for
            # a real release: the application receipt below must carry exactly
            # the same target, so a row and its receipt can never disagree
            # about whether this move went to a release or to nothing.
            target = row["to_manifest"]
            if target is not None and (not isinstance(target, str) or not target):
                raise GateRefusal(
                    f"deployment transition has no bound target: {row['id']}"
                )
            if row["from_manifest"] != current:
                raise GateRefusal(
                    f"deployment decision fold is inconsistent at {row['id']}"
                )
            try:
                application = json.loads(row["application"])
            except (TypeError, json.JSONDecodeError) as error:
                raise GateRefusal(
                    f"deployment transition has no valid application receipt: {row['id']}"
                ) from error
            expected_application = {
                "from_manifest": row["from_manifest"],
                "to_manifest": target,
                "applied_by": resolved_by,
            }
            if application != expected_application:
                raise GateRefusal(
                    f"deployment transition application receipt is inconsistent: "
                    f"{row['id']}"
                )
            current = target
            applied = row
        return current, applied

    def live(self, name: str) -> LiveDeployment:
        """Fold one deployment and read its applied decision in one snapshot."""
        with self.borrow() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                "SELECT * FROM decisions WHERE act='deployments.set-live' AND subject=? "
                "AND status='resolved' ORDER BY resolved_at, id",
                (name,),
            ).fetchall()
            manifest_id, applied = self._fold_deployment(rows)
            if applied is None:
                # No applied move at all: the name never went live.
                raise ValueError(f"deployment is not live or not found: {name!r}")
            decision_row = connection.execute(
                "SELECT * FROM decisions WHERE id = ?", (applied["id"],)
            ).fetchone()
            release_row = (
                connection.execute(
                    "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
                ).fetchone()
                if manifest_id is not None
                else None
            )
            connection.commit()
        if decision_row is None:
            raise GateRefusal(f"deployment fold is incomplete: {name!r}")
        decision = self._decision(decision_row)
        if manifest_id is None:
            # Off by decision: the fold still names WHO took it off and why.
            return LiveDeployment(
                name=name, release=None, decision=decision.id, scope_id=decision.scope_id
            )
        if release_row is None:
            raise GateRefusal(f"deployment fold is incomplete: {name!r}")
        release = self._manifest(release_row)
        if release.role not in {"release", "resolution"}:
            raise GateRefusal(
                f"deployment {name!r} targets a manifest that cannot be live: "
                f"{release.id} ({release.role})"
            )
        return LiveDeployment(
            name=name, release=release, decision=decision.id, scope_id=decision.scope_id
        )

    def get_decision(self, decision_id: str) -> Decision:
        with self.borrow() as connection:
            row = connection.execute(
                "SELECT * FROM decisions WHERE id = ?", (decision_id,)
            ).fetchone()
        if row is None:
            raise ValueError(f"decision not found: {decision_id}")
        return self._decision(row)

    def list_decisions(self) -> list[Decision]:
        with self.borrow() as connection:
            rows = connection.execute(
                "SELECT * FROM decisions ORDER BY created_at, id"
            ).fetchall()
        return [self._decision(row) for row in rows]

    def query(
        self,
        record_filter: RecordFilter,
        *,
        acting: Actor | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        include_records: bool = False,
    ) -> QueryResult:
        """One generic read seam over records: manifests, decisions, instances.

        Every list surface and sidebar count rides this grammar; there is no
        per-screen endpoint. Fields narrow with AND semantics in SQL — the
        response is pre-filtered, never client-trimmed. `count` is the full
        matched-set size regardless of the page. Pagination is a stable
        keyset cursor over (created_at, id), never an offset: a concurrent
        append can never duplicate or skip rows already walked past.
        `include_records` hydrates each row with its full record — the seam
        every filtered list verb rides.
        """
        if limit is not None and limit < 1:
            raise ValueError("query limit must be a positive integer")
        if record_filter.actionable_by_viewer and acting is None:
            raise ValueError("actionable_by_viewer requires an acting actor")
        cursor_key = decode_cursor(cursor) if cursor is not None else None
        planes = (
            (record_filter.record,)
            if record_filter.record is not None
            else ("manifest", "decision", "instance")
        )
        matched: list[RecordRow] = []
        count = 0
        # One borrow for the whole answer: the scope subtree, every plane's
        # count and its rows are read at one log position.
        with self.borrow() as connection:
            # A scope filter means the SUBTREE: a record at a node matches
            # queries anchored at that node and at every ancestor above it.
            scope_subtree = (
                sorted(self.scope_descendants(record_filter.scope))
                if record_filter.scope is not None
                else None
            )
            for plane in planes:
                clauses = self._plane_clauses(
                    plane, record_filter, scope_subtree=scope_subtree
                )
                if clauses is None:
                    continue
                where, parameters = clauses
                count += self._plane_count(
                    connection, plane, where, parameters, acting=acting,
                    actionable=record_filter.actionable_by_viewer,
                )
                matched.extend(
                    self._plane_rows(
                        connection,
                        plane,
                        where,
                        parameters,
                        cursor_key=cursor_key,
                        limit=limit,
                        acting=acting,
                        actionable=record_filter.actionable_by_viewer,
                        include_records=include_records,
                    )
                )
        matched.sort(key=lambda item: (item.created_at, item.id))
        if limit is not None and len(matched) > limit:
            matched = matched[:limit]
        next_cursor = None
        if limit is not None and len(matched) == limit and count > 0:
            last = matched[-1]
            # The walk ends exactly when a page comes back short.
            next_cursor = encode_cursor(last.created_at, last.id)
        return QueryResult(count=count, records=matched, next_cursor=next_cursor)

    # -- the ONE filter mapping ------------------------------------------
    # RecordFilter → SQL, per plane. Every read verb (query, the filtered
    # list sugars) composes on these; nothing grows bespoke SQL branches.

    def _plane_clauses(
        self,
        plane: str,
        record_filter: RecordFilter,
        *,
        scope_subtree: list[str] | None,
    ) -> tuple[list[str], list[object]] | None:
        """WHERE fragments + parameters, or None when the plane can't match."""
        where: list[str] = []
        parameters: list[object] = []

        def bind(fragment: str, value: object) -> None:
            where.append(fragment)
            parameters.append(value)

        if record_filter.actionable_by_viewer and plane != "decision":
            return None
        if plane == "manifest":
            if record_filter.act is not None or record_filter.status is not None:
                return None
            if record_filter.role is not None:
                bind("manifests.role = ?", record_filter.role)
            if record_filter.kind is not None:
                bind(f"{_MANIFEST_KIND_SQL} = ?", record_filter.kind)
            if record_filter.subject is not None:
                bind("manifests.subject = ?", record_filter.subject)
            if scope_subtree is not None:
                where.append(
                    f"{_MANIFEST_SCOPE_SQL} IN "
                    f"({', '.join('?' for _ in scope_subtree)})"
                )
                parameters.extend(scope_subtree)
            table = "manifests"
        elif plane == "decision":
            if record_filter.role is not None:
                return None
            if record_filter.act is not None:
                bind("decisions.act = ?", record_filter.act)
            if record_filter.status is not None:
                bind("decisions.status = ?", record_filter.status)
            if record_filter.kind is not None:
                bind(f"{_DECISION_KIND_SQL} = ?", record_filter.kind)
            if record_filter.subject is not None:
                bind("decisions.subject = ?", record_filter.subject)
            if scope_subtree is not None:
                where.append(
                    "decisions.scope_id IN "
                    f"({', '.join('?' for _ in scope_subtree)})"
                )
                parameters.extend(scope_subtree)
            table = "decisions"
        elif plane == "instance":
            if (
                record_filter.role is not None
                or record_filter.act is not None
                or record_filter.status is not None
            ):
                return None
            if record_filter.kind is not None:
                bind("instances.kind = ?", record_filter.kind)
            if record_filter.subject is not None:
                bind("instances.name = ?", record_filter.subject)
            if not record_filter.include_retired:
                where.append("instances.retired_at IS NULL")
            if scope_subtree is not None:
                where.append(
                    "instances.scope_id IN "
                    f"({', '.join('?' for _ in scope_subtree)})"
                )
                parameters.extend(scope_subtree)
            table = "instances"
        else:
            raise ValueError(f"unknown record plane: {plane!r}")
        if record_filter.created_after is not None:
            bind(f"{table}.created_at >= ?", record_filter.created_after)
        if record_filter.created_before is not None:
            bind(f"{table}.created_at <= ?", record_filter.created_before)
        return where, parameters

    _PLANE_ID_SQL = {
        "manifest": "manifests.id",
        "decision": "decisions.id",
        "instance": "(instances.kind || '/' || instances.name)",
    }

    def _plane_count(
        self,
        connection: sqlite3.Connection,
        plane: str,
        where: list[str],
        parameters: list[object],
        *,
        acting: Actor | None,
        actionable: bool,
    ) -> int:
        table = {"manifest": "manifests", "decision": "decisions", "instance": "instances"}[plane]
        condition = f" WHERE {' AND '.join(where)}" if where else ""
        if actionable and plane == "decision":
            # PDP verdicts are not SQL: the actionable count is the full
            # authorized sweep — exactly what the unpaginated read returns.
            rows = connection.execute(
                "SELECT decisions.act, decisions.subject, decisions.scope_id "
                f"FROM decisions{condition}",
                parameters,
            ).fetchall()
            assert acting is not None  # guarded by query()
            return sum(
                1
                for row in rows
                if self._viewer_may_act(
                    acting,
                    act=str(row["act"]),
                    subject=str(row["subject"]),
                    scope=str(row["scope_id"]),
                )
            )
        return int(
            connection.execute(
                f"SELECT count(*) FROM {table}{condition}", parameters
            ).fetchone()[0]
        )

    def _plane_rows(
        self,
        connection: sqlite3.Connection,
        plane: str,
        where: list[str],
        parameters: list[object],
        *,
        cursor_key: tuple[str, str] | None,
        limit: int | None,
        acting: Actor | None,
        actionable: bool,
        include_records: bool,
    ) -> list[RecordRow]:
        table = {"manifest": "manifests", "decision": "decisions", "instance": "instances"}[plane]
        id_sql = self._PLANE_ID_SQL[plane]
        conditions = list(where)
        bound = list(parameters)
        if cursor_key is not None:
            created_at, row_id = cursor_key
            conditions.append(
                f"({table}.created_at > ? OR "
                f"({table}.created_at = ? AND {id_sql} > ?))"
            )
            bound.extend([created_at, created_at, row_id])
        condition = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        order = f" ORDER BY {table}.created_at, {id_sql}"
        page = f" LIMIT {int(limit)}" if limit is not None and not actionable else ""
        statement = f"SELECT * FROM {table}{condition}{order}{page}"
        rows: list[RecordRow] = []
        for row in connection.execute(statement, bound).fetchall():
            if plane == "manifest":
                manifest = self._manifest(row)
                state = manifest.state if isinstance(manifest.state, dict) else {}
                kind = state.get("kind")
                rows.append(
                    RecordRow(
                        record="manifest",
                        id=manifest.id,
                        subject=manifest.subject,
                        scope_id=manifest.scope_id,
                        created_at=manifest.created_at,
                        kind=str(kind) if kind is not None else None,
                        role=manifest.role,
                        payload=(
                            manifest.model_dump(mode="json")
                            if include_records
                            else None
                        ),
                    )
                )
            elif plane == "decision":
                decision = self._decision(row)
                if actionable:
                    assert acting is not None  # guarded by query()
                    if not self._viewer_may_act(
                        acting,
                        act=decision.act,
                        subject=decision.subject,
                        scope=decision.scope_id,
                    ):
                        continue
                rows.append(
                    RecordRow(
                        record="decision",
                        id=decision.id,
                        subject=decision.subject,
                        scope_id=decision.scope_id,
                        created_at=decision.created_at,
                        kind=self._decision_kind_sql(connection, decision.id),
                        act=decision.act,
                        status=decision.status,
                        payload=(
                            decision.model_dump(mode="json")
                            if include_records
                            else None
                        ),
                    )
                )
                if actionable and limit is not None and len(rows) == limit:
                    break
            else:
                instance = self._instance(row)
                rows.append(
                    RecordRow(
                        record="instance",
                        id=f"{instance.kind}/{instance.name}",
                        subject=instance.name,
                        scope_id=instance.scope_id,
                        created_at=instance.created_at,
                        kind=instance.kind,
                        payload=(
                            instance.model_dump(mode="json")
                            if include_records
                            else None
                        ),
                    )
                )
        return rows

    def _viewer_may_act(
        self, acting: Actor, *, act: str, subject: str, scope: str
    ) -> bool:
        """Whether ``acting`` may resolve a decision, asked at the decision's
        own scope: a grant at one child scope covers the decisions there."""
        return bool(
            self.pdp.evaluate(
                self._authorization_request(
                    acting,
                    act=act,
                    subject=subject,
                    resource_type="decision",
                    scope=scope,
                )
            ).decision
        )

    def _decision_kind_sql(
        self, connection: sqlite3.Connection, decision_id: str
    ) -> str | None:
        row = connection.execute(
            f"SELECT {_DECISION_KIND_SQL} AS kind FROM decisions "
            "WHERE decisions.id = ?",
            (decision_id,),
        ).fetchone()
        kind = row["kind"] if row is not None else None
        return str(kind) if kind is not None else None

    def pending(self, acting: Actor) -> list[Decision]:
        pending = [item for item in self.list_decisions() if item.status == "pending"]
        return [
            item
            for item in pending
            if self.pdp.evaluate(
                self._authorization_request(
                    acting,
                    act=item.act,
                    subject=item.subject,
                    resource_type="decision",
                    scope=item.scope_id,
                )
            ).decision
        ]

    def pending_work(self, acting: Actor) -> list[PendingWorkItem]:
        """Project each pending decision this actor may act on for review."""
        schemas_by_kind_act: dict[tuple[str, str], DecisionSchema] = {}
        schemas_by_act: dict[str, list[DecisionSchema]] = {}
        for manifest in self.list_kind_manifests():
            for schema in manifest.decision_schemas:
                schemas_by_kind_act[(manifest.kind, schema.act)] = schema
                schemas_by_act.setdefault(schema.act, []).append(schema)
        with self.borrow() as connection:
            items = []
            for decision in self.pending(acting):
                subject_kind = self._decision_kind_sql(connection, decision.id)
                items.append(
                    self._pending_work_item(
                        decision,
                        subject_kind=subject_kind,
                        schema=(
                            schemas_by_kind_act.get((subject_kind, decision.act))
                            or (
                                schemas_by_act[decision.act][0]
                                if len(schemas_by_act.get(decision.act, [])) == 1
                                else None
                            )
                        ),
                    )
                )
            return items

    @staticmethod
    def _pending_work_item(
        decision: Decision,
        *,
        subject_kind: str | None,
        schema: DecisionSchema | None,
    ) -> PendingWorkItem:
        effects = {option.name: option for option in (schema.options if schema else [])}
        offered = (
            decision.proposal.options
            if isinstance(decision.proposal, InterruptProposal)
            else list(decision.option_targets)
            or (
                [SINGLE_OPTION_BY_ACT[decision.act]]
                if decision.act in SINGLE_OPTION_BY_ACT
                else []
            )
        )
        # The decision offers a set of options; the schema declares their order
        # and effects. Any offered option the schema does not name still shows.
        schema_order = [option.name for option in schema.options] if schema else []
        ordered = [name for name in schema_order if name in offered] + [
            name for name in offered if name not in schema_order
        ]
        options = [
            PendingOption(
                name=name,
                label=effects[name].label if name in effects else name,
                effect=effects[name].effect if name in effects else None,
            )
            for name in ordered
        ]
        proposal = decision.model_dump(mode="json")["proposal"]
        if not isinstance(proposal, dict):
            raise TypeError(f"decision {decision.id} proposal is not an object")
        return PendingWorkItem(
            kind=decision.act,
            ref=decision.id,
            subject=decision.subject,
            subject_kind=subject_kind,
            sentence=_Ledger._pending_sentence(decision),
            options=options,
            record=proposal,
            binding_status=decision.binding_status,
            proposed_by=decision.proposed_by,
            proposed_at=decision.created_at,
        )

    @staticmethod
    def _pending_sentence(decision: Decision) -> str:
        # UI copy per act — keep this vocabulary in sync with the
        # _DECISION_APPLY_HANDLERS registry (every table act renders here;
        # acts on the default path fall through to the generic sentence).
        subject = decision.subject
        if decision.act == "instances.create":
            kind = (
                decision.proposal.kind
                if isinstance(decision.proposal, InstanceCreationProposal)
                else "instance"
            )
            return f"Create {kind}/{subject}."
        if decision.act == "instances.publish":
            kind = (
                decision.proposal.kind
                if isinstance(decision.proposal, InstancePublicationProposal)
                else "instance"
            )
            return f"Publish the next version of {kind}/{subject}."
        if decision.act == "instances.upload":
            return f"Resolve the document collision on {subject}."
        if decision.act == "test-sets.admit-golden":
            return f"Admit the proposed case into {subject}."
        if decision.act == "deployments.set-live":
            proposal = decision.proposal
            target = (
                proposal.proposed_release
                if isinstance(proposal, SetLiveProposal)
                else proposal.get("proposed_release")
            )
            if target is None:
                # Absence as the set-live target: the decision takes the name
                # OFF (ADR 0002, ADR 0014) — say so, never "set live".
                return f"Take {subject} off — nothing live."
            return f"Set {subject} live."
        if decision.act == "edges.upgrade":
            return f"Decide the parked upgrade of the pin on {subject}."
        if decision.act == "layers.promote":
            field = (
                decision.proposal.field
                if isinstance(decision.proposal, PromotionProposal)
                else "an override"
            )
            return f"Promote {field!r} one layer up for {subject}."
        if isinstance(decision.proposal, InterruptProposal):
            return decision.proposal.prompt
        return f"Resolve {decision.act} on {subject}."

    @staticmethod
    def _decision(row: sqlite3.Row) -> Decision:
        return Decision(
            id=row["id"],
            act=row["act"],
            subject=row["subject"],
            proposal=json.loads(row["proposal"]),
            status=row["status"],
            binding_status=row["binding_status"],
            from_manifest=row["from_manifest"],
            to_manifest=row["to_manifest"],
            option_targets=json.loads(row["option_targets"]),
            proposed_by=row["proposed_by"],
            proposed_by_kind=row["proposed_by_kind"],
            scope_id=row["scope_id"],
            proposed_under=json.loads(row["proposed_under"]),
            proposal_authorization_decision=row["proposal_authorization_decision"],
            proposal_policy_version=row["proposal_policy_version"],
            reason=row["reason"],
            resolution=json.loads(row["resolution"]) if row["resolution"] else None,
            resolved_by=row["resolved_by"],
            resolved_by_kind=row["resolved_by_kind"],
            resolved_under=json.loads(row["resolved_under"]),
            resolution_authorization_decision=row["resolution_authorization_decision"],
            resolution_policy_version=row["resolution_policy_version"],
            resolved_reason=row["resolved_reason"],
            application=json.loads(row["application"]) if row["application"] else None,
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
        )
