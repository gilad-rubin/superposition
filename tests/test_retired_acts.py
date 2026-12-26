"""The six unused doors are gone, and a store an older gate wrote still opens."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

import sp
from projects.handbook_demo import demo_qa_space
from sp.gate import init_gate
from sp.local import InProcessGateServer, mutating_headers
from sp.records import (
    DecisionOptionSchema,
    DecisionSchema,
    Grant,
    GoldenAdmissionProposal,
    KindManifest,
    PromotionProposal,
)
from sp.store import GateStore, _actors, _base, _core, _instances

from tests.historical import (
    ROOT,
    insert_decision,
    record_tag_move,
    record_track_edge,
)
from tests.test_scopes_and_tags import ScopedWorld, scoped_world

__all__ = ["scoped_world"]

RETIRED_SPECS = (
    _actors.ActionSpec("layers.promote"),
    _actors.ActionSpec("tags.move"),
    _actors.ActionSpec("test-sets.admit-golden", expert="perform", agent="propose"),
    _actors.ActionSpec("verdicts.file", expert="perform"),
)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/verdicts"),
        ("GET", "/verdicts?trace_id=trace-1"),
        ("POST", "/test-sets/handbook-goldens/golden-proposals"),
        ("GET", "/evaluations/compare?baseline=a&candidate=b&metric=correctness"),
        ("POST", "/layers/promote"),
        ("POST", "/tags/move"),
        ("GET", "/scopes/impact?scope=sp://scope/root"),
    ],
)
def test_a_retired_door_is_not_served(
    scoped_world: ScopedWorld, method: str, path: str
) -> None:
    response = httpx.request(
        method,
        f"{scoped_world.process.url}{path}",
        headers=mutating_headers(scoped_world.maya),
        json={} if method == "POST" else None,
    )
    assert response.status_code in {404, 405}, response.text


def test_the_client_names_no_retired_call(scoped_world: ScopedWorld) -> None:
    maya = scoped_world.maya
    for owner, names in (
        (
            maya,
            (
                "file_verdict",
                "verdicts",
                "propose_golden",
                "compare_evaluations",
                "impact",
                "tags",
            ),
        ),
        (maya.layers, ("promote",)),
        (maya.edges, ("track",)),
        (
            sp,
            (
                "ComparisonRefusal",
                "EvaluationComparison",
                "ImpactReport",
                "ParameterChange",
                "Verdict",
            ),
        ),
    ):
        for name in names:
            assert not hasattr(owner, name), f"{owner!r} still has {name}"


def test_a_host_may_not_take_over_a_retired_act(scoped_world: ScopedWorld) -> None:
    """An older store holds grants for these names; a host act would inherit them."""
    for spec in RETIRED_SPECS:
        with pytest.raises(sp.SpError, match="never one of sp's"):
            scoped_world.maya.acts.ensure(name=spec.name, reason="take the name over")


def _older_kinds() -> tuple[KindManifest, ...]:
    older = {
        "layer": {
            "actions": ["layers.create", "layers.set", "layers.seed", "layers.promote"],
        },
        "test-set": {
            "family": "config-backed",
            "actions": ["instances.create", "test-sets.admit-golden"],
            "decision_schemas": [
                DecisionSchema(
                    act="test-sets.admit-golden",
                    options=[
                        DecisionOptionSchema(
                            name="admit",
                            label="Admit",
                            effect="add the curated case to the next version",
                        )
                    ],
                    source="authored",
                )
            ],
        },
    }
    return tuple(
        kind.model_copy(update=older.get(kind.kind, {}))
        for kind in _base.SEEDED_KIND_MANIFESTS
    )


@pytest.fixture
def older_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, sp.Credential]:
    """A store born with the acts, grants and kinds the last release seeded."""
    data_dir = tmp_path / "older"
    with monkeypatch.context() as older:
        specs = (*_actors.ACTION_SPECS, *RETIRED_SPECS)
        older.setattr(_core, "ACTION_SPECS", specs)
        older.setattr(
            _core,
            "ROLE_BUNDLES",
            {"operator": tuple((spec.name, "perform") for spec in specs)},
        )
        older.setattr(_instances, "SEEDED_KIND_MANIFESTS", _older_kinds())
        bootstrap = init_gate(data_dir, operator="maya")
        with GateStore(data_dir) as store:
            assert store.kind_manifest("test-set").family == "config-backed"
    with closing(sqlite3.connect(data_dir / "gate.db")) as connection:
        for table in ("act_policies", "grants"):
            acts = {row[0] for row in connection.execute(f"SELECT act FROM {table}")}
            assert {spec.name for spec in RETIRED_SPECS} <= acts, table
    return data_dir, bootstrap.credential


def test_a_store_with_every_retired_act_opens_reads_and_closes_its_work(
    older_gate: tuple[Path, sp.Credential], gate_server: InProcessGateServer
) -> None:
    data_dir, credential = older_gate
    process = gate_server.mount(data_dir)
    world = sp.connect(process.url)
    try:
        maya = world.login(credential)
        maya.runnables.register("demo-qa", space=demo_qa_space, scope=ROOT)
        desk = maya.scopes.create(parent=ROOT, path="desk", reason="a child scope")
        upper = maya.layers.create(
            name="base-config",
            scope=ROOT,
            space="demo-qa",
            overrides={"top_k": 3},
            reason="the upper layer",
        )
        lower = maya.layers.create(
            name="desk-config",
            scope=desk.id,
            space="demo-qa",
            overrides={"word_minimum_score": 0},
            reason="the lower layer",
        )
        cases = maya.instances.create(
            kind="test-set",
            name="goldens",
            using="demo-qa",
            scope=ROOT,
            reason="birth a test set",
        )
        promotion = {
            "kind": "layer",
            "space": "demo-qa",
            "field": "word_minimum_score",
            "value": 0,
            "lower": {
                "instance": "desk-config",
                "from_version": lower.id,
                "to_version": lower.id,
            },
            "upper": {
                "instance": "base-config",
                "from_version": upper.id,
                "to_version": upper.id,
            },
            "options": ["promote", "reject"],
        }
        admission = {
            "instance": "goldens",
            "golden": {"id": "sp://golden/older", "expected_answer": "42"},
            "options": ["approve", "retire"],
            "current_instance_version": cases.id,
            "proposed_content_digest": "4" * 64,
        }
        recorded = {
            "tags.move": record_tag_move(data_dir, "layer/base-config@v1", "prod"),
            "layers.promote": insert_decision(
                data_dir,
                act="layers.promote",
                subject="demo-qa",
                proposal=promotion,
                from_manifest=upper.id,
                to_manifest=upper.id,
                resolution="promote",
            ),
            "test-sets.admit-golden": insert_decision(
                data_dir,
                act="test-sets.admit-golden",
                subject="goldens",
                proposal=admission,
                from_manifest=cases.id,
                to_manifest=cases.id,
                resolution="approve",
            ),
            "verdicts.file": insert_decision(
                data_dir,
                act="verdicts.file",
                subject="trace-1",
                proposal={"trace_id": "trace-1", "correct": False},
                resolution="file",
            ),
        }
        track_edge = record_track_edge(
            data_dir, scope=desk.id, address="layer/base-config@prod"
        )
        parked_promotion = insert_decision(
            data_dir,
            act="layers.promote",
            subject="demo-qa",
            proposal=promotion,
            from_manifest=upper.id,
            to_manifest=upper.id,
            option_targets={"promote": upper.id, "reject": upper.id},
        )
        parked_admission = insert_decision(
            data_dir,
            act="test-sets.admit-golden",
            subject="goldens",
            proposal=admission,
            from_manifest=cases.id,
            to_manifest=cases.id,
            option_targets={"approve": cases.id, "retire": cases.id},
        )

        with GateStore(data_dir) as reopened:
            assert reopened.kind_manifest("test-set").family == "document-payload"
            assert reopened.verify_chain().valid
            assert (
                reopened.tag_position(kind="layer", name="base-config", tag="prod")
                == upper.id
            )

        for act, decision_id in recorded.items():
            assert maya.decision(decision_id).act == act
            assert decision_id in {item.id for item in maya.decisions.list(act=act)}
        assert maya.instances.select("layer/base-config@prod").pin == upper.id
        assert [
            (edge.id, edge.mode, edge.selector) for edge in maya.edges.list(desk.id)
        ] == [(track_edge, "track", "prod")]
        drafted = maya.runnable("demo-qa", space=demo_qa_space).configure(scope=desk.id)
        assert upper.id in {
            edge.target
            for edge in drafted.resolution.provenance
            if edge.relation == "folded-layer"
        }
        assert maya.verify_chain().valid
        assert {spec.name for spec in RETIRED_SPECS} <= {
            grant.act for grant in maya.permissions(maya.me.actor.id)
        }

        pending = {item.decision: item for item in maya.pending()}
        assert set(pending) == {parked_promotion, parked_admission}
        assert isinstance(pending[parked_promotion].payload, PromotionProposal)
        assert isinstance(pending[parked_admission].payload, GoldenAdmissionProposal)
        assert {option.name for option in pending[parked_promotion].options} == {
            "promote",
            "reject",
        }

        with pytest.raises(sp.SpError, match="can only be rejected"):
            maya.decide(parked_promotion, option="promote", reason="too late")
        maya.decide(parked_promotion, option="reject", reason="close it")
        maya.instances.select("test-set/goldens").decide(
            parked_admission, option="retire", reason="close it"
        )
        assert maya.pending() == []

        older_set = maya.instances.select("test-set/goldens")
        published = older_set.publish(
            content={**older_set.content(), "items": [{"id": "sp://golden/new"}]},
            reason="an older set takes new cases",
        )
        assert (published.version, published.state["cases"]) == (2, 1)
        maya.revoke_grant(
            maya.me.actor.id,
            Grant(act="verdicts.file", scope_id=ROOT, effect="perform"),
            reason="an old right can still be taken back",
        )
    finally:
        world.close()
        process.terminate()
        process.wait(timeout=10)
