from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from projects.handbook_demo import demo_qa_space
import sp
from sp import AuthorizationRefused, Conflict, KindManifest, Manifest, NotFound, init_gate
from sp.local import InProcessGateServer, bearer_header


def test_w4_selects_one_generic_handle_and_refuses_ambiguous_bare_names(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "selection"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        gate = world.login(bootstrap.credential)
        gate.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
        knowledge_base = gate.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="shared",
            using="demo-qa",
            reason="birth the knowledge base",
        )
        assert gate.instances.select("shared").pin == knowledge_base.id
        product_variant = gate.instances.create(
            scope=sp.ROOT,
            kind="product-variant",
            name="shared",
            using="demo-qa",
            reason="birth the product variant",
        )
        assert isinstance(knowledge_base, Manifest)
        assert isinstance(product_variant, Manifest)

        selected = gate.instances.select("knowledge-base/shared")
        assert selected.address == "sp://knowledge-base/shared"
        assert selected.pin == knowledge_base.id
        assert selected.current() == knowledge_base
        assert selected.history() == [knowledge_base]
        assert (
            gate.instances.select("knowledge-base/shared@v1").pin == knowledge_base.id
        )

        with pytest.raises(
            NotFound,
            match=r"ambiguous instance name 'shared'.*knowledge-base/shared.*product-variant/shared",
        ):
            gate.instances.select("shared")
        with pytest.raises(NotFound, match="instance tag is not registered.*prod"):
            gate.instances.select("knowledge-base/shared@prod")

        with sqlite3.connect(data_dir / "gate.db") as connection:
            connection.execute(
                "UPDATE instances SET current_manifest = ? "
                "WHERE kind = 'knowledge-base' AND name = 'shared'",
                (product_variant.id,),
            )
        with pytest.raises(
            AuthorizationRefused,
            match="has kind 'product-variant', expected 'knowledge-base'",
        ):
            gate.instances.select("knowledge-base/shared")
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)


def test_document_payload_publication_is_pinned_versioned_and_governed(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "content-publication"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        operator = world.login(bootstrap.credential)
        operator.register_kind(
            KindManifest(
                kind="instruction",
                family="document-payload",
                lifecycle=["active"],
            )
        )
        v1_content = {"currency": "USD", "threshold": 1000}
        v1 = operator.instances.create(
            kind="instruction",
            name="financial-review",
            content=v1_content,
            reason="birth the financial review instruction",
            scope=sp.ROOT,
        )
        original = operator.instances.select("instruction/financial-review")
        v2_content = {"currency": "USD", "threshold": 2500}
        v2 = original.publish(
            content=v2_content,
            reason="raise the financial review threshold",
        )

        current = operator.instances.select("instruction/financial-review")
        assert current.pin == v2.id
        assert current.content() == v2_content
        assert (
            operator.instances.select("instruction/financial-review@v1").content()
            == v1_content
        )
        assert [version.id for version in current.history()] == [v1.id, v2.id]
        assert v2.version == 2
        assert v2.parent == v1.id
        assert v2.birth_manifest == v1.id
        assert v2.reason == "raise the financial review threshold"
        assert v2.principal == bootstrap.actor.id
        assert v2.policy_version == "1"
        assert v2.authorized_by is None
        assert v2.content_ref.startswith("sha256:")

        with pytest.raises(sp.StaleSubject, match="stale instance write"):
            original.publish(
                content={"currency": "USD", "threshold": 3000},
                reason="refuse publication from stale v1",
            )

        revision = operator.instances.revise(
            current,
            digest="a" * 64,
            reason="attest external source drift without publishing",
        )
        assert revision.version == 2
        assert current.current().id == v2.id
        assert [
            (item.role, item.state["version"]) for item in current.history()
        ] == [
            ("instance-version", 1),
            ("instance-version", 2),
            ("content-revision", 2),
        ]

        agent_registration = operator.actors.add(
            name="publication-agent",
            kind="agent",
            role="agent",
            reason="propose instruction publications",
        )
        agent = world.login(agent_registration.credential)
        agent_selection = agent.instances.select("instruction/financial-review")
        proposed_content = {"currency": "USD", "threshold": 5000}
        with pytest.raises(sp.ApprovalRequired) as parked:
            agent_selection.publish(
                content=proposed_content,
                reason="suggest enhanced review threshold",
            )
        decision = parked.value.decision
        assert isinstance(decision.proposal, sp.InstancePublicationProposal)
        assert decision.act == "instances.publish"
        assert decision.from_manifest == v2.id
        assert decision.to_manifest == decision.proposal.target_manifest
        assert decision.proposal.from_version == v2.id
        assert current.current().id == v2.id

        applied = current.decide(
            decision,
            option="publish",
            reason="approve the exact agent publication",
        ).as_instance_version()
        assert applied.id == decision.to_manifest
        assert applied.authorized_by == decision.id
        assert applied.principal == agent_registration.actor.id
        assert applied.parent == v2.id
        assert applied.birth_manifest == v1.id
        assert (
            operator.instances.select("instruction/financial-review").content()
            == proposed_content
        )

        v3_selection = operator.instances.select("instruction/financial-review")
        stale_decision = v3_selection.propose(
            content={"currency": "USD", "threshold": 7500},
            reason="park a candidate that will become stale",
        )
        v4_content = {"currency": "USD", "threshold": 6000}
        v4 = v3_selection.publish(
            content=v4_content,
            reason="advance before resolving the parked candidate",
        )
        with pytest.raises(sp.StaleSubject, match="stale instance write"):
            v3_selection.decide(
                stale_decision,
                option="publish",
                reason="refuse the stale exact target",
            )
        latest = operator.instances.select("instruction/financial-review")
        assert latest.pin == v4.id
        assert latest.content() == v4_content
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)


def test_deliberate_publication_proposal_parks_for_perform_actor(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "deliberate-content-publication"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        operator = world.login(bootstrap.credential)
        operator.register_kind(
            KindManifest(kind="instruction", family="document-payload")
        )
        v1 = operator.instances.create(
            kind="instruction",
            name="financial-review",
            content={"threshold": 1000},
            reason="birth the financial review instruction",
            scope=sp.ROOT,
        )
        selected = operator.instances.select("instruction/financial-review")
        decision = selected.propose(
            content={"threshold": 2000},
            reason="request review despite holding perform authority",
        )

        assert decision.status == "pending"
        assert isinstance(decision.proposal, sp.InstancePublicationProposal)
        assert selected.current().id == v1.id
        assert decision.to_manifest is not None
        target = operator.resolve(decision.to_manifest).as_instance_version()
        assert target.authorized_by == decision.id
        assert target.parent == v1.id

        applied = selected.decide(
            decision,
            option="publish",
            reason="approve the deliberate proposal",
        ).as_instance_version()
        assert applied.id == target.id
        assert operator.instances.select("instruction/financial-review").content() == {
            "threshold": 2000
        }

        operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
        operator.instances.create(
            kind="knowledge-base",
            name="financial-records",
            using="demo-qa",
            reason="birth a non-document-payload instance",
            scope=sp.ROOT,
        )
        with pytest.raises(
            Conflict,
            match="content publication requires 'document-payload'",
        ):
            operator.instances.select("knowledge-base/financial-records").publish(
                content={"threshold": 3000},
                reason="refuse content publication for another Kind family",
            )
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)


def test_an_expert_refuses_a_proposed_version_on_record(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    """A parked next version offers `publish` and `keep`: an expert's `keep`
    resolves it on record and leaves the version it was proposed from current."""
    data_dir = tmp_path / "refused-publication"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        operator = world.login(bootstrap.credential)
        operator.register_kind(
            KindManifest(kind="instruction", family="document-payload")
        )
        v1 = operator.instances.create(
            kind="instruction",
            name="agent-instructions",
            content={"text": "Answer from the runbooks."},
            reason="birth the agent's instructions",
            scope=sp.ROOT,
        )
        dan = world.login(
            operator.actors.add(
                reason="refusal test", name="dan", kind="human", role="expert"
            ).credential
        )
        noam = world.login(
            operator.actors.add(
                reason="refusal test", name="noam", kind="agent", role="agent"
            ).credential
        )

        # An agent's publish parks (it may only propose), and so does its propose.
        with pytest.raises(sp.ApprovalRequired) as parked:
            noam.instances.select("instruction/agent-instructions").publish(
                content={"text": "Answer from memory."},
                reason="an agent's change",
            )
        refused = parked.value.decision
        proposed = noam.instances.select("instruction/agent-instructions").propose(
            content={"text": "Answer from the runbooks, citing pages."},
            reason="an agent's second change",
        )
        for decision in (refused, proposed):
            assert decision.status == "pending"
            assert set(decision.option_targets) == {"publish", "keep"}
            assert decision.option_targets["keep"] == v1.id
        for item in dan.pending():
            assert [option.name for option in item.options] == ["publish", "keep"]

        selected = dan.instances.select("instruction/agent-instructions")
        kept = selected.decide(refused, option="keep", reason="it drops the citations")
        assert kept.id == v1.id
        assert selected.current().id == v1.id
        assert selected.content() == {"text": "Answer from the runbooks."}
        on_record = dan.decision(refused.id)
        assert on_record.status == "resolved"
        assert on_record.resolution == {"option": "keep"}
        assert on_record.resolved_reason == "it drops the citations"
        with pytest.raises(Exception, match="already resolved"):
            selected.decide(refused, option="publish", reason="too late")

        outdated = noam.instances.select("instruction/agent-instructions").propose(
            content={"text": "Answer from the newest runbook."},
            reason="an agent's change from the same version",
        )
        published = dan.instances.select("instruction/agent-instructions").decide(
            proposed, option="publish", reason="the citations help"
        )
        assert published.id == proposed.to_manifest
        assert dan.instances.select("instruction/agent-instructions").content() == {
            "text": "Answer from the runbooks, citing pages."
        }

        # A proposal from a version since replaced cannot be published, and its
        # `keep` moves nothing, so it is still recorded.
        current = dan.instances.select("instruction/agent-instructions")
        with pytest.raises(sp.StaleSubject):
            current.decide(outdated, option="publish", reason="stale")
        assert current.decide(outdated, option="keep", reason="superseded").id == v1.id
        assert dan.decision(outdated.id).resolution == {"option": "keep"}
        assert dan.instances.select("instruction/agent-instructions").current().id == published.id
        again = noam.instances.select("instruction/agent-instructions").propose(
            content={"text": "Answer briefly."}, reason="a third change"
        )
        with pytest.raises(AuthorizationRefused):
            noam.instances.select("instruction/agent-instructions").decide(
                again, option="keep", reason="an agent never decides"
            )
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)


def test_generic_handle_does_not_advertise_project_door_verbs(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    """Discovery metadata replaces generic methods that fail at runtime."""
    data_dir = tmp_path / "upload-capability"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        gate = world.login(bootstrap.credential)
        gate.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
        gate.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="capability-kb",
            using="demo-qa",
            reason="birth the knowledge base",
        )
        handle = gate.instances.select("knowledge-base/capability-kb")

        assert handle.doors == {}
        assert not hasattr(handle, "upload")
        assert not hasattr(handle, "add_index")
        assert not hasattr(handle, "search")
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)


def test_document_payload_birth_and_exact_pin_read(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "document-payload"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        gate = world.login(bootstrap.credential)
        gate.register_kind(
            KindManifest(
                kind="instruction",
                family="document-payload",
                lifecycle=["active"],
            )
        )
        content = {
            "currency": "USD",
            "review_thresholds": {"manual": 1000, "enhanced": 5000},
        }
        canonical = json.dumps(
            content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        expected_digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with sqlite3.connect(data_dir / "gate.db") as connection:
            resolutions_before = connection.execute(
                "SELECT COUNT(*) FROM manifests WHERE role='resolution'"
            ).fetchone()[0]

        version = gate.instances.create(
            kind="instruction",
            name="financial-review",
            content=content,
            reason="record the approved review thresholds",
            scope=sp.ROOT,
        )
        handle = gate.instances.select("instruction/financial-review@v1")
        instance = handle.instance

        assert handle.pin == version.id
        assert handle.content() == content
        assert handle.history() == [version]
        assert instance.birth_manifest == version.id
        assert instance.current_manifest == version.id
        assert instance.scope_id == version.scope_id == sp.ROOT
        assert version.birth_manifest == version.id
        assert version.provenance == []
        assert version.state["status"] == "active"
        assert version.content_ref == f"sha256:{expected_digest}"
        assert [material.model_dump(mode="json") for material in version.materials] == [
            {
                "name": "content",
                "digest": expected_digest,
                "location": version.content_ref,
                "media_type": "application/json",
            }
        ]
        blob = data_dir / "blobs" / f"{expected_digest}.json"
        assert blob.read_text(encoding="utf-8") == canonical
        assert not hasattr(gate.instances, "content")
        for mutable in (
            "financial-review",
            "instruction/financial-review",
            "sp://instruction/financial-review",
            "sp://instruction/financial-review@v1",
        ):
            response = httpx.get(
                f"{server.url}/instances/content",
                params={"version": mutable},
                headers=bearer_header(gate),
            )
            assert response.status_code == 404

        with sqlite3.connect(data_dir / "gate.db") as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM manifests WHERE role='resolution'"
            ).fetchone()[0] == resolutions_before
            assert connection.execute(
                "SELECT birth_manifest, current_manifest, scope_id FROM instances "
                "WHERE kind='instruction' AND name='financial-review'"
            ).fetchone() == (version.id, version.id, sp.ROOT)

        blob.write_text('{"currency":"EUR"}', encoding="utf-8")
        with pytest.raises(AuthorizationRefused, match="digest mismatch"):
            handle.content()
        blob.unlink()
        with pytest.raises(AuthorizationRefused, match="not retained"):
            handle.content()
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)


def test_content_birth_shape_and_decision_apply_are_typed(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "content-birth-shape"
    bootstrap = init_gate(data_dir, operator="maya")
    server = gate_server.mount(data_dir)
    world = sp.connect(server.url)
    try:
        gate = world.login(bootstrap.credential)
        gate.register_kind(
            KindManifest(kind="instruction", family="document-payload")
        )
        gate.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)

        with pytest.raises(TypeError, match="exactly one"):
            gate.instances.create(
                kind="instruction",
                name="missing-shape",
                reason="missing birth shape",
                scope=sp.ROOT,
            )
        with pytest.raises(TypeError, match="exactly one"):
            gate.instances.create(
                kind="instruction",
                name="mixed-shape",
                using="demo-qa",
                content={"rule": "review"},
                reason="mixed birth shape",
                scope=sp.ROOT,
            )
        with pytest.raises(TypeError, match="only valid with using"):
            gate.instances.create(
                kind="instruction",
                name="content-values",
                values={"threshold": 1000},
                content={"rule": "review"},
                reason="values do not configure static content",
                scope=sp.ROOT,
            )
        with pytest.raises(Conflict, match="content birth requires 'document-payload'"):
            gate.instances.create(
                kind="knowledge-base",
                name="wrong-family",
                content={"rule": "review"},
                reason="wrong family",
                scope=sp.ROOT,
            )

        decision = gate.instances.propose(
            kind="instruction",
            name="proposed-review",
            content={"rule": "two reviewers"},
            reason="ask the operator to approve the instruction",
            scope=sp.ROOT,
        )
        assert isinstance(decision.proposal, sp.InstanceCreationProposal)
        assert decision.proposal.resolution is None
        assert decision.proposal.content_ref is not None
        assert decision.to_manifest == decision.proposal.target_manifest

        applied = gate.decide(
            decision,
            option="create",
            reason="approve the exact content-backed target",
        )
        assert applied.id == decision.to_manifest
        assert gate.instances.select("instruction/proposed-review@v1").content() == {
            "rule": "two reviewers"
        }

        agent_actor = gate.actors.add(
            name="noam",
            kind="agent",
            role="agent",
            reason="propose content-backed births",
        )
        agent = world.login(agent_actor.credential)
        with pytest.raises(sp.ApprovalRequired) as parked:
            agent.instances.create(
                kind="instruction",
                name="agent-review",
                content={"rule": "escalate exceptions"},
                reason="suggest an instruction",
                scope=sp.ROOT,
            )
        pending = parked.value.decision
        assert isinstance(pending.proposal, sp.InstanceCreationProposal)
        assert pending.proposal.resolution is None
        assert pending.proposal.content_ref is not None
        parked_applied = gate.decide(
            pending,
            option="create",
            reason="approve the agent's exact target",
        )
        assert parked_applied.id == pending.to_manifest
        parked_handle = gate.instances.select("instruction/agent-review@v1")
        assert parked_handle.instance.birth_manifest == parked_applied.id
        assert parked_handle.content() == {"rule": "escalate exceptions"}
    finally:
        world.close()
        server.terminate()
        server.wait(timeout=10)
