"""A host's own acts, and rights read where they land (ADR 0022).

Two workspace scopes (Atlas, Beacon) and two admins, as in ADR 0020's suite. A host (Helpdesk) declares an act sp does
not know ("asks in the chat"), and the root's operator hands it on like any right; each workspace's admin reads and
gives rights at their own workspace, never at another. Every check reads what the actor gets back from the store.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

import sp
from sp.gate import init_gate
from sp.records import Grant

ASK = "helpdesk.chat.ask"
ADMIN = {
    ASK: "perform",
    "actors.list": "perform",
    "actors.permissions": "perform",
    "actors.mint": "perform",
    "actors.grant": "perform",
    "actors.revoke": "perform",
    "instances.publish": "perform",
}
END_USER = {ASK: "perform"}


@dataclass(frozen=True)
class Workspaces:
    world: sp.World
    avery: sp.Session
    atlas: sp.Scope
    beacon: sp.Scope
    end_user: sp.PermissionTemplate
    atlas_admin: sp.Session
    beacon_admin: sp.Session


@pytest.fixture
def workspaces(tmp_path: Path):
    data_dir = tmp_path / "world"
    bootstrap = init_gate(data_dir, operator="avery")
    with sp.open(data_dir) as world:
        avery = world.login(bootstrap.credential)
        avery.acts.ensure(name=ASK, reason="a member asks the agent in the chat")
        helpdesk = avery.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk")
        atlas = avery.scopes.create(parent=helpdesk, path="atlas", reason="a workspace")
        beacon = avery.scopes.create(parent=helpdesk, path="beacon", reason="a workspace")
        admin = avery.permission_templates.ensure(name="admin", rights=ADMIN, reason="everything at a workspace")
        end_user = avery.permission_templates.ensure(name="end-user", rights=END_USER, reason="asks in the chat")

        def admin_of(scope: sp.Scope, name: str) -> sp.Session:
            created = avery.actors.add(
                name=name, kind="human", grants=admin.at(scope), reason=f"admin of {scope.display_path}"
            )
            return world.login(created.credential)

        yield Workspaces(
            world=world,
            avery=avery,
            atlas=atlas,
            beacon=beacon,
            end_user=end_user,
            atlas_admin=admin_of(atlas, "atlas admin"),
            beacon_admin=admin_of(beacon, "beacon admin"),
        )


def _keys(grants: list[Grant]) -> set[tuple[str, str, str]]:
    return {(grant.act, grant.scope_id, grant.effect) for grant in grants}


# --- a host's own acts ------------------------------------------------------------


def test_a_declared_act_is_held_by_its_declarer_and_handed_on_like_any_right(workspaces: Workspaces) -> None:
    avery, atlas = workspaces.avery, workspaces.atlas

    assert (ASK, sp.ROOT, "perform") in _keys(avery.my_grants())
    assert [act.name for act in avery.acts.list()] == [ASK]
    # The workspace's admin holds it from the template, and gives the End user template at their own workspace.
    member = workspaces.atlas_admin.actors.add(
        name="dana", kind="human", grants=workspaces.end_user.at(atlas), reason="a member at Atlas"
    )
    session = workspaces.world.login(member.credential)
    assert _keys(session.my_grants()) == {(ASK, atlas.id, "perform")}
    assert session.may(ASK, scope=atlas) == "perform"
    assert session.may(ASK, scope=workspaces.beacon) is None


def test_an_act_nobody_declared_cannot_be_given(workspaces: Workspaces) -> None:
    with pytest.raises(sp.AuthorizationRefused, match="helpdesk.reports.read"):
        workspaces.avery.actors.add(
            name="lee",
            kind="human",
            grants=[Grant(act="helpdesk.reports.read", scope_id=workspaces.atlas.id, effect="perform")],
            reason="an act nobody declared",
        )


def test_a_template_naming_an_act_nobody_declared_refuses_when_defined(workspaces: Workspaces) -> None:
    with pytest.raises(sp.Conflict, match="unknown act: helpdesk.reports.read"):
        workspaces.avery.permission_templates.ensure(
            name="reader", rights={"helpdesk.reports.read": "perform"}, reason="an act nobody declared"
        )


def test_declaring_converges_and_never_shadows_sps_own_acts(workspaces: Workspaces) -> None:
    avery = workspaces.avery

    assert avery.acts.ensure(name=ASK, reason="again").name == ASK
    assert len(avery.acts.list()) == 1
    for name in ("actors.grant", "actors.anything", "ask", "Helpdesk.Chat"):
        with pytest.raises(sp.Conflict):
            avery.acts.ensure(name=name, reason="not a host's own act")


def test_only_the_root_operator_declares_an_act(workspaces: Workspaces) -> None:
    with pytest.raises(sp.AuthorizationRefused, match="root operator"):
        workspaces.atlas_admin.acts.ensure(name="atlas.reports.read", reason="a workspace's own act")
    # Even an actor given every root right by delegation is not the root operator: the declarer is granted the act.
    everything = workspaces.avery.actors.add(
        name="deputy", kind="human",
        grants=[Grant(act="actors.grant", scope_id=sp.ROOT, effect="perform")], reason="a deputy at the root",
    )
    with pytest.raises(sp.AuthorizationRefused, match="root operator"):
        workspaces.world.login(everything.credential).acts.ensure(name="deputy.acts.own", reason="its own act")


def test_a_host_act_takes_a_four_eyes_policy_like_sps_own(workspaces: Workspaces) -> None:
    policy = workspaces.avery.set_policy(act=ASK, scope=workspaces.atlas, four_eyes=True, reason="two people")

    assert (policy.act, policy.scope_id, policy.four_eyes) == (ASK, workspaces.atlas.id, True)
    with pytest.raises(sp.Conflict, match="unknown act"):
        workspaces.avery.set_policy(act="helpdesk.nothing.declared", scope=workspaces.atlas, four_eyes=True, reason="?")


# --- what a session may do ----------------------------------------------------------


def test_may_answers_perform_propose_or_nothing_at_a_scope(workspaces: Workspaces) -> None:
    avery, atlas, beacon = workspaces.avery, workspaces.atlas, workspaces.beacon
    helper = avery.actors.add(
        name="helper",
        kind="agent",
        grants=[Grant(act="instances.publish", scope_id=atlas.id, effect="propose")],
        reason="an agent that only proposes",
    )
    agent = workspaces.world.login(helper.credential)

    assert workspaces.atlas_admin.may("instances.publish", scope=atlas) == "perform"
    assert workspaces.atlas_admin.may("instances.publish", scope=beacon) is None
    assert agent.may("instances.publish", scope=atlas) == "propose"
    # The root's operator performs everywhere beneath the root.
    assert avery.may("instances.publish", scope=beacon) == "perform"


def test_rights_lists_what_a_session_may_do_at_a_scope_as_may_answers_it(workspaces: Workspaces) -> None:
    admin, atlas = workspaces.atlas_admin, workspaces.atlas

    rights = admin.rights(scope=atlas)

    assert rights == {act: "perform" for act in ADMIN}
    assert all(admin.may(act, scope=atlas) == effect for act, effect in rights.items())
    assert admin.rights(scope=workspaces.beacon) == {}


def test_may_is_read_fresh_so_a_right_taken_back_answers_nothing_at_once(workspaces: Workspaces) -> None:
    admin = workspaces.atlas_admin
    assert admin.may("instances.publish", scope=workspaces.atlas) == "perform"

    workspaces.avery.revoke_grant(
        admin.me.actor.id,
        Grant(act="instances.publish", scope_id=workspaces.atlas.id, effect="perform"),
        reason="no longer edits Atlas's settings",
    )

    assert admin.may("instances.publish", scope=workspaces.atlas) is None


# --- rights read where they reach ------------------------------------------------------


def test_a_workspaces_admin_reads_the_people_whose_rights_reach_it_in_one_read(workspaces: Workspaces) -> None:
    atlas_admin, atlas = workspaces.atlas_admin, workspaces.atlas
    dana = atlas_admin.actors.add(name="dana", kind="human", grants=workspaces.end_user.at(atlas), reason="a member")

    held = {holder.actor.name: _keys(holder.grants) for holder in atlas_admin.holders(scope=atlas)}

    # The operator's rights at the root reach Atlas; Beacon's admin's do not.
    assert list(held) == ["avery", "atlas admin", "dana"]
    assert held["dana"] == {(ASK, atlas.id, "perform")}
    with pytest.raises(sp.AuthorizationRefused, match="actors.list"):
        atlas_admin.holders(scope=workspaces.beacon)
    # Someone whose rights were all taken back holds nothing here, and is not listed.
    atlas_admin.revoke_grant(dana.actor.id, *workspaces.end_user.at(atlas), reason="left")
    assert [holder.actor.name for holder in atlas_admin.holders(scope=atlas)] == ["avery", "atlas admin"]


def test_a_workspaces_admin_reads_a_persons_rights_there_and_nowhere_else(workspaces: Workspaces) -> None:
    avery, atlas, beacon = workspaces.avery, workspaces.atlas, workspaces.beacon
    both = avery.actors.add(
        name="noa", kind="human", grants=[*workspaces.end_user.at(atlas), *workspaces.end_user.at(beacon)],
        reason="a member at both workspaces",
    )

    read = workspaces.atlas_admin.permissions(both.actor.id, scope=atlas)

    assert _keys(read) == {(ASK, atlas.id, "perform")}
    with pytest.raises(sp.AuthorizationRefused, match="actors.permissions"):
        workspaces.atlas_admin.permissions(both.actor.id, scope=beacon)
    with pytest.raises(sp.AuthorizationRefused, match="actors.permissions"):
        workspaces.atlas_admin.permissions(both.actor.id)


def test_a_right_given_above_a_workspace_reads_at_it_with_its_own_scope(workspaces: Workspaces) -> None:
    helpdesk = next(scope for scope in workspaces.avery.scopes.list() if scope.display_path.strip("/") == "helpdesk")
    helper = workspaces.avery.actors.add(
        name="helper", kind="agent", grants=[Grant(act="instances.publish", scope_id=helpdesk.id, effect="propose")],
        reason="proposes at every workspace",
    )

    read = workspaces.atlas_admin.permissions(helper.actor.id, scope=workspaces.atlas)

    assert _keys(read) == {("instances.publish", helpdesk.id, "propose")}
    assert "helper" in [holder.actor.name for holder in workspaces.atlas_admin.holders(scope=workspaces.atlas)]
