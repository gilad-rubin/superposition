"""The decisions/ledger seam, write/apply half: propose, park, apply."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from uuid import uuid4

from sp.address import format_address, parse_address
from sp.authz import (
    AuthorizationResponse,
)
from sp.records import (
    Actor,
    Decision,
    InstanceWritePin,
    InterruptProposal,
    InterruptResume,
    Json,
    Manifest,
    QuestionProposal,
    utc_now,
)

from sp.store._base import (
    ROOT_SCOPE,
    GateRefusal,
    _canonical,
)


# The implied option name for single-option transitions (no option_targets map).
SINGLE_OPTION_BY_ACT: dict[str, str] = {
    "instances.create": "create",
    "deployments.set-live": "set-live",
    "test-sets.admit-golden": "approve",
    "test-sets.retire-golden": "retire",
}


class _Decisions:
    """decisions seam methods of GateStore (composed in sp.store._core)."""

    def _apply_promotion(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        acting: Actor,
        *,
        option: str,
        reason: str,
        selection: InstanceWritePin | None = None,
        answer: Json | None = None,
    ) -> Manifest:
        """Apply or reject a promotion — one decision moving two layers.

        Owns its WHOLE lifecycle (option validation, authorize, writes,
        commit); ``selection`` is accepted for the uniform handler signature
        and ignored, exactly as the old early-return dispatch ignored it.
        """
        del selection, answer
        decision_id = str(row["id"])
        option_targets = json.loads(row["option_targets"])
        if option not in option_targets:
            raise ValueError(
                f"decision {decision_id} does not offer option {option!r}"
            )
        proposal = json.loads(row["proposal"])
        sides = {}
        for side in ("lower", "upper"):
            name = str(proposal[side]["instance"])
            instance_row = connection.execute(
                "SELECT * FROM instances WHERE kind='layer' AND name=?", (name,)
            ).fetchone()
            if instance_row is None:
                raise GateRefusal(f"promotion layer no longer exists: {name!r}")
            instance = self._instance(instance_row)
            if instance.current_manifest != proposal[side]["from_version"]:
                reason = (
                    f"stale promotion {decision_id}: layer {name!r} is at "
                    f"{instance.current_manifest!r}, expected "
                    f"{proposal[side]['from_version']!r}"
                )
                raise GateRefusal(
                    reason,
                    context={
                        "reason": reason,
                        "code": "stale_subject",
                        "current": instance.current_manifest,
                        "pinned": proposal[side]["from_version"],
                    },
                )
            sides[side] = instance
        authz = self._authorize_application(
            connection, row, acting, act="layers.promote"
        )
        target_id = str(option_targets[option])
        self._refuse_recalled_target(connection, target_id)
        if option == "promote":
            for side in ("lower", "upper"):
                connection.execute(
                    "UPDATE instances SET current_manifest=? "
                    "WHERE kind='layer' AND name=?",
                    (
                        str(proposal[side]["to_version"]),
                        sides[side].name,
                    ),
                )
        self._record_decision_resolution(
            connection,
            decision_id=decision_id,
            acting=acting,
            authorization=authz,
            option=option,
            reason=reason,
            application={
                "from_manifest": row["from_manifest"],
                "to_manifest": target_id,
                "applied_by": acting.id,
            },
        )
        connection.commit()
        if option == "promote":
            for side in ("lower", "upper"):
                self._park_pin_upgrades(
                    acting,
                    instance=sides[side],
                    new_version=self.resolve(str(proposal[side]["to_version"])),
                )
        return self.resolve(target_id)

    def park_transition(
        self,
        acting: Actor,
        *,
        act: str,
        subject: str,
        proposal: Json,
        from_manifest: str | None,
        to_manifest: str,
        reason: str,
        decision_id: str | None = None,
        scope: str = ROOT_SCOPE,
        authorization: AuthorizationResponse | None = None,
    ) -> Decision:
        """Park one pending Decision and RETURN it — the deliberate-propose path.

        Hard (non-requestable) refusals still refuse. No AARP envelope is
        raised here: a caller who chose to propose gets the typed pending
        Decision back, whatever authority they hold. ``authorization`` carries
        a caller's pre-transaction evaluation (the T09 held lease); the
        binding re-evaluation inside the write transaction happens here
        either way.
        """
        request = self._authorization_request(
            acting, act=act, subject=subject, resource_type="transition", scope=scope
        )
        held = authorization
        if held is None:
            held = self.pdp.evaluate(request)
        self._require_authorized_or_requestable(held)
        decision_id = decision_id or format_address("decision", uuid4().hex)
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self._evaluate(request, connection=connection, held=held)
            self._require_authorized_or_requestable(authz)
            for manifest_id in (from_manifest, to_manifest):
                if (
                    manifest_id is not None
                    and connection.execute(
                        "SELECT 1 FROM manifests WHERE id = ?", (manifest_id,)
                    ).fetchone()
                    is None
                ):
                    raise GateRefusal(
                        f"transition manifest does not exist: {manifest_id}"
                    )
            self._refuse_recalled_target(connection, to_manifest)
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act=act,
                subject=subject,
                proposal=proposal,
                status="pending",
                binding_status="exact",
                scope_id=scope,
                acting=acting,
                authorization=authz,
                reason=reason,
                created_at=created_at,
                from_manifest=from_manifest,
                to_manifest=to_manifest,
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM decisions WHERE id = ?", (decision_id,)
            ).fetchone()
        return self._decision(row)

    def park_interrupt(
        self,
        acting: Actor,
        *,
        proposal: InterruptProposal,
        reason: str,
        decision_id: str | None = None,
        scope: str = ROOT_SCOPE,
    ) -> Decision:
        """Park one execution-agnostic interrupt as an ordinary Decision."""
        request = self._authorization_request(
            acting,
            act="runs.interrupt",
            subject=proposal.response_key,
            resource_type="decision",
            scope=scope,
        )
        held = self.pdp.evaluate(request)
        self._require_authorized_or_requestable(held)
        decision_id = decision_id or format_address("decision", uuid4().hex)
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authorization = self._evaluate(request, connection=connection, held=held)
            self._require_authorized_or_requestable(authorization)
            if proposal.resume is not None:
                resume = InterruptResume.model_validate(proposal.resume)
                target = parse_address(resume.target)
                if connection.execute(
                    "SELECT 1 FROM runnables WHERE name = ?", (target.name,)
                ).fetchone() is None:
                    raise GateRefusal(
                        f"interrupt resume target is not registered: {resume.target}"
                    )
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act="runs.interrupt",
                subject=proposal.response_key,
                proposal=proposal.model_dump(mode="json"),
                status="pending",
                binding_status="observation",
                scope_id=scope,
                acting=acting,
                authorization=authorization,
                reason=reason,
                created_at=utc_now(),
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM decisions WHERE id = ?", (decision_id,)
            ).fetchone()
        return self._decision(row)

    def decide_question(
        self,
        acting: Actor,
        *,
        question: QuestionProposal,
        option: str,
        reason: str,
        answer: Json | None = None,
    ) -> Decision:
        """Mint one pulled-question Decision already resolved by ``acting``."""
        if question.options is not None and option not in question.options:
            raise ValueError(
                f"question {question.about!r} does not offer option {option!r}"
            )
        held = self.authorize(
            acting,
            act="questions.decide",
            subject=question.about,
            resource_type="decision",
            scope=ROOT_SCOPE,
            perform_only=True,
        )
        decision_id = format_address("decision", uuid4().hex)
        now = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authorization = self.authorize(
                acting,
                act="questions.decide",
                subject=question.about,
                resource_type="decision",
                scope=ROOT_SCOPE,
                perform_only=True,
                connection=connection,
                held=held,
            )
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act="questions.decide",
                subject=question.about,
                proposal=question.model_dump(mode="json"),
                status="resolved",
                binding_status="observation",
                scope_id=ROOT_SCOPE,
                acting=acting,
                authorization=authorization,
                reason=reason,
                created_at=now,
                resolution_option=option,
                application={"option": option, "answer": answer},
                resolved_at=now,
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM decisions WHERE id = ?", (decision_id,)
            ).fetchone()
        return self._decision(row)

    def propose_transition(
        self,
        acting: Actor,
        *,
        act: str,
        subject: str,
        proposal: Json,
        from_manifest: str | None,
        to_manifest: str,
        reason: str,
        decision_id: str | None = None,
        scope: str = ROOT_SCOPE,
    ) -> Decision:
        """Park a pending Decision for an act the actor could not perform.

        The park commits first; an unauthorized-but-requestable caller then
        leaves through the kept AARP envelope (access_request naming the
        parked Decision).
        """
        authz = self.pdp.evaluate(
            self._authorization_request(
                acting, act=act, subject=subject, resource_type="transition", scope=scope
            )
        )
        decision = self.park_transition(
            acting,
            act=act,
            subject=subject,
            proposal=proposal,
            from_manifest=from_manifest,
            to_manifest=to_manifest,
            reason=reason,
            decision_id=decision_id,
            scope=scope,
            authorization=authz,
        )
        self._emit_parked_access_request(authz, decision_id=decision.id)
        return decision

    def propose_deployment_transition(
        self,
        acting: Actor,
        *,
        subject: str,
        to_manifest: str | None,
        evidence: list[str],
        reason: str,
        expected_current: str | None = None,
        expected_absent: bool = False,
        scope: str | None = None,
    ) -> Decision:
        # `to_manifest=None` proposes taking the deployment OFF. Absence is a
        # set-live TARGET (ADR 0002, ADR 0014) — the act and the option keep
        # their names; the null target is what says "off".
        # ASYMMETRY, preserved on purpose: unlike the other propose_* doors,
        # a deployment proposal never PARKS. `authorize()` hard-refuses a
        # denied actor (no pdp.evaluate + _require_authorized_or_requestable
        # pair), and no _emit_parked_access_request follows the commit — a
        # denied proposer gets a GateRefusal, never a parked access request.
        if expected_absent and expected_current is not None:
            raise ValueError(
                "expected_current and expected_absent are mutually exclusive: "
                "pin the current Release or pin absence, never both"
            )
        with self.borrow() as connection:
            scope = self._deployment_scope(connection, subject, scope)
        held = self.authorize(
            acting,
            act="deployments.propose-live",
            subject=subject,
            resource_type="transition",
            scope=scope,
        )
        decision_id = format_address("decision", uuid4().hex)
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            scope = self._deployment_scope(connection, subject, scope)
            authorization = self.authorize(
                acting,
                act="deployments.propose-live",
                subject=subject,
                resource_type="transition",
                scope=scope,
                connection=connection,
                held=held,
            )
            if to_manifest is not None:
                target = connection.execute(
                    "SELECT 1 FROM manifests WHERE id=?", (to_manifest,)
                ).fetchone()
                if target is None:
                    raise GateRefusal(
                        f"transition manifest does not exist: {to_manifest}"
                    )
            current = self._deployment_manifest_id(connection, subject)
            if to_manifest is None and current is None:
                raise ValueError(
                    f"nothing is live for {subject!r}; nothing to take off"
                )
            if expected_absent and current is not None:
                refusal = (
                    f"stale deployment proposal for {subject!r}: subject is "
                    f"{current!r}, expected nothing live"
                )
                raise GateRefusal(
                    refusal,
                    context={
                        "reason": refusal,
                        "code": "stale_subject",
                        "current": current,
                        "pinned": None,
                    },
                )
            if expected_current is not None:
                try:
                    expected = parse_address(expected_current)
                except ValueError as error:
                    raise ValueError(
                        "expected current Release must be an exact canonical "
                        "Manifest identity"
                    ) from error
                if (
                    expected.kind != "manifest"
                    or expected.selector is not None
                    or len(expected.name) != 64
                    or any(
                        character not in "0123456789abcdef"
                        for character in expected.name
                    )
                    or expected_current != format_address("manifest", expected.name)
                ):
                    raise ValueError(
                        "expected current Release must be an exact canonical "
                        "'sp://manifest/<digest>' identity"
                    )
                if current != expected_current:
                    reason = (
                        f"stale deployment proposal for {subject!r}: subject is "
                        f"{current!r}, expected {expected_current!r}"
                    )
                    raise GateRefusal(
                        reason,
                        context={
                            "reason": reason,
                            "code": "stale_subject",
                            "current": current,
                            "pinned": expected_current,
                        },
                    )
            proposal = {
                "current_release": current,
                "proposed_release": to_manifest,
                "evidence": evidence,
            }
            if to_manifest is not None:
                self._refuse_recalled_target(connection, to_manifest)
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act="deployments.set-live",
                subject=subject,
                proposal=proposal,
                status="pending",
                binding_status="exact",
                scope_id=scope,
                acting=acting,
                authorization=authorization,
                reason=reason,
                created_at=created_at,
                from_manifest=current,
                to_manifest=to_manifest,
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM decisions WHERE id=?", (decision_id,)
            ).fetchone()
        return self._decision(row)

    @staticmethod
    def _deployment_scope(
        connection: sqlite3.Connection, subject: str, stated: str | None
    ) -> str:
        """The one scope a deployment lives at; a proposal elsewhere refuses.

        Its first proposal places it (the root when that proposal names no
        scope), and every later proposal and decision for the name is
        checked there: an admin who names their own workspace's scope never
        moves another workspace's deployment. Left out, it is the
        deployment's own scope. Read off its decisions (ADR 0002): nothing
        stored to drift.
        """
        first = connection.execute(
            "SELECT scope_id FROM decisions WHERE act='deployments.set-live' "
            "AND subject=? ORDER BY created_at, rowid LIMIT 1",
            (subject,),
        ).fetchone()
        if first is None:
            return stated or ROOT_SCOPE
        home = str(first["scope_id"])
        if stated is not None and stated != home:
            refusal = (
                f"deployment {subject!r} lives at scope {home!r}; "
                f"a proposal at {stated!r} cannot move it"
            )
            raise GateRefusal(
                refusal,
                context={"reason": refusal, "scope": home, "stated": stated},
            )
        return home

    def _insert_decision_row(
        self,
        connection: sqlite3.Connection,
        *,
        decision_id: str,
        act: str,
        subject: str,
        proposal: Json,
        status: str,
        binding_status: str,
        scope_id: str,
        acting: Actor,
        authorization: AuthorizationResponse | None,
        reason: str,
        created_at: str,
        from_manifest: str | None = None,
        to_manifest: str | None = None,
        option_targets: dict[str, str] | None = None,
        resolution_option: str | None = None,
        application: Json | None = None,
        resolved_at: str | None = None,
    ) -> None:
        """THE decision-row writer — every INSERT INTO decisions goes through here.

        ``authorization=None`` is the system shape (`_park_pin_upgrades`): the
        gate itself parks the decision, so both authorization receipt columns
        stay NULL. ``resolution_option`` marks a decision resolved at birth
        (tags.move, manifests.recall) by the same actor under the same
        authorization receipt as the proposal.
        """
        lineage = _canonical(self._lineage(connection, acting.id))
        authorization_decision = (
            authorization.context.get("authorization_decision_id")
            if authorization is not None
            else None
        )
        policy_version = (
            authorization.context.get("policy_version")
            if authorization is not None
            else None
        )
        resolved = resolution_option is not None
        connection.execute(
            "INSERT INTO decisions "
            "(id, act, subject, proposal, status, binding_status, from_manifest, "
            "to_manifest, option_targets, scope_id, proposed_by, proposed_by_kind, "
            "proposed_under, proposal_authorization_decision, "
            "proposal_policy_version, reason, resolution, resolved_by, "
            "resolved_by_kind, resolved_under, resolution_authorization_decision, "
            "resolution_policy_version, resolved_reason, application, created_at, "
            "resolved_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?)",
            (
                decision_id,
                act,
                subject,
                _canonical(proposal),
                status,
                binding_status,
                from_manifest,
                to_manifest,
                _canonical(option_targets or {}),
                scope_id,
                acting.id,
                acting.kind,
                lineage,
                authorization_decision,
                policy_version,
                reason,
                _canonical({"option": resolution_option}) if resolved else None,
                acting.id if resolved else None,
                acting.kind if resolved else None,
                lineage if resolved else "[]",
                authorization_decision if resolved else None,
                policy_version if resolved else None,
                reason if resolved else None,
                _canonical(application) if application is not None else None,
                created_at,
                resolved_at,
            ),
        )

    @staticmethod
    def _refuse_recalled_target(
        connection: sqlite3.Connection, manifest_id: str
    ) -> None:
        recalled = connection.execute(
            "SELECT decision_id, reason FROM recalls WHERE manifest_id=?",
            (manifest_id,),
        ).fetchone()
        if recalled is not None:
            raise GateRefusal(
                f"manifest {manifest_id} was condemned by recall "
                f"{recalled['decision_id']}: {recalled['reason']}"
            )

    def propose_option_transition(
        self,
        acting: Actor,
        *,
        act: str,
        subject: str,
        proposal: Json,
        from_manifest: str,
        option_targets: dict[str, str],
        reason: str,
        decision_id: str | None = None,
        selection: InstanceWritePin | None = None,
    ) -> Decision:
        if not option_targets:
            raise ValueError("multi-option transition requires bound targets")
        # An instance-bound transition lives where its instance lives; the
        # selection names the exact instance, so the scope is derived, never
        # caller-claimed.
        scope = (
            self.get_instance(selection.name, kind=selection.kind).scope_id
            if selection is not None
            else ROOT_SCOPE
        )
        request = self._authorization_request(
            acting,
            act=act,
            subject=subject,
            resource_type="transition",
            scope=scope,
        )
        held = self.pdp.evaluate(request)
        self._require_authorized_or_requestable(held)
        decision_id = decision_id or format_address("decision", uuid4().hex)
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self._evaluate(request, connection=connection, held=held)
            self._require_authorized_or_requestable(authz)
            if selection is not None:
                if selection.name != subject or selection.version != from_manifest:
                    raise GateRefusal(
                        f"transition subject {subject!r} at {from_manifest!r} "
                        f"does not match selection {selection.kind}/{selection.name} "
                        f"at {selection.version!r}"
                    )
                self.require_current_selection(connection, selection)
            for manifest_id in (from_manifest, *option_targets.values()):
                if (
                    connection.execute(
                        "SELECT 1 FROM manifests WHERE id = ?", (manifest_id,)
                    ).fetchone()
                    is None
                ):
                    raise GateRefusal(
                        f"transition manifest does not exist: {manifest_id}"
                    )
            for target_id in option_targets.values():
                self._refuse_recalled_target(connection, target_id)
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act=act,
                subject=subject,
                proposal=proposal,
                status="pending",
                binding_status="exact",
                scope_id=scope,
                acting=acting,
                authorization=authz,
                reason=reason,
                created_at=utc_now(),
                from_manifest=from_manifest,
                option_targets=option_targets,
            )
            connection.commit()
        decision = self.get_decision(decision_id)
        self._emit_parked_access_request(authz, decision_id=decision.id)
        return decision

    def recall_manifest(self, acting: Actor, *, manifest_id: str, reason: str) -> Decision:
        if not reason.strip():
            raise ValueError("recall requires a reason")
        # A recall is decided where the manifest lives (ADR-0025-a-recall-is-decided-where-the-manifest-lives): a release sealed at a workspace's scope is recalled
        # by a grant there or above it, and its decision is listed at that scope.
        scope = self.resolve(manifest_id).scope_id
        held = self.authorize(
            acting, act="manifests.recall", subject=manifest_id, resource_type="manifest", scope=scope, perform_only=True
        )
        decision_id = format_address("decision", uuid4().hex)
        now = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authz = self.authorize(
                acting,
                act="manifests.recall",
                subject=manifest_id,
                resource_type="manifest",
                scope=scope,
                perform_only=True,
                connection=connection,
                held=held,
            )
            prior = connection.execute("SELECT decision_id FROM recalls WHERE manifest_id=?", (manifest_id,)).fetchone()
            if prior is not None:
                raise GateRefusal(f"manifest {manifest_id} is already recalled by {prior['decision_id']}")
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act="manifests.recall",
                subject=manifest_id,
                proposal={"manifest": manifest_id},
                status="resolved",
                binding_status="observation",
                scope_id=scope,
                acting=acting,
                authorization=authz,
                reason=reason,
                created_at=now,
                resolution_option="recall",
                application={"recalled_manifest": manifest_id},
                resolved_at=now,
            )
            connection.execute("INSERT INTO recalls (manifest_id, decision_id, reason, created_at) VALUES (?, ?, ?, ?)", (manifest_id, decision_id, reason, now))
            connection.commit()
        return self.get_decision(decision_id)

    def apply_decision(
        self,
        acting: Actor,
        *,
        decision_id: str,
        option: str,
        reason: str = "apply",
        selection: InstanceWritePin | None = None,
        edits: Json | None = None,
        answer: Json | None = None,
    ) -> Manifest | Decision:
        if option == "retire" and not reason.strip():
            raise ValueError("retiring a test-set case requires a reason")
        if edits is not None:
            self._rebind_admitted_case_edits(
                acting,
                decision_id=decision_id,
                option=option,
                reason=reason,
                edits=edits,
            )
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM decisions WHERE id = ?", (decision_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"decision not found: {decision_id}")
            if row["status"] != "pending":
                raise ValueError(f"decision is already resolved: {decision_id}")
            if answer is not None and row["act"] != "runs.interrupt":
                raise ValueError("answer is only valid when deciding an interrupt")
            handler = self._DECISION_APPLY_HANDLERS.get(
                str(row["act"]), _Decisions._apply_instance_transition
            )
            return handler(
                self,
                connection,
                row,
                acting,
                option=option,
                reason=reason,
                selection=selection,
                answer=answer,
            )

    def _bound_option_target(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        option: str,
    ) -> str:
        """Resolve the applied option to its bound, un-recalled target."""
        decision_id = str(row["id"])
        option_targets = json.loads(row["option_targets"])
        expected_option = SINGLE_OPTION_BY_ACT.get(str(row["act"]))
        if not option_targets and option != expected_option:
            raise ValueError(
                f"decision {decision_id} does not offer option {option!r}"
            )
        selected_target = (
            option_targets.get(option) if option_targets else row["to_manifest"]
        )
        if option_targets and selected_target is None:
            raise ValueError(
                f"decision {decision_id} does not offer option {option!r}"
            )
        if row["binding_status"] != "exact" or selected_target is None:
            raise GateRefusal(
                f"decision {decision_id} is unbound and cannot be applied"
            )
        self._refuse_recalled_target(connection, str(selected_target))
        return str(selected_target)

    def _decision_kind_for_apply(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        manifest_id: str | None,
    ) -> str | None:
        """The apply-side kind ladder: the named manifest's stored kind, else
        the unique instances row for the subject; ambiguity REFUSES here
        (unlike the query-side `_decision_kind`, which returns None)."""
        decision_kind: str | None = None
        if manifest_id is not None:
            manifest_row = connection.execute(
                "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
            ).fetchone()
            if manifest_row is not None:
                stored_kind = self._manifest(manifest_row).state.get("kind")
                if stored_kind is not None:
                    decision_kind = str(stored_kind)
        if decision_kind is None:
            kind_rows = connection.execute(
                "SELECT kind FROM instances WHERE name = ? ORDER BY kind",
                (row["subject"],),
            ).fetchall()
            if len(kind_rows) == 1:
                decision_kind = str(kind_rows[0]["kind"])
            elif len(kind_rows) > 1:
                candidates = ", ".join(
                    f"{candidate['kind']}/{row['subject']}"
                    for candidate in kind_rows
                )
                raise GateRefusal(
                    f"decision {row['id']} has no kind pin; candidates: "
                    f"{candidates}"
                )
        return decision_kind

    def _require_selection_matches(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        decision_kind: str | None,
        selection: InstanceWritePin,
    ) -> None:
        if row["subject"] != selection.name or decision_kind != selection.kind:
            raise GateRefusal(
                f"decision {row['id']} targets "
                f"{decision_kind}/{row['subject']}, not "
                f"{selection.kind}/{selection.name}"
            )
        self.require_current_selection(connection, selection)

    def _authorize_application(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        acting: Actor,
        *,
        act: str | None = None,
        resource_type: str = "transition",
    ) -> AuthorizationResponse:
        """The binding check for an apply: reads on the apply transaction.

        THE pre-authorize step every apply handler passes through, so the
        decision and its proposer reach the gate's four-eyes predicate on
        every application. Born-resolved decisions (tags.move,
        manifests.recall) never reach apply and are exempt by construction.
        """
        return self.authorize(
            acting,
            act=str(row["act"]) if act is None else act,
            subject=str(row["subject"]),
            resource_type=resource_type,
            scope=str(row["scope_id"]),
            perform_only=True,
            connection=connection,
            resource_properties={
                "decision": str(row["id"]),
                "proposed_by": str(row["proposed_by"]),
            },
        )

    @staticmethod
    def _require_decision_fresh(row: sqlite3.Row, current: str | None) -> None:
        expected = row["from_manifest"]
        if current != expected:
            reason = (
                f"stale decision {row['id']}: subject is {current!r}, "
                f"expected {expected!r}"
            )
            raise GateRefusal(
                reason,
                context={
                    "reason": reason,
                    "code": "stale_subject",
                    "current": current,
                    "pinned": expected,
                },
            )

    @staticmethod
    def _require_target_manifest(
        connection: sqlite3.Connection, selected_target: str
    ) -> sqlite3.Row:
        target = connection.execute(
            "SELECT * FROM manifests WHERE id = ?", (selected_target,)
        ).fetchone()
        if target is None:
            raise GateRefusal(
                f"bound target manifest does not exist: {selected_target}"
            )
        return target

    def _resolve_applied_decision(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        acting: Actor,
        authorization: AuthorizationResponse,
        *,
        option: str,
        reason: str,
        selected_target: str,
        target: sqlite3.Row,
    ) -> Manifest:
        """Record the resolution, commit, and hand back the applied manifest."""
        self._record_decision_resolution(
            connection,
            decision_id=str(row["id"]),
            acting=acting,
            authorization=authorization,
            option=option,
            reason=reason,
            application={
                "from_manifest": row["from_manifest"],
                "to_manifest": selected_target,
                "applied_by": acting.id,
            },
        )
        connection.commit()
        return self._manifest(target)

    def _apply_instance_create(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        acting: Actor,
        *,
        option: str,
        reason: str,
        selection: InstanceWritePin | None,
        answer: Json | None = None,
    ) -> Manifest:
        """Apply a parked instances.create: register the instance at its
        bound target. Not instance-bound — a selection is optional."""
        del answer
        selected_target = self._bound_option_target(connection, row, option)
        decision_kind = self._decision_kind_for_apply(
            connection, row, manifest_id=selected_target
        )
        if selection is not None:
            self._require_selection_matches(
                connection, row, decision_kind, selection
            )
        authz = self._authorize_application(connection, row, acting)
        instance = connection.execute(
            "SELECT current_manifest FROM instances "
            "WHERE kind = ? AND name = ?",
            (decision_kind, row["subject"]),
        ).fetchone()
        if instance is None and row["from_manifest"] is None:
            current = None
        elif instance is None:
            raise GateRefusal(
                f"transition subject is not registered: {row['subject']}"
            )
        else:
            current = str(instance["current_manifest"])
        self._require_decision_fresh(row, current)
        target = self._require_target_manifest(connection, selected_target)
        target_manifest = self._manifest(target)
        self._register_instance(
            connection,
            name=row["subject"],
            kind=target_manifest.state["kind"],
            birth_manifest=target_manifest.birth_manifest,
            current_manifest=target_manifest.id,
            scope_id=target_manifest.scope_id,
            created_at=utc_now(),
        )
        return self._resolve_applied_decision(
            connection,
            row,
            acting,
            authz,
            option=option,
            reason=reason,
            selected_target=selected_target,
            target=target,
        )

    def _apply_deployment_go_live(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        acting: Actor,
        *,
        option: str,
        reason: str,
        selection: InstanceWritePin | None,
        answer: Json | None = None,
    ) -> Manifest | Decision:
        """Apply deployments.set-live: the fold over resolved set-live
        decisions IS the deployment — no instances row is touched.

        A null `to_manifest` is the decision to take the name OFF: there is
        no option target to bind and no manifest to hand back, so the applied
        DECISION is the answer. Everything else — freshness, authority, the
        application receipt — is the ordinary set-live path."""
        del answer
        # A deployment decision carries no kind pin, so a selection can never
        # match it (decision_kind None) — exactly as the shared body behaved.
        if row["to_manifest"] is None:
            # The same two guards _bound_option_target applies, minus the
            # three that need a target (recall, existence, option_targets):
            # the option must be the one this act offers, and the proposal
            # must still be exactly bound — here, bound to nothing.
            expected_option = SINGLE_OPTION_BY_ACT[str(row["act"])]
            if option != expected_option:
                raise ValueError(
                    f"decision {row['id']} does not offer option {option!r}"
                )
            if row["binding_status"] != "exact":
                raise GateRefusal(
                    f"decision {row['id']} is unbound and cannot be applied"
                )
            if selection is not None:
                self._require_selection_matches(connection, row, None, selection)
            authz = self._authorize_application(connection, row, acting)
            current = self._deployment_manifest_id(
                connection, str(row["subject"])
            )
            self._require_decision_fresh(row, current)
            self._record_decision_resolution(
                connection,
                decision_id=str(row["id"]),
                acting=acting,
                authorization=authz,
                option=option,
                reason=reason,
                application={
                    "from_manifest": row["from_manifest"],
                    "to_manifest": None,
                    "applied_by": acting.id,
                },
            )
            connection.commit()
            resolved = connection.execute(
                "SELECT * FROM decisions WHERE id = ?", (row["id"],)
            ).fetchone()
            return self._decision(resolved)
        selected_target = self._bound_option_target(connection, row, option)
        if selection is not None:
            self._require_selection_matches(connection, row, None, selection)
        authz = self._authorize_application(connection, row, acting)
        current = self._deployment_manifest_id(connection, str(row["subject"]))
        self._require_decision_fresh(row, current)
        target = self._require_target_manifest(connection, selected_target)
        return self._resolve_applied_decision(
            connection,
            row,
            acting,
            authz,
            option=option,
            reason=reason,
            selected_target=selected_target,
            target=target,
        )

    def _apply_instance_transition(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        acting: Actor,
        *,
        option: str,
        reason: str,
        selection: InstanceWritePin | None,
        answer: Json | None = None,
    ) -> Manifest:
        """The DEFAULT handler: an instance-bound transition advances the
        instance's current manifest to the bound target."""
        del answer
        selected_target = self._bound_option_target(connection, row, option)
        decision_kind = self._decision_kind_for_apply(
            connection, row, manifest_id=row["from_manifest"]
        )
        if selection is None:
            raise GateRefusal(
                f"instance decision {row['id']} must be applied through "
                "an InstanceHandle selection"
            )
        self._require_selection_matches(connection, row, decision_kind, selection)
        authz = self._authorize_application(connection, row, acting)
        instance = connection.execute(
            "SELECT current_manifest FROM instances "
            "WHERE kind = ? AND name = ?",
            (decision_kind, row["subject"]),
        ).fetchone()
        if instance is None:
            raise GateRefusal(
                f"transition subject is not registered: {row['subject']}"
            )
        current = str(instance["current_manifest"])
        # An option whose target is the version proposed from (a publication's
        # `keep`) moves nothing: it needs no fresh subject and writes nothing.
        moves = selected_target != row["from_manifest"]
        if moves:
            self._require_decision_fresh(row, current)
        target = self._require_target_manifest(connection, selected_target)
        if moves:
            connection.execute(
                "UPDATE instances SET current_manifest = ? "
                "WHERE kind = ? AND name = ?",
                (selected_target, decision_kind, row["subject"]),
            )
        return self._resolve_applied_decision(
            connection,
            row,
            acting,
            authz,
            option=option,
            reason=reason,
            selected_target=selected_target,
            target=target,
        )

    def _record_decision_resolution(
        self,
        connection: sqlite3.Connection,
        *,
        decision_id: str,
        acting: Actor,
        authorization: AuthorizationResponse,
        option: str,
        reason: str,
        application: Json,
    ) -> None:
        connection.execute(
            "UPDATE decisions SET status='resolved', resolution=?, resolved_by=?, "
            "resolved_by_kind=?, resolution_authorization_decision=?, "
            "resolution_policy_version=?, resolved_under=?, resolved_reason=?, "
            "application=?, resolved_at=? WHERE id=?",
            (
                _canonical({"option": option}),
                acting.id,
                acting.kind,
                authorization.context.get("authorization_decision_id"),
                authorization.context.get("policy_version"),
                _canonical(self._lineage(connection, acting.id)),
                reason,
                _canonical(application),
                utc_now(),
                decision_id,
            ),
        )

    def _apply_edge_upgrade(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        acting: Actor,
        *,
        option: str,
        reason: str,
        selection: InstanceWritePin | None = None,
        answer: Json | None = None,
    ) -> Manifest:
        """Resolve a parked pin-upgrade suggestion at its pinning scope.

        Owns its WHOLE lifecycle (option validation, authorize, writes,
        commit); ``selection`` is accepted for the uniform handler signature
        and ignored, exactly as the old early-return dispatch ignored it.
        """
        del selection, answer
        decision_id = str(row["id"])
        option_targets = json.loads(row["option_targets"])
        if option not in option_targets:
            raise ValueError(
                f"decision {decision_id} does not offer option {option!r}"
            )
        proposal = json.loads(row["proposal"])
        edge_row = connection.execute(
            "SELECT * FROM edges WHERE id=?", (proposal["edge"],)
        ).fetchone()
        if edge_row is None:
            raise GateRefusal(f"edge no longer exists: {proposal['edge']}")
        edge = self._edge(edge_row)
        if edge.selector != row["from_manifest"]:
            reason = (
                f"stale upgrade suggestion {decision_id}: pin is at "
                f"{edge.selector!r}, expected {row['from_manifest']!r}"
            )
            raise GateRefusal(
                reason,
                context={
                    "reason": reason,
                    "code": "stale_subject",
                    "current": edge.selector,
                    "pinned": row["from_manifest"],
                },
            )
        authz = self._authorize_application(
            connection, row, acting, act="edges.upgrade"
        )
        target_id = str(option_targets[option])
        self._refuse_recalled_target(connection, target_id)
        if option == "upgrade":
            connection.execute(
                "UPDATE edges SET selector=? WHERE id=?",
                (str(row["to_manifest"]), edge.id),
            )
        self._record_decision_resolution(
            connection,
            decision_id=decision_id,
            acting=acting,
            authorization=authz,
            option=option,
            reason=reason,
            application={
                "from_manifest": row["from_manifest"],
                "to_manifest": target_id,
                "applied_by": acting.id,
            },
        )
        connection.commit()
        return self.resolve(target_id)

    def _resolve_interrupt(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        acting: Actor,
        *,
        option: str,
        reason: str,
        selection: InstanceWritePin | None = None,
        answer: Json | None = None,
    ) -> Decision:
        """Resolve the decision row only; execution remains outside sp."""
        del selection
        proposal = InterruptProposal.model_validate(json.loads(row["proposal"]))
        if option not in proposal.options:
            raise ValueError(
                f"decision {row['id']} does not offer option {option!r}"
            )
        authorization = self._authorize_application(
            connection, row, acting, act="runs.interrupt", resource_type="decision"
        )
        self._record_decision_resolution(
            connection,
            decision_id=str(row["id"]),
            acting=acting,
            authorization=authorization,
            option=option,
            reason=reason,
            application={"option": option, "answer": answer},
        )
        connection.commit()
        resolved = connection.execute(
            "SELECT * FROM decisions WHERE id = ?", (row["id"],)
        ).fetchone()
        return self._decision(resolved)

    # The decision-kind registry: act → apply handler. apply_decision looks
    # the pending row's act up here; every act WITHOUT an entry takes the
    # default instance-transition path (_apply_instance_transition). Handlers
    # share one signature: (self, connection, row, acting, *, option, reason,
    # selection) → Manifest, and each owns its own commit.
    #
    # Two acts write decisions but NEVER pass through apply_decision, so they
    # have no entry here BY DESIGN: tags.move and manifests.recall are
    # resolved at birth inside move_tag / recall_manifest.
    #
    # _pending_sentence renders a UI sentence per act — keep its vocabulary
    # in sync with this table's.
    _DECISION_APPLY_HANDLERS: dict[
        str, Callable[..., Manifest | Decision]
    ] = {
        "edges.upgrade": _apply_edge_upgrade,
        "layers.promote": _apply_promotion,
        "instances.create": _apply_instance_create,
        "deployments.set-live": _apply_deployment_go_live,
        "runs.interrupt": _resolve_interrupt,
    }
