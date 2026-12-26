from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from hypergraph import Graph, node
from hypster import HP

from sp import ROOT, GateRefusal, init_gate
from sp.authz import (
    AuthorizationAction,
    AuthorizationRequest,
    AuthorizationResource,
    AuthorizationResponse,
    AuthorizationSubject,
)
from sp.api import RegisteredRunnable
from sp.identity import fingerprint_effective_configuration
from sp.records import (
    InstanceWritePin,
    Manifest,
    MaterialReference,
    ProvenanceEdge,
    ResolutionDraft,
    Runnable,
)
from sp.store import GateStore


def _tables(database: Path) -> set[str]:
    with sqlite3.connect(database) as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }


def _write_legacy_core_content(root: Path, content: dict[str, Any]) -> str:
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    directory = root / "blobs" / digest
    directory.mkdir(parents=True)
    (directory / "instance.json").write_text(encoded)
    return f"blobs/{digest}"


def _write_legacy_kb_content(
    root: Path,
    *,
    instance: str,
    version_id: str,
    version: int,
    parent: str,
    content: dict[str, Any],
) -> str:
    instance_digest = hashlib.sha256(instance.encode()).hexdigest()
    token = version_id.rsplit("/", 1)[-1]
    reference = f"instances/{instance_digest}/versions/{version:04d}-{token}"
    directory = root / reference
    directory.mkdir(parents=True)
    (directory / "instance.json").write_text(
        json.dumps(
            {
                "instance": instance,
                "kind": "knowledge-base",
                "version": version,
                "parent": parent,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    (directory / "content.json").write_text(
        json.dumps(content, sort_keys=True, separators=(",", ":"))
    )
    return reference


def _write_legacy_world(root: Path) -> dict[str, str]:
    root.mkdir(exist_ok=True)
    (root / "blobs").mkdir()
    resolution_id = "sp://resolution/legacy-resolution"
    golden_v1 = "sp://instance-version/legacy-goldens-v1"
    golden_v2 = "sp://instance-version/legacy-goldens-v2"
    kb_v1 = "sp://instance-version/legacy-kb-v1"
    kb_v2 = "sp://instance-version/legacy-kb-v2"
    historical_decision = "sp://decision/historical-golden"
    decision_id = "sp://decision/legacy-golden"
    existing_golden = {
        "id": "sp://golden/existing",
        "source_trace_id": "trace-existing",
        "question": "existing price?",
        "observed_answer": "unknown",
        "expected_answer": "50 USD/seat",
        "answer_resolution": resolution_id,
        "answer_content": [golden_v1],
        "proposing_actor": "sp://actor/noam",
        "admission_decision": historical_decision,
    }
    golden_v1_ref = _write_legacy_core_content(
        root,
        {"instance": "handbook-goldens", "kind": "test-set", "items": []},
    )
    golden_v2_ref = _write_legacy_core_content(
        root,
        {
            "instance": "handbook-goldens",
            "kind": "test-set",
            "items": [existing_golden],
        },
    )
    kb_v1_ref = _write_legacy_core_content(
        root,
        {"instance": "handbook-kb", "kind": "knowledge-base", "items": []},
    )
    retained_document = {
        "id": "sp://document/legacy",
        "filename": "legacy.pdf",
        "title": "Legacy runbook",
        "station": "Ops",
        "sha256": "a" * 64,
        "active": True,
        "pages": [
            {
                "page_number": 1,
                "text": "Retained legacy handbook content.",
            }
        ],
    }
    kb_v2_ref = _write_legacy_kb_content(
        root,
        instance="handbook-kb",
        version_id=kb_v2,
        version=2,
        parent=kb_v1,
        content={"documents": [retained_document]},
    )
    golden = {
        "id": "sp://golden/legacy",
        "source_trace_id": "trace-1",
        "question": "price?",
        "observed_answer": "unknown",
        "expected_answer": "75 USD/seat",
        "answer_resolution": resolution_id,
        "answer_content": [golden_v2],
        "proposing_actor": "sp://actor/noam",
        "admission_decision": decision_id,
    }
    golden_digest = hashlib.sha256(
        json.dumps(golden, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    resolution = {
        "runnable": "handbook-agent",
        "submitted": {},
        "chosen": {},
        "defaulted": {"index": "default"},
        "branches": [],
        "parameters": [
            {
                "path": "index",
                "kind": "text",
                "default": "default",
                "selected": "default",
                "source": "defaulted",
                "options": None,
                "metadata": None,
            }
        ],
    }
    with sqlite3.connect(root / "gate.db") as connection:
        connection.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE scopes (id TEXT PRIMARY KEY, display_path TEXT, parent_id TEXT);
            CREATE TABLE act_policies (act TEXT, scope_id TEXT, human_hand INTEGER,
              version TEXT, PRIMARY KEY(act, scope_id));
            CREATE TABLE actors (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE,
              name TEXT UNIQUE, kind TEXT, role TEXT, sponsor TEXT, expires_at TEXT,
              revoked_at TEXT, created_at TEXT);
            CREATE TABLE actor_aliases (actor_id TEXT, system TEXT, alias TEXT,
              PRIMARY KEY(actor_id, system));
            CREATE TABLE actor_keys (token_hash TEXT PRIMARY KEY, actor_id TEXT);
            CREATE TABLE grants (actor_id TEXT, act TEXT, scope_id TEXT, effect TEXT,
              PRIMARY KEY(actor_id, act, scope_id, effect));
            CREATE TABLE runnables (name TEXT PRIMARY KEY, space_ref TEXT, input_signature TEXT,
              registered_by TEXT, registered_by_kind TEXT, created_at TEXT);
            CREATE TABLE resolutions (id TEXT PRIMARY KEY, content TEXT, minted_by TEXT,
              minted_by_kind TEXT, created_at TEXT);
            CREATE TABLE instances (name TEXT PRIMARY KEY, kind TEXT, birth_resolution TEXT,
              current_version TEXT, created_at TEXT);
            CREATE TABLE instance_versions (id TEXT PRIMARY KEY, instance_name TEXT, version INTEGER,
              birth_resolution TEXT, parent TEXT, by_actor TEXT, by_kind TEXT, reason TEXT,
              authorized_by TEXT, content_ref TEXT, created_at TEXT);
            CREATE TABLE decisions (id TEXT PRIMARY KEY, act TEXT, subject TEXT, proposal TEXT,
              status TEXT, proposed_by TEXT,
              proposed_by_kind TEXT, reason TEXT, resolution TEXT, resolved_by TEXT,
              resolved_by_kind TEXT, resolved_reason TEXT, application TEXT,
              created_at TEXT, resolved_at TEXT);
            CREATE TABLE uploads (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE,
              instance_name TEXT, filename TEXT, title TEXT, station TEXT, sha256 TEXT,
              status TEXT, resolution_id TEXT, trace_id TEXT, decision_id TEXT,
              applied_version TEXT, prepared_ref TEXT, by_actor TEXT, by_kind TEXT,
              created_at TEXT);
            CREATE TABLE kb_indexes (instance_name TEXT, name TEXT, prepared_id TEXT,
              resolution_id TEXT, instance_version TEXT, vector_count INTEGER,
              dimensions INTEGER, storage_ref TEXT, by_actor TEXT, by_kind TEXT,
              reason TEXT, trace_id TEXT, created_at TEXT, PRIMARY KEY(instance_name, name));
            """
        )
        connection.executemany(
            "INSERT INTO actors (id,name,kind,role,created_at) VALUES (?,?,?,?,?)",
            [
                ("sp://actor/maya", "maya", "human", "operator", "t0"),
                ("sp://actor/dan", "dan", "human", "expert", "t0"),
                ("sp://actor/noam", "noam", "agent", "agent", "t0"),
            ],
        )
        connection.execute("INSERT INTO scopes VALUES ('sp://scope/root', '/', NULL)")
        connection.execute("INSERT INTO meta VALUES ('initialized','t0')")
        connection.execute(
            "INSERT INTO resolutions VALUES (?,?,?,?,?)",
            (resolution_id, json.dumps(resolution), "sp://actor/maya", "human", "t0"),
        )
        connection.executemany(
            "INSERT INTO instances VALUES (?,?,?,?,?)",
            [
                (
                    "handbook-goldens",
                    "test-set",
                    resolution_id,
                    golden_v2,
                    "t0",
                ),
                (
                    "handbook-kb",
                    "knowledge-base",
                    resolution_id,
                    kb_v2,
                    "t0",
                ),
            ],
        )
        connection.executemany(
            "INSERT INTO instance_versions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    golden_v1,
                    "handbook-goldens",
                    1,
                    resolution_id,
                    None,
                    "sp://actor/dan",
                    "human",
                    "birth goldens",
                    None,
                    golden_v1_ref,
                    "t0",
                ),
                (
                    golden_v2,
                    "handbook-goldens",
                    2,
                    resolution_id,
                    golden_v1,
                    "sp://actor/dan",
                    "human",
                    "admit existing golden",
                    historical_decision,
                    golden_v2_ref,
                    "t1",
                ),
                (
                    kb_v1,
                    "handbook-kb",
                    1,
                    resolution_id,
                    None,
                    "sp://actor/dan",
                    "human",
                    "birth kb",
                    None,
                    kb_v1_ref,
                    "t0",
                ),
                (
                    kb_v2,
                    "handbook-kb",
                    2,
                    resolution_id,
                    kb_v1,
                    "sp://actor/dan",
                    "human",
                    "ingest retained runbook",
                    None,
                    kb_v2_ref,
                    "t1",
                ),
            ],
        )
        proposal = {
            "instance": "handbook-goldens",
            "golden": golden,
            "current_instance_version": golden_v2,
            "proposed_content_digest": golden_digest,
        }
        connection.executemany(
            "INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    historical_decision,
                    "test-sets.admit-golden",
                    "handbook-goldens",
                    "{}",
                    "resolved",
                    "sp://actor/noam",
                    "agent",
                    "historical admission",
                    '{"option":"admit"}',
                    "sp://actor/dan",
                    "human",
                    "accepted historically",
                    "{}",
                    "t1",
                    "t1",
                ),
                (
                    decision_id,
                    "test-sets.admit-golden",
                    "handbook-goldens",
                    json.dumps(proposal),
                    "pending",
                    "sp://actor/noam",
                    "agent",
                    "admit",
                    None,
                    None,
                    None,
                    None,
                    None,
                    "t2",
                    None,
                ),
            ],
        )
        connection.execute(
            "INSERT INTO uploads VALUES (1,'sp://upload/u','handbook-kb','x.pdf','x','Ops',"
            "'abc','applied',?,'trace',NULL,?,'uploads/u','sp://actor/dan','human','t1')",
            (resolution_id, kb_v2),
        )
        connection.execute(
            "INSERT INTO kb_indexes VALUES ('handbook-kb','default','prepared',?,?,0,2,"
            "'index.json','sp://actor/dan','human','index','trace','t1')",
            (resolution_id, kb_v2),
        )
    return {
        "resolution": resolution_id,
        "golden_v1": golden_v1,
        "golden_v2": golden_v2,
        "kb_v1": kb_v1,
        "kb_v2": kb_v2,
        "historical_decision": historical_decision,
        "pending_decision": decision_id,
    }


def test_k1_one_content_addressed_manifest_table_and_uniform_resolver(
    tmp_path: Path,
) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    assert "manifests" in _tables(tmp_path / "gate.db")
    assert "resolutions" not in _tables(tmp_path / "gate.db")
    assert "instance_versions" not in _tables(tmp_path / "gate.db")

    first = store.mint_manifest(
        subject="demo-qa",
        role="resolution",
        state={"parameters": [{"path": "top_k", "selected": 2}]},
        materials=[],
        provenance=[],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    repeated = store.mint_manifest(
        subject="demo-qa",
        role="resolution",
        state={"parameters": [{"path": "top_k", "selected": 2}]},
        materials=[],
        provenance=[],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    assert first.id == repeated.id
    assert store.resolve(first.id) == first
    assert (
        first.id
        == "sp://manifest/"
        + hashlib.sha256(first.canonical_json().encode("utf-8")).hexdigest()
    )


def test_manifest_audit_accessors_refuse_missing_role_state() -> None:
    manifest = Manifest.from_wire(
        {
            "id": "sp://manifest/" + "a" * 64,
            "subject": "subject",
            "role": "instance-version",
            "state": {"version": 1},
            "principal": "sp://actor/maya",
            "created_at": "t0",
        }
    ).as_instance_version()
    with pytest.raises(KeyError, match="by_kind"):
        _ = manifest.by_kind
    with pytest.raises(KeyError, match="reason"):
        _ = manifest.reason


def test_k2_legacy_world_refuses_without_mutation(tmp_path: Path) -> None:
    _write_legacy_world(tmp_path)
    database = tmp_path / "gate.db"
    original_tables = _tables(database)
    original_bytes = database.read_bytes()

    with pytest.raises(
        RuntimeError, match=r"incompatible store schema.*schema version is missing"
    ):
        GateStore(tmp_path)

    assert _tables(database) == original_tables
    assert database.read_bytes() == original_bytes


def test_k4_exact_transition_stale_refuses_without_mutation(tmp_path: Path) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    expert = store.register_actor(
        bootstrap.actor, name="dan", kind="human", role="expert", reason="spine cast"
    ).actor
    start = store.mint_manifest(
        subject="handbook-goldens",
        role="instance-version",
        state={"version": 1, "goldens": []},
        materials=[],
        provenance=[],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    store.create_instance_registry(
        name="handbook-goldens", kind="test-set", birth=start, current=start
    )
    target_a = store.mint_manifest(
        subject="handbook-goldens",
        role="instance-version",
        state={"version": 2, "goldens": [{"id": "a"}]},
        materials=[],
        provenance=[ProvenanceEdge(relation="parent", target=start.id)],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    target_b = store.mint_manifest(
        subject="handbook-goldens",
        role="instance-version",
        state={"version": 2, "goldens": [{"id": "b"}]},
        materials=[],
        provenance=[ProvenanceEdge(relation="parent", target=start.id)],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    first = store.propose_transition(
        expert,
        act="test-sets.retire-golden",
        subject="handbook-goldens",
        proposal={
            "current_instance_version": start.id,
            "proposed_content_digest": target_a.body_digest,
        },
        from_manifest=start.id,
        to_manifest=target_a.id,
        reason="retire a",
    )
    second = store.propose_transition(
        expert,
        act="test-sets.retire-golden",
        subject="handbook-goldens",
        proposal={
            "current_instance_version": start.id,
            "proposed_content_digest": target_b.body_digest,
        },
        from_manifest=start.id,
        to_manifest=target_b.id,
        reason="retire b",
    )
    selection = InstanceWritePin(
        kind="test-set", name="handbook-goldens", version=start.id
    )
    store.apply_decision(
        expert, decision_id=first.id, option="retire", selection=selection
    )
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        rows_before = connection.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
    with pytest.raises(GateRefusal, match="stale"):
        store.apply_decision(
            expert, decision_id=second.id, option="retire", selection=selection
        )
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
            == rows_before
        )
    assert store.get_instance("handbook-goldens").current_manifest == target_a.id
    assert store.get_decision(second.id).status == "pending"


def test_k5_deployment_is_folded_from_applied_decisions(tmp_path: Path) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    releases = [
        store.mint_manifest(
            subject=f"release-{name}",
            role="release",
            state={"name": name},
            materials=[MaterialReference(name="config", digest=name * 64)],
            provenance=[],
            principal=bootstrap.actor.id,
            authorization_decision=None,
            policy_version=None,
        )
        for name in ("a", "b")
    ]
    transition = store.propose_transition(
        bootstrap.actor,
        act="deployments.set-live",
        subject="demo-prod",
        proposal={},
        from_manifest=None,
        to_manifest=releases[0].id,
        reason="ship a",
    )
    store.apply_decision(
        bootstrap.actor, decision_id=transition.id, option="set-live",
    )
    assert store.resolve("demo-prod") == releases[0]
    assert "deployments" not in _tables(tmp_path / "gate.db")


def test_k4_multi_option_transition_selects_only_a_prebound_target(
    tmp_path: Path,
) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    expert = store.register_actor(
        bootstrap.actor,
        name="dan-options",
        kind="human",
        role="expert",
        reason="spine cast",
    ).actor
    start = store.mint_manifest(
        subject="kb",
        role="instance-version",
        state={"version": 1},
        materials=[],
        provenance=[],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    store.create_instance_registry(
        name="kb", kind="knowledge-base", birth=start, current=start
    )
    targets = {
        option: store.mint_manifest(
            subject="kb",
            role="instance-version",
            state={"version": 2, "option": option},
            materials=[],
            provenance=[ProvenanceEdge(relation="parent", target=start.id)],
            principal=bootstrap.actor.id,
            authorization_decision=None,
            policy_version=None,
        ).id
        for option in ("replace", "keep-both", "archive-old")
    }
    decision = store.propose_option_transition(
        expert,
        act="instances.upload",
        subject="kb",
        proposal={"options": list(targets)},
        from_manifest=start.id,
        option_targets=targets,
        reason="choose",
    )
    assert decision.to_manifest is None
    assert decision.option_targets == targets
    applied = store.apply_decision(
        expert,
        decision_id=decision.id,
        option="keep-both",
        selection=InstanceWritePin(kind="knowledge-base", name="kb", version=start.id),
    )
    assert applied.id == targets["keep-both"]
    assert store.get_instance("kb").current_manifest == targets["keep-both"]


def test_k8_actor_is_pathless_and_registration_is_a_host_receipt(
    tmp_path: Path,
) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    receipt = store.register_actor(
        bootstrap.actor, name="dan", kind="human", role="expert", reason="spine cast"
    )
    # The store issues the raw key exactly once and writes NO key file;
    # the Actor record itself stays pathless and keyless.
    assert receipt.key.startswith("sp_ak_")
    assert not (tmp_path / "keys").exists()
    assert "key" not in receipt.actor.model_dump(mode="json")
    assert "key_path" not in receipt.actor.model_dump(mode="json")
    assert "key_path" not in store.list_actors()[1].model_dump(mode="json")


def test_k9_authzen_models_serialize_the_standard_shape() -> None:
    request = AuthorizationRequest(
        subject=AuthorizationSubject(
            type="actor", id="sp://actor/dan", properties={"role": "expert"}
        ),
        action=AuthorizationAction(name="test-sets.retire-golden"),
        resource=AuthorizationResource(type="instance", id="handbook-goldens"),
    )
    assert request.model_dump(mode="json", exclude_none=True) == {
        "subject": {
            "type": "actor",
            "id": "sp://actor/dan",
            "properties": {"role": "expert"},
        },
        "action": {"name": "test-sets.retire-golden"},
        "resource": {"type": "instance", "id": "handbook-goldens"},
    }
    response = AuthorizationResponse(
        decision=True,
        context={
            "authorization_decision_id": "authz-1",
            "policy_version": "1",
        },
    )
    assert json.loads(response.model_dump_json())["decision"] is True


def test_k9_resolution_mint_is_authorized_and_retains_the_pdp_receipt(
    tmp_path: Path,
) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    store.register_runnable(
        bootstrap.actor,
        scope=ROOT,
        name="demo-qa",
        space_ref="tests:demo_qa_space",
        input_signature={"query": "str"},
    )
    draft = ResolutionDraft(
        runnable="demo-qa",
        code_digest="1" * 64,
        configured_behavior_digest="2" * 64,
        effective_fingerprint=fingerprint_effective_configuration("2" * 64, []),
        submitted={},
        chosen={},
        defaulted={},
        branches=[],
        parameters=[],
    )
    manifest = store.mint_resolution(bootstrap.actor, draft)
    assert manifest.principal == bootstrap.actor.id
    assert manifest.authorization_decision is not None
    assert manifest.policy_version == "1"

    with pytest.raises(ValueError, match="effective fingerprint"):
        store.mint_resolution(
            bootstrap.actor,
            draft.model_copy(update={"effective_fingerprint": "0" * 64}),
        )

    class DenyPDP:
        def __init__(self) -> None:
            self.requests: list[AuthorizationRequest] = []

        def evaluate(self, request: AuthorizationRequest) -> AuthorizationResponse:
            self.requests.append(request)
            return AuthorizationResponse(
                decision=False,
                context={
                    "authorization_decision_id": "deny-resolution-mint",
                    "policy_version": "deny-v1",
                    "unauthorized_effect": "refuse",
                },
            )

    deny = DenyPDP()
    denied_store = GateStore(tmp_path, pdp=deny)
    with pytest.raises(GateRefusal, match="resolutions.mint"):
        denied_store.mint_resolution(bootstrap.actor, draft)
    assert deny.requests[0].action.name == "resolutions.mint"
    assert deny.requests[0].resource.id == "sp://scope/root"
    assert deny.requests[0].resource.properties == {
        "subject": "demo-qa",
        "subject_type": "runnable",
    }


def test_k9_injected_pdp_controls_authorization_and_receipts_are_retained(
    tmp_path: Path,
) -> None:
    bootstrap = init_gate(tmp_path, operator="maya")

    class SpyPDP:
        def __init__(self) -> None:
            self.requests: list[AuthorizationRequest] = []

        def evaluate(self, request: AuthorizationRequest) -> AuthorizationResponse:
            self.requests.append(request)
            return AuthorizationResponse(
                decision=True,
                context={
                    "authorization_decision_id": f"spy-{len(self.requests)}",
                    "policy_version": "spy-v1",
                },
            )

    spy = SpyPDP()
    store = GateStore(tmp_path, pdp=spy)
    receipt = store.register_actor(
        bootstrap.actor, name="agent", kind="agent", role="agent", reason="spine cast"
    )
    store.register_runnable(
        receipt.actor,
        scope=ROOT,
        name="spy-runnable",
        space_ref="tests:spy",
        input_signature={},
    )
    resolution = store.mint_resolution(
        receipt.actor,
        ResolutionDraft(
            runnable="spy-runnable",
            code_digest="3" * 64,
            configured_behavior_digest="4" * 64,
            effective_fingerprint=fingerprint_effective_configuration("4" * 64, []),
            submitted={},
            chosen={},
            defaulted={},
            branches=[],
            parameters=[],
        ),
    )
    assert resolution.authorization_decision == "spy-3"
    assert resolution.policy_version == "spy-v1"
    assert spy.requests[2].action.name == "resolutions.mint"
    start = store.mint_manifest(
        subject="subject",
        role="instance-version",
        state={"version": 1},
        materials=[],
        provenance=[],
        principal=receipt.actor.id,
        authorization_decision="spy-manifest",
        policy_version="spy-v1",
    )
    store.create_instance_registry(
        name="subject", kind="test-set", birth=start, current=start
    )
    target = store.mint_manifest(
        subject="subject",
        role="instance-version",
        state={"version": 2},
        materials=[],
        provenance=[ProvenanceEdge(relation="parent", target=start.id)],
        principal=receipt.actor.id,
        authorization_decision="spy-manifest",
        policy_version="spy-v1",
    )
    decision = store.propose_transition(
        receipt.actor,
        act="test-sets.retire-golden",
        subject="subject",
        proposal={},
        from_manifest=start.id,
        to_manifest=target.id,
        reason="test",
    )
    applied = store.apply_decision(
        receipt.actor,
        decision_id=decision.id,
        option="retire",
        selection=InstanceWritePin(kind="test-set", name="subject", version=start.id),
    )
    retained = store.get_decision(decision.id)
    assert applied.id == target.id
    assert retained.proposal_authorization_decision == "spy-4"
    assert retained.proposal_policy_version == "spy-v1"
    assert retained.resolution_authorization_decision == "spy-5"
    assert retained.resolution_policy_version == "spy-v1"
    assert spy.requests[3].model_dump(mode="json", exclude_none=True) == {
        "subject": {
            "type": "actor",
            "id": receipt.actor.id,
            "properties": {"kind": "agent", "role": "agent"},
        },
        "action": {"name": "test-sets.retire-golden"},
        "resource": {
            "type": "scope",
            "id": "sp://scope/root",
            "properties": {"subject": "subject", "subject_type": "transition"},
        },
    }


def test_k7_capture_invokes_only_the_host_executor(tmp_path: Path) -> None:
    from sp.local import InMemoryBridge

    bootstrap = init_gate(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    store.register_runnable(
        bootstrap.actor,
        scope=ROOT,
        name="captured",
        space_ref="tests:test_space",
        input_signature={"query": "str"},
    )

    @node(output_name="answer")
    def answer(query: str) -> str:
        return query.upper()

    def test_space(hp: HP) -> Graph:
        del hp
        return Graph([answer], name="captured")

    bridge = InMemoryBridge(project_name="k7-capture")

    class HostWorld:
        pass

    host_world = HostWorld()
    host_world.bridge = bridge

    class HostGate:
        _world = host_world

        def _mint_resolution(
            self,
            draft: dict[str, Any],
            *,
            scope: str | None = None,
            folded_layers: list[str] | None = None,
        ) -> Manifest:
            assert scope is None and folded_layers is None
            return store.mint_resolution(
                bootstrap.actor, ResolutionDraft.model_validate(draft)
            )

    runnable = RegisteredRunnable(
        session=HostGate(),  # type: ignore[arg-type]
        record=Runnable(
            name="captured",
            space_ref="tests:test_space",
            input_signature={"query": "str"},
            registered_by=bootstrap.actor.id,
            registered_by_kind="human",
            created_at="t0",
        ),
        space=test_space,
    )
    configured = runnable.configure()
    executed: list[dict[str, Any]] = []
    with configured.capture(inputs={"query": "price"}, reason="k7 witness") as run:
        # The HOST executes; sp only brackets. A silent engine stands in as
        # plain host code — sp never touches the runtime.
        executed.append(run.inputs)
        run.complete({"answer": run.inputs["query"].upper()})

    assert executed == [{"query": "price"}]
    assert run.result == {"answer": "PRICE"}
    assert run.resolution == configured.resolution.id
    [trace] = bridge.traces(configured.resolution.id)
    assert trace.trace_id == run.trace_id
    assert [span.name for span in trace.spans] == ["captured.run", "captured.result"]
    root, result_span = trace.spans
    assert root.parent_id is None
    assert result_span.parent_id == root.id
    assert root.attributes["sp.resolution"] == run.resolution
    assert root.attributes["sp.reason"] == "k7 witness"
    assert "sp.content" not in root.attributes
    assert result_span.attributes["output.mime_type"] == "application/json"
    assert json.loads(result_span.attributes["output.value"]) == run.result
