from __future__ import annotations

import copy
import inspect
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from projects.handbook_demo import handbook_agent_space
from sp import ROOT, AuthorizationRefused, Conflict, PhoenixBridge
from sp.local import bearer_header, raw_api_key
from sp.records import Manifest, MaterialReference, utc_now
from sp.store import GateRefusal, GateStore, initialize

from tests.test_slice4 import (
    World,
    _prepare_handbook_world,
    golden_handbook_world,
    memory_golden_handbook_world,
    memory_world,
    phoenix_world,
    world,
)
from tests.test_slice5 import (
    TARGET_VALUES,
    _ask_live,
    _evaluated_release,
    _mint_release_resolution,
)

__all__ = [
    "golden_handbook_world",
    "memory_golden_handbook_world",
    "memory_world",
    "phoenix_world",
    "world",
]


def _policy_rows(data_dir: Path, act: str) -> list[tuple[str, ...]]:
    with sqlite3.connect(data_dir / "gate.db") as connection:
        return connection.execute(
            "SELECT act, scope_id, human_hand, version FROM act_policies WHERE act=? ORDER BY act",
            (act,),
        ).fetchall()


def test_reconstructing_store_refuses_instead_of_runtime_repairing_act_policies(
    tmp_path: Path,
) -> None:
    initialize(tmp_path, operator="maya")
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute(
            "DELETE FROM act_policies WHERE act IN (?, ?)",
            ("releases.seal", "deployments.propose-live"),
        )
        connection.execute(
            "UPDATE act_policies SET version='local-override' WHERE act='instances.create'"
        )
        connection.commit()
    existing = _policy_rows(tmp_path, "instances.create")

    with pytest.raises(RuntimeError, match="native action policies are missing"):
        GateStore(tmp_path)

    assert _policy_rows(tmp_path, "releases.seal") == []
    assert _policy_rows(tmp_path, "deployments.propose-live") == []
    assert _policy_rows(tmp_path, "instances.create") == existing


def test_seal_refuses_missing_exact_resolution_without_minting(
    memory_world: World,
) -> None:
    world = memory_world
    _prepare_handbook_world(world)
    runnable = world.operator.runnable("handbook-agent", space=handbook_agent_space)
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        before = connection.execute(
            "SELECT COUNT(*) FROM manifests WHERE role='resolution'"
        ).fetchone()[0]

    with pytest.raises(AuthorizationRefused, match="exact resolution|already minted|not found"):
        runnable.seal(
            profile="demo-workspace",
            values=TARGET_VALUES,
            reason="must not mint a missing resolution",
        )

    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        after = connection.execute(
            "SELECT COUNT(*) FROM manifests WHERE role='resolution'"
        ).fetchone()[0]
    assert after == before


def _install_release(
    world: World,
    base: Manifest,
    *,
    deployment: str,
    state: dict[str, Any] | None = None,
    materials: list[MaterialReference] | None = None,
) -> Manifest:
    store = GateStore(world.data_dir)
    operator = store.actor_for_token(raw_api_key(world.operator))
    assert operator is not None
    attacked = store.mint_manifest(
        subject=base.subject,
        role="release",
        state=state or copy.deepcopy(base.state),
        materials=materials or list(base.materials),
        provenance=base.provenance,
        principal=operator.id,
        authorization_decision=base.authorization_decision,
        policy_version=base.policy_version,
    )
    decision = store.propose_transition(
        operator,
        act="deployments.set-live",
        subject=deployment,
        proposal={
            "current_release": None,
            "proposed_release": attacked.id,
            "evidence": [],
        },
        from_manifest=None,
        to_manifest=attacked.id,
        reason="install attacked release for preflight validation",
    )
    store.apply_decision(
        operator, decision_id=decision.id, option="set-live",
        reason="install attacked release",
    )
    return attacked


@pytest.mark.acceptance
def test_live_preflight_refuses_missing_empty_and_unrelated_profile_pins(
    world: World,
) -> None:
    runnable, release, _evaluation = _evaluated_release(world)
    assert release.state["profile"] == "demo-workspace"
    unrelated = world.expert.instances.create(scope=ROOT,
        kind="product-variant",
        name="other-profile",
        using="handbook-agent",
        values={"use_citations": False},
        uses={"kb": world.expert.instances.select("knowledge-base/handbook-kb")},
        reason="create an unrelated product profile",
    )
    knowledge_base, profile = release.state["content"]
    attacks = {
        "empty-content": [],
        "missing-profile": [knowledge_base],
        "unrelated-profile": [knowledge_base, unrelated.id],
        "wrong-profile-kind": [knowledge_base, knowledge_base],
        "wrong-kb-kind": [profile, profile],
    }
    for deployment, content in attacks.items():
        state = copy.deepcopy(release.state)
        state["content"] = content
        _install_release(world, release, deployment=deployment, state=state)

        with pytest.raises(
            Conflict, match="content|profile|knowledge base|instance version"
        ):
            _ask_live(world, runnable, deployment=deployment)


@pytest.mark.parametrize("shape", ["duplicate", "reversed"])
@pytest.mark.acceptance
def test_live_preflight_requires_exact_ordered_unique_release_materials(
    world: World, shape: str
) -> None:
    runnable, release, _evaluation = _evaluated_release(world)
    materials = list(release.materials)
    attacked_materials = (
        [*materials, materials[0]]
        if shape == "duplicate"
        else list(reversed(materials))
    )
    deployment = f"materials-{shape}"
    _install_release(
        world,
        release,
        deployment=deployment,
        materials=attacked_materials,
    )

    with pytest.raises(Conflict, match="materials|exact composition"):
        _ask_live(world, runnable, deployment=deployment)


def test_successful_seal_requires_an_existing_exact_resolution(
    memory_world: World,
) -> None:
    world = memory_world
    _prepare_handbook_world(world)
    runnable = world.operator.runnable("handbook-agent", space=handbook_agent_space)
    exact = _mint_release_resolution(
        world,
        runnable,
        profile="demo-workspace",
        values=TARGET_VALUES,
    )

    release = runnable.seal(
        profile="demo-workspace",
        values=TARGET_VALUES,
        reason="seal only the pre-existing exact resolution",
    )

    assert release.state["resolution"] == exact.id


def test_live_fold_refuses_retained_non_binding_deployment_row(tmp_path: Path) -> None:
    bootstrap = initialize(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    decision_id = "sp://decision/legacy-observation-poison"
    created_at = utc_now()
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute(
            "INSERT INTO decisions "
            "(id, act, subject, proposal, status, binding_status, proposed_by, "
            "proposed_by_kind, reason, resolution, resolved_by, resolved_by_kind, "
            "created_at, resolved_at) "
            "VALUES (?, 'deployments.set-live', 'poisoned-live', '{}', 'resolved', "
            "'observation', ?, 'human', 'legacy poison', '{}', ?, 'human', ?, ?)",
            (
                decision_id,
                bootstrap.actor.id,
                bootstrap.actor.id,
                created_at,
                created_at,
            ),
        )
        connection.commit()

    with pytest.raises(GateRefusal, match="exact|binding|transition"):
        store.resolve("poisoned-live")


def test_live_fold_refuses_inconsistent_application_receipt(tmp_path: Path) -> None:
    bootstrap = initialize(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    release = store.mint_manifest(
        subject="handbook-agent",
        role="release",
        state={"name": "receipt-check"},
        materials=[MaterialReference(name="config", digest="a" * 64)],
        provenance=[],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    transition = store.propose_transition(
        bootstrap.actor,
        act="deployments.set-live",
        subject="receipt-live",
        proposal={
            "current_release": None,
            "proposed_release": release.id,
            "evidence": ["trace-a"],
        },
        from_manifest=None,
        to_manifest=release.id,
        reason="ship a release before corrupting its receipt",
    )
    store.apply_decision(
        bootstrap.actor, decision_id=transition.id, option="set-live",
    )
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        connection.execute(
            "UPDATE decisions SET application=? WHERE id=?",
            (
                '{"applied_by":"forged","from_manifest":null,'
                '"to_manifest":"sp://manifest/forged"}',
                transition.id,
            ),
        )
        connection.commit()

    with pytest.raises(GateRefusal, match="application|receipt"):
        store.live("receipt-live")


@pytest.mark.parametrize("corruption", ["resolver", "authorization"])
def test_live_fold_requires_human_resolver_and_authorization_receipt(
    tmp_path: Path, corruption: str
) -> None:
    bootstrap = initialize(tmp_path, operator="maya")
    store = GateStore(tmp_path)
    release = store.mint_manifest(
        subject="handbook-agent",
        role="release",
        state={"name": corruption},
        materials=[MaterialReference(name="config", digest="b" * 64)],
        provenance=[],
        principal=bootstrap.actor.id,
        authorization_decision=None,
        policy_version=None,
    )
    transition = store.propose_transition(
        bootstrap.actor,
        act="deployments.set-live",
        subject=f"{corruption}-live",
        proposal={},
        from_manifest=None,
        to_manifest=release.id,
        reason="create one legitimate applied transition",
    )
    store.apply_decision(
        bootstrap.actor, decision_id=transition.id, option="set-live",
    )
    with sqlite3.connect(tmp_path / "gate.db") as connection:
        if corruption == "resolver":
            connection.execute(
                "UPDATE decisions SET resolved_by=NULL, resolved_by_kind=NULL, "
                "application=? WHERE id=?",
                (
                    '{"applied_by":null,"from_manifest":null,'
                    f'"to_manifest":"{release.id}"}}',
                    transition.id,
                ),
            )
        else:
            connection.execute(
                "UPDATE decisions SET resolution_authorization_decision=NULL "
                "WHERE id=?",
                (transition.id,),
            )
        connection.commit()

    with pytest.raises(GateRefusal, match="human|authorization|receipt"):
        store.live(f"{corruption}-live")


def test_live_http_distinguishes_absent_from_corrupt_fold(
    memory_world: World,
) -> None:
    world = memory_world
    headers = bearer_header(world.operator)
    absent = httpx.get(
        f"{world.process.url}/live",
        params={"name": "missing-live"},
        headers=headers,
    )
    assert absent.status_code == 404

    decision_id = "sp://decision/http-corrupt-live"
    created_at = utc_now()
    with sqlite3.connect(world.data_dir / "gate.db") as connection:
        connection.execute(
            "INSERT INTO decisions "
            "(id, act, subject, proposal, status, binding_status, proposed_by, "
            "proposed_by_kind, reason, resolution, resolved_by, resolved_by_kind, "
            "created_at, resolved_at) "
            "VALUES (?, 'deployments.set-live', 'corrupt-live', '{}', 'resolved', "
            "'observation', ?, 'human', 'corrupt fold', '{}', ?, 'human', ?, ?)",
            (
                decision_id,
                world.operator.list_actors()[0].id,
                world.operator.list_actors()[0].id,
                created_at,
                created_at,
            ),
        )
        connection.commit()

    corrupt = httpx.get(
        f"{world.process.url}/live",
        params={"name": "corrupt-live"},
        headers=headers,
    )
    assert corrupt.status_code == 409


def test_k8_find_traces_returns_every_complete_discovered_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace_ids = [f"{index:032x}" for index in range(30)]
    spans_by_trace = {
        trace_id: [
            {
                "context": {
                    "trace_id": trace_id,
                    "span_id": f"{span_index + 1:016x}",
                },
                "name": f"handbook-agent.span-{span_index}",
                "parent_id": None if span_index == 0 else f"{1:016x}",
                "attributes": {"output.value": "Service credit"},
            }
            for span_index in range(4)
        ]
        for trace_id in trace_ids
    }

    class FakeSpans:
        def __init__(self) -> None:
            self.calls: list[tuple[list[str], int]] = []

        def get_spans(
            self,
            *,
            project_identifier: str,
            trace_ids: list[str],
            limit: int,
        ) -> list[dict[str, Any]]:
            assert project_identifier == "complete-query"
            self.calls.append((trace_ids, limit))
            return [
                span for trace_id in trace_ids for span in spans_by_trace[trace_id]
            ][:limit]

    fake_spans = FakeSpans()
    bridge = object.__new__(PhoenixBridge)
    bridge.project_name = "complete-query"
    bridge._api_key = "test-api-key"
    bridge._client = type("FakeClient", (), {"spans": fake_spans})()
    monkeypatch.setattr(
        bridge,
        "_query_trace_ids",
        lambda _query, **_kwargs: set(trace_ids),
    )
    now = datetime.now(timezone.utc)

    traces = bridge.find_traces(
        text="Service credit",
        start=now - timedelta(minutes=1),
        end=now,
    )

    assert [trace.trace_id for trace in traces] == trace_ids
    assert all(len(trace.spans) == 4 for trace in traces)
    assert fake_spans.calls == [([trace_id], 100) for trace_id in trace_ids]


def test_w3_find_traces_absence_returns_in_under_500ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = object.__new__(PhoenixBridge)
    bridge.project_name = "immediate-absence"
    bridge._api_key = "test-api-key"
    monkeypatch.setattr(bridge, "_query_trace_ids", lambda *_args, **_kwargs: set())
    now = datetime.now(timezone.utc)

    started = time.monotonic()
    assert bridge.find_traces(
        text="absent", start=now - timedelta(seconds=1), end=now
    ) == []

    assert time.monotonic() - started < 0.5


def test_k8_query_helper_has_no_auth_bypass_flag() -> None:
    assert (
        "require_auth"
        not in inspect.signature(PhoenixBridge._query_trace_ids).parameters
    )


def test_walkthrough_refuses_live_answer_without_stable_handbook_fact() -> None:
    from scripts.walkthrough import _require_stable_fact

    _require_stable_fact("Use Service credit 5 USD/seat by EOD for a missed target.")
    with pytest.raises(RuntimeError, match="Service credit 5 USD/seat by EOD"):
        _require_stable_fact("The runbook gives no credit amount.")


def test_readme_phoenix_auth_examples_satisfy_validation_requirements() -> None:
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    exports = {
        name: value
        for line in readme.splitlines()
        if line.startswith("export ")
        for name, value in [line.removeprefix("export ").split("=", 1)]
    }
    secrets = (exports["PHOENIX_SECRET"], exports["PHOENIX_ADMIN_SECRET"])

    assert secrets[0] != secrets[1]
    for secret in secrets:
        assert len(secret) >= 32
        assert any(character.islower() for character in secret)
        assert any(character.isdigit() for character in secret)
    assert exports["PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD"] == "Admin-pass-1234!"
