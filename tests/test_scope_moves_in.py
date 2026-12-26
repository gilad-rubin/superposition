"""A scope moves in from another world with its people (ADR 0027).

Two workspaces each ran a world of their own: a `/helpdesk` scope, an expert who decides there
and an agent who proposes, one decision made and one still open. One world for both takes each in under its own
workspace's scope. Every check reads what a person gets back: their old key signs in, their rights reach their own
workspace and not the other, their decisions are there, the open one is still theirs to decide.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

import sp
from sp.gate import init_gate
from sp.records import KindManifest

DECIDE = "runs.interrupt"


@dataclass(frozen=True)
class Workspace:
    """One workspace's own world, as it stood when it moved."""

    where: Path
    name: str
    expert: sp.Credential
    expert_id: str
    agent: sp.Credential
    agent_id: str
    operator: sp.Credential
    operator_id: str
    decided: str
    waiting: str
    about_a_record: str


def workspace(where: Path, name: str) -> Workspace:
    made = init_gate(where, operator="helpdesk-operator")
    with sp.open(where) as world:
        operator = world.login(made.credential)
        operator.register_kind(KindManifest(kind="text", family="document-payload"))
        helpdesk = operator.scopes.create(parent=sp.ROOT, path="helpdesk", reason="every label")
        prompts = operator.scopes.create(parent=helpdesk, path="prompts", reason="the texts the agent reads")
        expert = operator.actors.add(
            name="avery", kind="human", reason=f"an expert at {name}",
            grants=[sp.Grant(act=DECIDE, scope_id=helpdesk.id, effect="perform"),
                    sp.Grant(act="instances.create", scope_id=prompts.id, effect="perform"),
                    sp.Grant(act="instances.publish", scope_id=prompts.id, effect="perform")],
        )
        agent = operator.actors.add(
            name="helper", kind="agent", reason=f"{name}'s helper",
            grants=[sp.Grant(act=DECIDE, scope_id=helpdesk.id, effect="propose"),
                    sp.Grant(act="instances.publish", scope_id=prompts.id, effect="propose")],
        )
        avery, helper = world.login(expert.credential), world.login(agent.credential)

        def park(by: sp.Session, item: str) -> sp.Decision:
            return by.interrupts.park(
                kind="flag", prompt=f"clear {item}", options=["fixed", "dismissed"], payload={"item": item},
                response_key=f"{item}:clear", scope=prompts, reason="a member's flag",
            )

        decided = avery.decide(park(avery, "s1"), option="fixed", reason="the page was fixed").id
        operator.decide(park(operator, "s0"), option="dismissed", reason="set-up: a test flag")
        waiting = park(helper, "s2").id
        text = avery.instances.create(kind="text", name="agent", content={"words": "v1"}, scope=prompts,
                                      reason="the agent's instructions")
        about_a_record = helper.instances.select(text).propose(content={"words": "v2"}, reason="a change").id
        operator_id = operator.me.actor.id
    return Workspace(where=where, name=name.lower(), expert=expert.credential, expert_id=expert.actor.id,
                    agent=agent.credential, agent_id=agent.actor.id, operator=made.credential, operator_id=operator_id,
                    decided=decided, waiting=waiting, about_a_record=about_a_record)


@dataclass(frozen=True)
class One:
    world: sp.World
    operator: sp.Session
    beacon: sp.Scope
    atlas: sp.Scope


@pytest.fixture
def one(tmp_path: Path) -> Iterator[One]:
    made = init_gate(tmp_path / "one", operator="helpdesk-operator")
    with sp.open(tmp_path / "one") as world:
        operator = world.login(made.credential)
        helpdesk = operator.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk")
        workspaces = operator.scopes.create(parent=helpdesk, path="workspaces", reason="every workspace")
        yield One(world=world, operator=operator,
                  beacon=operator.scopes.create(parent=workspaces, path="beacon", reason="a workspace"),
                  atlas=operator.scopes.create(parent=workspaces, path="atlas", reason="a workspace"))


def moved(one: One, old: Workspace, under: sp.Scope, names: dict[str, str] | None = None) -> sp.ScopeTransferReceipt:
    """`old`'s `/helpdesk` taken in under `under`; its operator, who decided one item there, renamed by default: every
    world's operator is called helpdesk-operator."""
    with sp.read(old.where) as reading:
        transfer = reading.export_scope("/helpdesk")
    names = {old.operator_id: f"helpdesk-operator {old.name}"} if names is None else names
    return one.operator.scopes.import_transfer(transfer, under=under, names=names, reason="one world for Helpdesk")


def test_each_workspaces_people_keep_their_keys_rights_and_decisions_under_their_own_workspace(
    one: One, tmp_path: Path
) -> None:
    beacon, atlas = workspace(tmp_path / "beacon", "Beacon"), workspace(tmp_path / "atlas", "Atlas")

    moved(one, beacon, one.beacon)
    with pytest.raises(sp.Conflict, match="'avery'.*'helper'"):
        moved(one, atlas, one.atlas)  # both workspaces have an avery and a helper: each keeps its key, named apart
    receipt = moved(one, atlas, one.atlas, names={atlas.expert_id: "avery atlas", atlas.agent_id: "helper atlas",
                                                    atlas.operator_id: "helpdesk-operator atlas"})
    assert receipt.actors == {atlas.expert_id: "avery atlas", atlas.agent_id: "helper atlas",
                              atlas.operator_id: "helpdesk-operator atlas"}

    for old, here, there in ((beacon, one.beacon, one.atlas), (atlas, one.atlas, one.beacon)):
        expert = one.world.login(old.expert)
        assert expert.me.actor.id == old.expert_id
        assert expert.may(DECIDE, scope=here) == "perform"
        assert expert.may(DECIDE, scope=there) is None
        assert one.world.login(old.agent).may(DECIDE, scope=here) == "propose"
        decided = expert.decision(old.decided)
        assert (decided.resolved_by, decided.resolution) == (old.expert_id, {"option": "fixed"})
        assert one.operator.scopes.list()  # the scope it was made at is under the workspace now
        assert {scope.id: scope.display_path for scope in one.operator.scopes.list()}[decided.scope_id] == (
            here.display_path + "/prompts"
        )
        assert expert.decide(old.waiting, option="dismissed", reason="still mine to decide").status == "resolved"
        with pytest.raises(sp.NotFound):
            expert.decision(old.about_a_record)  # a decision about a record moves with that record
        with pytest.raises(sp.AuthenticationError):
            one.world.login(old.operator)  # the old world's operator signs in nowhere else


def test_moving_the_same_scope_in_again_writes_nothing(one: One, tmp_path: Path) -> None:
    beacon = workspace(tmp_path / "beacon", "Beacon")
    first = moved(one, beacon, one.beacon)
    assert (len(first.actors), first.scopes, first.decisions) == (3, 1, 3)
    again = moved(one, beacon, one.beacon)
    assert (again.actors, again.scopes, again.grants, again.decisions) == ({}, 0, 0, 0)


def test_only_the_root_operator_takes_a_scope_in(one: One, tmp_path: Path) -> None:
    beacon = workspace(tmp_path / "beacon", "Beacon")
    admin = one.operator.actors.add(
        name="admin", kind="human", reason="an admin who may add people",
        grants=[sp.Grant(act="actors.mint", scope_id=one.beacon.id, effect="perform")],
    )
    with sp.read(beacon.where) as reading:
        transfer = reading.export_scope("/helpdesk")
    with pytest.raises(sp.AuthorizationRefused, match="root operator"):
        one.world.login(admin.credential).scopes.import_transfer(transfer, under=one.beacon, reason="mine")
    with pytest.raises(sp.AuthenticationError):
        one.world.login(beacon.expert)


def test_a_transfer_changed_after_its_export_is_refused(one: One, tmp_path: Path) -> None:
    beacon = workspace(tmp_path / "beacon", "Beacon")
    with sp.read(beacon.where) as reading:
        transfer = reading.export_scope("/helpdesk")
    forged = transfer.model_copy(update={"grants": [
        grant.model_copy(update={"act": "actors.mint"}) for grant in transfer.grants
    ]})
    with pytest.raises(sp.Conflict, match="digest"):
        one.operator.scopes.import_transfer(forged, under=one.beacon, reason="a changed transfer")


def test_a_scope_moves_in_to_a_world_kept_in_s3_and_a_fresh_open_has_its_people(tmp_path: Path) -> None:
    beacon = workspace(tmp_path / "beacon", "Beacon")
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="helpdesk")
        records = sp.S3Records(bucket="helpdesk", prefix="shared/superposition", client=client)
        made = init_gate(records, operator="helpdesk-operator")
        with sp.open(records) as world:
            operator = world.login(made.credential)
            helpdesk = operator.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk")
            workspace_scope = operator.scopes.create(parent=helpdesk, path="beacon", reason="a workspace")
            with sp.read(beacon.where) as reading:
                operator.scopes.import_transfer(reading.export_scope("/helpdesk"), under=workspace_scope,
                                                names={beacon.operator_id: "helpdesk-operator beacon"},
                                                reason="one world for Helpdesk")
        fresh = sp.S3Records(bucket="helpdesk", prefix="shared/superposition", client=client)
        with sp.open(fresh) as world:
            expert = world.login(beacon.expert)
            assert expert.may(DECIDE, scope=workspace_scope) == "perform"
            assert expert.decision(beacon.decided).resolved_by == beacon.expert_id
