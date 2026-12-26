"""The evals/goldens seam: golden proposals, test sets, retirement."""

from __future__ import annotations

import hashlib
from uuid import uuid4

from sp.address import format_address
from sp.records import (
    Actor,
    AnswerTrace,
    Decision,
    Golden,
    GoldenAdmissionProposal,
    InstanceWritePin,
    Json,
    Manifest,
    ProvenanceEdge,
    TestSetVersion,
    utc_now,
)

from sp.store._base import (
    _canonical,
)


class _Evals:
    """evals seam methods of GateStore (composed in sp.store._core)."""

    def _rebind_admitted_case_edits(
        self,
        acting: Actor,
        *,
        decision_id: str,
        option: str,
        reason: str,
        edits: Json,
    ) -> None:
        """Re-bind an admit-golden decision's approve target to an edited case.

        Validation of the ``edits`` kwarg, not act dispatch: only approving a
        test-set case accepts edits; every other act refuses them.
        """
        decision = self.get_decision(decision_id)
        if decision.act != "test-sets.admit-golden" or option != "approve":
            raise ValueError("edits are only accepted when approving a test-set case")
        if not isinstance(decision.proposal, GoldenAdmissionProposal):
            raise ValueError("admit-golden decision has an invalid proposal")
        unknown = set(edits) - {"question", "expected_answer"}
        if unknown:
            raise ValueError(f"unknown case edits: {sorted(unknown)!r}")
        # The same authorization the apply itself will take, named the same
        # way: this mint IS part of resolving that decision, so the gate sees
        # the decision and its proposer here too (four-eyes refuses at the
        # first door instead of after an edited candidate is already minted),
        # and the candidate carries the applier's receipt unchanged.
        application_properties = {
            "decision": decision.id,
            "proposed_by": decision.proposed_by,
        }
        edit_authz = self.authorize(
            acting,
            act=decision.act,
            subject=decision.subject,
            resource_type="transition",
            scope=decision.scope_id,
            perform_only=True,
            resource_properties=application_properties,
        )
        golden = {**decision.proposal.golden, **edits}
        current = self.resolve(decision.from_manifest or "")
        current_content = self._read_instance_content(current.content_ref)
        items = [*current_content.get("items", []), golden]
        content_ref = self._write_instance_content(
            {**current_content, "items": items}
        )
        # The edited candidate carries the receipt of the authorization
        # that actually gated it — the applier's, not the proposer's — and
        # the instance-level column fields the version card renders.
        target = self._mint_instance_version(
            acting,
            instance=decision.subject,
            kind="test-set",
            version=current.version + 1,
            reason=reason,
            authorized_by=decision.id,
            content_ref=content_ref,
            scope_id=decision.scope_id,
            authorization=edit_authz,
            provenance=[
                ProvenanceEdge(
                    relation="birth-resolution",
                    target=current.birth_resolution,
                ),
                ProvenanceEdge(relation="parent", target=current.id),
            ],
            extra_state={"cases": len(items), "status": "ready"},
        )
        with self.borrow() as edit_connection:
            edit_connection.execute("BEGIN IMMEDIATE")
            self.authorize(
                acting,
                act=decision.act,
                subject=decision.subject,
                resource_type="transition",
                scope=decision.scope_id,
                perform_only=True,
                connection=edit_connection,
                held=edit_authz,
                resource_properties=application_properties,
            )
            edit_connection.execute(
                "UPDATE decisions SET option_targets=? WHERE id=?",
                (
                    _canonical({"approve": target.id, "retire": current.id}),
                    decision_id,
                ),
            )
            edit_connection.commit()

    def propose_golden(
        self,
        acting: Actor,
        *,
        instance: str,
        answer: AnswerTrace,
        expected_answer: str,
        reason: str,
    ) -> Decision:
        target_instance = self.get_instance(instance, kind="test-set")
        current = self.resolve(target_instance.current_manifest)
        if current.role != "instance-version":
            raise ValueError(f"instance current manifest has role {current.role!r}")
        # The decision lives where the instance lives: authorize, stamp the
        # candidate manifest, and store the decision at the instance's scope.
        scope = target_instance.scope_id
        authz = self.pdp.evaluate(
            self._authorization_request(
                acting,
                act="test-sets.admit-golden",
                subject=instance,
                resource_type="instance",
                scope=scope,
            )
        )
        self._require_authorized_or_requestable(authz)
        current_content = self._read_instance_content(current.content_ref)
        decision_id = format_address("decision", uuid4().hex)
        golden = Golden(
            id=format_address("golden", uuid4().hex),
            source_trace_id=answer.trace_id,
            question=answer.question,
            observed_answer=answer.answer,
            expected_answer=expected_answer,
            answer_resolution=answer.resolution,
            answer_content=answer.content,
            proposing_actor=acting.id,
            admission_decision=decision_id,
            origin={"kind": "run", "run": answer.trace_id},
        )
        golden_body = golden.model_dump(mode="json", exclude_computed_fields=True)
        proposed_content_digest = hashlib.sha256(
            _canonical(golden_body).encode("utf-8")
        ).hexdigest()
        next_content = {
            **current_content,
            "items": [*current_content.get("items", []), golden_body],
        }
        content_ref = self._write_instance_content(next_content)
        target = self._mint_instance_version(
            acting,
            instance=instance,
            kind=target_instance.kind,
            version=current.version + 1,
            reason=reason,
            authorized_by=decision_id,
            content_ref=content_ref,
            scope_id=scope,
            authorization=authz,
            provenance=[
                ProvenanceEdge(
                    relation="birth-resolution", target=current.birth_resolution
                ),
                ProvenanceEdge(relation="parent", target=current.id),
            ],
            extra_state={
                "cases": len(next_content["items"]),
                "status": "ready",
            },
        )
        proposal = {
            "instance": instance,
            "golden": golden_body,
            "options": ["approve", "retire"],
            "current_instance_version": current.id,
            "proposed_content_digest": proposed_content_digest,
        }
        created_at = utc_now()
        with self.borrow() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Binding evaluation: the decision row parks or refuses on the
            # write snapshot; the pre-minted candidate keeps its receipt
            # (a content hash — identical in an unchanged world).
            authz = self._evaluate(
                self._authorization_request(
                    acting,
                    act="test-sets.admit-golden",
                    subject=instance,
                    resource_type="instance",
                    scope=scope,
                ),
                connection=connection,
                held=authz,
            )
            self._require_authorized_or_requestable(authz)
            self._insert_decision_row(
                connection,
                decision_id=decision_id,
                act="test-sets.admit-golden",
                subject=instance,
                proposal=proposal,
                status="pending",
                binding_status="exact",
                scope_id=scope,
                acting=acting,
                authorization=authz,
                reason=reason,
                created_at=created_at,
                from_manifest=current.id,
                to_manifest=target.id,
                option_targets={"approve": target.id, "retire": current.id},
            )
            connection.commit()
        decision = self.get_decision(decision_id)
        self._emit_parked_access_request(authz, decision_id=decision.id)
        return decision

    def test_set(self, manifest_id: str) -> TestSetVersion:
        manifest = self.resolve(manifest_id)
        if manifest.role != "instance-version":
            raise ValueError(f"manifest is not an instance version: {manifest_id}")
        if manifest.state.get("kind") != "test-set":
            raise ValueError(f"manifest is not 'test-set': {manifest_id}")
        content = self._read_instance_content(manifest.content_ref)
        return TestSetVersion(
            version=manifest,
            goldens=[Golden.model_validate(item) for item in content.get("items", [])],
        )

    def retire_golden(
        self,
        acting: Actor,
        *,
        instance: str,
        golden_id: str,
        reason: str,
        selection: InstanceWritePin,
    ) -> Manifest:
        if not reason.strip():
            raise ValueError("retiring a test-set case requires a reason")
        with self.borrow() as connection:
            self.require_current_selection(connection, selection)
        # The retirement decision lives where the test-set lives; the act is
        # authorized there BEFORE the candidate is minted, and the candidate
        # carries that receipt (propose_transition re-evaluates the identical
        # request, so the decision row records the same receipt).
        scope = self.get_instance(instance, kind="test-set").scope_id
        authz = self.pdp.evaluate(
            self._authorization_request(
                acting,
                act="test-sets.retire-golden",
                subject=instance,
                resource_type="transition",
                scope=scope,
            )
        )
        self._require_authorized_or_requestable(authz)
        current = self.resolve(selection.version)
        content = self._read_instance_content(current.content_ref)
        items = list(content.get("items", []))
        retained = [item for item in items if item.get("id") != golden_id]
        if len(retained) == len(items):
            raise ValueError(f"golden case not found: {golden_id}")
        decision_id = format_address("decision", uuid4().hex)
        content_ref = self._write_instance_content({**content, "items": retained})
        target = self._mint_instance_version(
            acting,
            instance=instance,
            kind="test-set",
            version=current.version + 1,
            reason=reason,
            authorized_by=decision_id,
            content_ref=content_ref,
            scope_id=scope,
            authorization=authz,
            provenance=[
                ProvenanceEdge(
                    relation="birth-resolution", target=current.birth_resolution
                ),
                ProvenanceEdge(relation="parent", target=current.id),
            ],
            extra_state={
                "cases": len(retained),
                "status": "ready" if retained else "curating",
            },
        )
        decision = self.propose_transition(
            acting,
            act="test-sets.retire-golden",
            subject=instance,
            proposal={"instance": instance, "golden_id": golden_id},
            from_manifest=current.id,
            to_manifest=target.id,
            reason=reason,
            decision_id=decision_id,
            scope=scope,
        )
        return self.apply_decision(
            acting,
            decision_id=decision.id,
            option="retire",
            reason=reason,
            selection=selection,
        )
