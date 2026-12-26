from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from sp import (
    ApprovalRequired,
    AuthenticationError,
    AuthorizationRefused,
)
from sp.records import Decision, Grant, Manifest
from sp.store import GateStore
from sp.store._actors import ACTION_SPECS, ACTS, ROLE_BUNDLES
from tests.test_slice1 import demo_qa_space
from sp.local import raw_api_key

from tests.test_slice4 import (
    World,
    golden_handbook_world,
    memory_golden_handbook_world,
    memory_world,
    phoenix_world,
    world,
)

__all__ = [
    "golden_handbook_world",
    "memory_golden_handbook_world",
    "memory_world",
    "phoenix_world",
    "world",
]


ROOT = "sp://scope/root"


def test_action_registry_derives_native_acts_policies_and_fresh_bundles(
    memory_world: World,
) -> None:
    assert ACTS == tuple(spec.name for spec in ACTION_SPECS)
    assert len(ACTS) == len(set(ACTS))
    for role, bundle in ROLE_BUNDLES.items():
        assert bundle == tuple(
            (spec.name, effect)
            for spec in ACTION_SPECS
            if (effect := getattr(spec, role)) is not None
        )

    store = GateStore(memory_world.data_dir)
    with store.connect() as connection:
        policies = {
            row["act"]: bool(row["human_hand"])
            for row in connection.execute(
                "SELECT act, human_hand FROM act_policies WHERE scope_id=?",
                (ROOT,),
            ).fetchall()
        }
    assert policies == {spec.name: spec.human_hand for spec in ACTION_SPECS}


def test_w9_human_hand_refuses_agent_with_perform_grant(
    memory_world: World,
) -> None:
    assert memory_world.operator.scopes.list()[0].model_dump() == {
        "id": ROOT,
        "display_path": "/",
        "parent_id": None,
        "retired_at": None,
    }
    fable = memory_world.operator.actors.add(reason="test: delegated grants",
        name="fable",
        kind="agent",
        grants=[Grant(act="deployments.set-live", scope_id=ROOT, effect="perform")],
    )
    agent = memory_world.sp_world.login(fable.credential)
    store = GateStore(memory_world.data_dir)
    operator = store.actor_for_token(raw_api_key(memory_world.operator))
    assert operator is not None
    release = store.mint_manifest(
        subject="human-hand-release",
        role="release",
        state={},
        materials=[],
        provenance=[],
        principal=operator.id,
        authorization_decision=None,
        policy_version=None,
    )
    decision = store.propose_deployment_transition(
        operator,
        subject="human-hand-proof",
        to_manifest=release.id,
        evidence=["setup-only-evidence"],
        reason="exercise the actual gated act",
    )

    with pytest.raises(AuthorizationRefused, match="human-hand predicate") as caught:
        agent.decide(
            decision.id,
            option="set-live",
            reason="an agent must be refused at the actual act",
        )

    assert "missing grant" not in str(caught.value)
    assert Grant(
        act="deployments.set-live", scope_id=ROOT, effect="perform"
    ) not in memory_world.operator.permissions(fable.actor.id)

    child_scope = memory_world.operator.scopes.create(
        parent=ROOT, path="human-hand-child", reason="test inherited human-hand"
    )
    delegated = memory_world.operator.actors.add(
        name="human-hand-delegator",
        kind="agent",
        grants=[
            Grant(act="actors.mint", scope_id=ROOT, effect="perform"),
            Grant(
                act="deployments.set-live",
                scope_id=child_scope.id,
                effect="perform",
            ),
        ],
        reason="test inherited human-hand attenuation",
    )
    inherited = Grant(
        act="deployments.set-live", scope_id=child_scope.id, effect="perform"
    )
    assert inherited not in memory_world.operator.permissions(delegated.actor.id)
    delegator = memory_world.sp_world.login(delegated.credential)
    with pytest.raises(AuthorizationRefused, match="excess.*deployments.set-live"):
        delegator.actors.add(
            name="human-hand-laundered",
            kind="human",
            grants=[inherited],
            reason="must not launder inherited human-hand authority",
        )


def test_w10_mint_refuses_excess_and_freezes_child_grants(memory_world: World) -> None:
    root = memory_world.operator
    with pytest.raises(AuthorizationRefused, match="excess.*forbidden.act"):
        root.actors.add(reason="test: delegated grants",
            name="too-wide",
            kind="agent",
            grants=[Grant(act="forbidden.act", scope_id=ROOT, effect="perform")],
        )

    child = root.actors.add(reason="test: delegated grants",
        name="narrow",
        kind="agent",
        grants=[Grant(act="resolutions.mint", scope_id=ROOT, effect="perform")],
    )
    before = root.permissions(child.actor.id)
    root.grant(
        root.list_actors()[0].id,
        Grant(act="instances.upload", scope_id=ROOT, effect="perform"),
        reason="test: a grant to self never widens a child",
    )
    assert root.permissions(child.actor.id) == before

    expiring_target = root.actors.add(reason="test: role-bundle actor",
        name="expired-grant-target", kind="human", role="agent"
    )
    expired_grant = Grant(
        act="actors.alias",
        scope_id=ROOT,
        effect="perform",
        expires_at="2020-07-11T12:00:00+03:00",
    )
    root.grant(
        expiring_target.actor.id, expired_grant, reason="test: an expired grant"
    )
    assert expired_grant not in root.permissions(expiring_target.actor.id)


def test_w10_revoke_cascades_and_expiry_explains(memory_world: World) -> None:
    root = memory_world.operator
    root.runnables.register("lineage-demo", space=demo_qa_space, scope=ROOT)
    parent = root.actors.add(reason="test: delegated grants",
        name="parent",
        kind="human",
        grants=[
            Grant(act="actors.mint", scope_id=ROOT, effect="perform"),
            Grant(act="resolutions.mint", scope_id=ROOT, effect="perform"),
        ],
    )
    parent_gate = memory_world.sp_world.login(parent.credential)
    child = parent_gate.actors.add(reason="test: delegated grants",
        name="child",
        kind="agent",
        grants=[Grant(act="resolutions.mint", scope_id=ROOT, effect="perform")],
    )
    child_gate = memory_world.sp_world.login(child.credential)
    record = child_gate.runnable("lineage-demo", space=demo_qa_space).configure().resolution
    assert record.principal == child.actor.id
    assert record.under == [parent.actor.id, root.list_actors()[0].id]
    root.revoke_actor(parent.actor.id, reason="test: revocation cascades")

    with pytest.raises(AuthenticationError, match="revoked ancestor"):
        memory_world.sp_world.login(child.credential)
    assert root.resolve(record.id).under == [parent.actor.id, root.list_actors()[0].id]

    expired = root.actors.add(reason="test: delegated grants",
        name="expired",
        kind="agent",
        grants=[],
        expires_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
    )
    with pytest.raises(AuthenticationError, match="expired"):
        memory_world.sp_world.login(expired.credential)


def test_w11_permissions_match_seeded_maya_dan_noam(memory_world: World) -> None:
    actors = {actor.name: actor for actor in memory_world.operator.list_actors()}
    maya = memory_world.operator.permissions(actors["maya"].id)
    dan = memory_world.operator.permissions(actors["dan"].id)
    noam = memory_world.operator.permissions(actors["noam"].id)

    operator_acts = {
        "actors.register",
        "actors.alias",
        "actors.grant",
        "actors.mint",
        "actors.revoke",
        "actors.list",
        "actors.permissions",
        "scopes.create",
        "scopes.rename",
        "scopes.retire",
        "scopes.template",
        "scopes.instantiate",
        "tags.move",
        "layers.create",
        "layers.set",
        "layers.seed",
        "layers.promote",
        "edges.create",
        "edges.repoint",
        "edges.upgrade",
        "kinds.register",
        "runnables.register",
        "questions.decide",
        "runs.interrupt",
        "resolutions.mint",
        "instances.create",
        "instances.publish",
        "instances.alias",
        "instances.retire",
        "instances.revise",
        "instances.upload",
        "instances.add-index",
        "manifests.recall",
        "verdicts.file",
        "test-sets.admit-golden",
        "test-sets.retire-golden",
        "decisions.resolve",
        "releases.seal",
        "deployments.propose-live",
        "deployments.set-live",
        "policies.set",
    }
    assert maya == [
        Grant(act=act, scope_id=ROOT, effect="perform") for act in sorted(operator_acts)
    ]
    assert dan == [
        Grant(act=act, scope_id=ROOT, effect="perform")
        for act in sorted(
            {
                "deployments.propose-live",
                "instances.create",
                "instances.publish",
                "instances.alias",
                "instances.retire",
                "instances.revise",
                "instances.upload",
                "resolutions.mint",
                "runs.interrupt",
                "test-sets.admit-golden",
                "test-sets.retire-golden",
                "verdicts.file",
            }
        )
    ]
    assert noam == [
        Grant(act="deployments.propose-live", scope_id=ROOT, effect="perform"),
        Grant(act="instances.create", scope_id=ROOT, effect="propose"),
        Grant(act="instances.publish", scope_id=ROOT, effect="propose"),
        Grant(act="resolutions.mint", scope_id=ROOT, effect="perform"),
        Grant(act="runs.interrupt", scope_id=ROOT, effect="propose"),
        Grant(act="test-sets.admit-golden", scope_id=ROOT, effect="propose"),
    ]

    memory_world.operator.runnables.register(
        "permissions-demo", space=demo_qa_space, scope=ROOT
    )
    with pytest.raises(ApprovalRequired) as noam_park:
        memory_world.agent.instances.create(scope=ROOT,
            kind="knowledge-base",
            name="noam-permissions-proof",
            using="permissions-demo",
            values={"top_k": 2},
            reason="observe propose authority",
        )
    noam_result = memory_world.operator.decision(noam_park.value.decision.id)
    dan_result = memory_world.expert.instances.create(scope=ROOT,
        kind="knowledge-base",
        name="dan-permissions-proof",
        using="permissions-demo",
        values={"top_k": 2},
        reason="observe perform authority",
    )
    maya_result = memory_world.operator.actors.add(reason="test: role-bundle actor",
        name="maya-permissions-proof", kind="human", role="agent"
    )

    assert isinstance(noam_result, Decision)
    assert isinstance(dan_result, Manifest)
    assert maya_result.actor.name == "maya-permissions-proof"
    with pytest.raises(AuthorizationRefused, match="actors.alias.*missing perform grant"):
        memory_world.agent.set_actor_alias(
            actors["dan"].id,
            system="proof",
            alias="noam-cannot-alias",
            reason="an agent may not alias",
        )
    with pytest.raises(AuthorizationRefused, match="root operator"):
        memory_world.expert.actors.add(reason="test: role-bundle actor",
            name="dan-cannot-register", kind="human", role="agent"
        )
