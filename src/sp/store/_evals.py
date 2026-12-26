"""The evals/goldens seam: test sets and the retirement of their cases."""

from __future__ import annotations

from uuid import uuid4

from sp.address import format_address
from sp.records import (
    Actor,
    Golden,
    InstanceWritePin,
    Json,
    Manifest,
    ProvenanceEdge,
    TestSetVersion,
)


class _Evals:
    """evals seam methods of GateStore (composed in sp.store._core)."""

    @staticmethod
    def _test_set_state(kind: str, content: Json) -> Json:
        """The columns a test set declares, read off the content of one version."""
        if kind != "test-set":
            return {}
        items = content.get("items")
        cases = len(items) if isinstance(items, list) else 0
        return {"cases": cases, "status": "ready" if cases else "curating"}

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
        test_set = self.get_instance(instance, kind="test-set")
        scope = test_set.scope_id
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
                self._birth_edge(test_set, current),
                ProvenanceEdge(relation="parent", target=current.id),
            ],
            extra_state=self._test_set_state("test-set", {"items": retained}),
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
