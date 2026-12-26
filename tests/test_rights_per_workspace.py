"""Rights per workspace: permission templates, one grant taken back, make-live at a scope.

Two workspace scopes (Atlas, Beacon) and two admins, each given the Admin
template at their own workspace. Every check reads what the actor gets back
from the store: the grants `permissions()` lists, the refusal, the live
release, the decision's resolver.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

import sp
from sp.gate import init_gate
from sp.records import Grant, KindManifest

ADMIN = {
    "actors.mint": "perform",
    "actors.grant": "perform",
    "actors.revoke": "perform",
    "instances.create": "perform",
    "instances.publish": "perform",
    "releases.seal": "perform",
    "deployments.propose-live": "perform",
    "deployments.set-live": "perform",
    "resolutions.mint": "perform",
}
END_USER = {"resolutions.mint": "perform"}


@dataclass(frozen=True)
class Workspaces:
    world: sp.World
    avery: sp.Session
    atlas: sp.Scope
    beacon: sp.Scope
    admin: sp.PermissionTemplate
    end_user: sp.PermissionTemplate
    atlas_admin: sp.Session
    beacon_admin: sp.Session


@pytest.fixture
def workspaces(tmp_path: Path):
    data_dir = tmp_path / "world"
    bootstrap = init_gate(data_dir, operator="avery")
    with sp.open(data_dir) as world:
        avery = world.login(bootstrap.credential)
        avery.register_kind(KindManifest(kind="definition", family="document-payload"))
        helpdesk = avery.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk")
        atlas = avery.scopes.create(parent=helpdesk, path="atlas", reason="a workspace")
        beacon = avery.scopes.create(parent=helpdesk, path="beacon", reason="a workspace")
        admin = avery.permission_templates.ensure(
            name="admin", rights=ADMIN, reason="everything else at a workspace"
        )
        end_user = avery.permission_templates.ensure(
            name="end-user", rights=END_USER, reason="asks in the chat"
        )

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
            admin=admin,
            end_user=end_user,
            atlas_admin=admin_of(atlas, "atlas admin"),
            beacon_admin=admin_of(beacon, "beacon admin"),
        )


def _release(session: sp.Session, scope: sp.Scope, name: str) -> sp.Manifest:
    version = session.instances.create(
        kind="definition",
        name=f"{name}-agent",
        content={"instructions": f"answer for {name}"},
        reason="the agent's instructions",
        scope=scope,
    )
    return session.releases.seal(name, {"agent": version}, {"check": "passed"}, "publish", scope)


def _grant_keys(grants: list[Grant]) -> set[tuple[str, str, str]]:
    return {(grant.act, grant.scope_id, grant.effect) for grant in grants}


# --- permission templates -------------------------------------------------------


def test_a_template_expands_into_plain_grants_at_the_scope_it_is_given(workspaces: Workspaces) -> None:
    listed = workspaces.avery.permissions(workspaces.atlas_admin.me.actor.id)

    assert _grant_keys(listed) == {(act, workspaces.atlas.id, effect) for act, effect in ADMIN.items()}
    # A grant states act, scope and effect; nothing names the template it came from.
    assert all(grant.attributes == {} for grant in listed)
    assert "admin" not in {grant.act for grant in listed}
    assert workspaces.atlas_admin.me.actor.role == "minted"


def test_templates_are_kept_and_read_back_by_name(workspaces: Workspaces) -> None:
    avery = workspaces.avery

    assert avery.permission_templates.get("admin").rights == ADMIN
    assert [template.name for template in avery.permission_templates.list()] == ["admin", "end-user"]
    # ensure converges: the same rights again is the same template, other rights refuse.
    assert avery.permission_templates.ensure(name="admin", rights=ADMIN, reason="again") == workspaces.admin
    with pytest.raises(sp.Conflict, match="admin"):
        avery.permission_templates.ensure(name="admin", rights=END_USER, reason="a different set")
    with pytest.raises(sp.NotFound):
        avery.permission_templates.get("nobody")


def test_only_who_may_grant_at_the_root_defines_a_template(workspaces: Workspaces) -> None:
    with pytest.raises(sp.AuthorizationRefused, match="actors.grant"):
        workspaces.atlas_admin.permission_templates.ensure(
            name="atlas-expert", rights={"instances.publish": "perform"}, reason="a workspace's own set"
        )


def test_a_workspace_admin_gives_a_template_at_their_own_workspace_only(workspaces: Workspaces) -> None:
    atlas_admin = workspaces.atlas_admin
    member = atlas_admin.actors.add(
        name="atlas member", kind="human", grants=workspaces.end_user.at(workspaces.atlas), reason="a new user"
    )
    assert _grant_keys(workspaces.avery.permissions(member.actor.id)) == {
        ("resolutions.mint", workspaces.atlas.id, "perform")
    }

    with pytest.raises(sp.AuthorizationRefused):
        atlas_admin.actors.add(
            name="beacon member",
            kind="human",
            grants=workspaces.end_user.at(workspaces.beacon),
            reason="a user at the other workspace",
        )
    with pytest.raises(sp.AuthorizationRefused):
        atlas_admin.grant(member.actor.id, *workspaces.admin.at(workspaces.beacon), reason="the other workspace")

    atlas_admin.grant(member.actor.id, *workspaces.admin.at(workspaces.atlas), reason="promoted to admin")
    assert _grant_keys(workspaces.avery.permissions(member.actor.id)) == _grant_keys(
        workspaces.admin.at(workspaces.atlas)
    )


# --- taking back one grant ------------------------------------------------------


def test_one_grant_taken_back_refuses_the_next_act_of_an_open_session(workspaces: Workspaces) -> None:
    atlas, avery = workspaces.atlas, workspaces.avery
    admin = workspaces.atlas_admin  # signed in before the grant is taken back, and kept open
    release = _release(admin, atlas, "atlas")
    proposal = admin.propose_live(name="atlas:prod", release=release, evidence=[], reason="v1", scope=atlas)

    avery.revoke_grant(
        admin.me.actor.id,
        Grant(act="deployments.set-live", scope_id=atlas.id, effect="perform"),
        reason="make-live needs another admin now",
    )

    with pytest.raises(sp.AuthorizationRefused, match="deployments.set-live"):
        admin.decide(proposal, option="set-live", reason="the open session tries")
    assert avery.decision(proposal.id).status == "pending"
    left = _grant_keys(avery.permissions(admin.me.actor.id))
    assert left == {(act, atlas.id, effect) for act, effect in ADMIN.items() if act != "deployments.set-live"}
    # The actor keeps the rest: it still proposes, and its credential still works.
    admin.propose_live(name="atlas:prod", release=release, evidence=[], reason="again", scope=atlas)
    assert admin.me.actor.revoked_at is None


def test_a_template_is_taken_back_as_its_grants(workspaces: Workspaces) -> None:
    avery, atlas = workspaces.avery, workspaces.atlas
    # Two templates sharing a right give it once.
    member = avery.actors.add(
        name="member", kind="human", grants=workspaces.end_user.at(atlas) + workspaces.admin.at(atlas), reason="both"
    )
    # Grants never remember their template: a demotion to End user takes back
    # only the rights End user lacks.
    end_user = workspaces.end_user.at(atlas)
    only_admin = [grant for grant in workspaces.admin.at(atlas) if grant not in end_user]
    avery.revoke_grant(member.actor.id, *only_admin, reason="admin no more")
    assert _grant_keys(avery.permissions(member.actor.id)) == _grant_keys(end_user)

    avery.revoke_grant(member.actor.id, *end_user, reason="gone from Atlas")
    assert avery.permissions(member.actor.id) == []


def test_taking_back_a_grant_is_checked_at_its_scope(workspaces: Workspaces) -> None:
    beacon_admin = workspaces.beacon_admin
    atlas_grant = Grant(act="releases.seal", scope_id=workspaces.atlas.id, effect="perform")

    with pytest.raises(sp.AuthorizationRefused):
        beacon_admin.revoke_grant(workspaces.atlas_admin.me.actor.id, atlas_grant, reason="not mine")
    with pytest.raises(sp.NotFound, match="releases.seal"):
        workspaces.avery.revoke_grant(
            workspaces.atlas_admin.me.actor.id,
            Grant(act="releases.seal", scope_id=workspaces.beacon.id, effect="perform"),
            reason="a grant it never held",
        )
    assert ("releases.seal", workspaces.atlas.id, "perform") in _grant_keys(
        workspaces.avery.permissions(workspaces.atlas_admin.me.actor.id)
    )


def test_a_renewed_key_ends_the_old_one_and_keeps_the_person(workspaces: Workspaces) -> None:
    rights = workspaces.end_user.at(workspaces.atlas)
    member = workspaces.atlas_admin.actors.add(name="atlas member", kind="human", grants=rights, reason="a new user")
    signed_in = workspaces.world.login(member.credential)

    renewed = workspaces.atlas_admin.actors.renew_key(member.actor.id, reason="the member lost the key")

    with pytest.raises(sp.AuthenticationError):
        signed_in.my_grants()
    with pytest.raises(sp.AuthenticationError):
        workspaces.world.login(member.credential)
    again = workspaces.world.login(renewed.credential)
    assert again.me.actor == renewed.actor == member.actor
    assert again.my_grants() == rights


@pytest.mark.parametrize(
    "held",
    [
        [("resolutions.mint", "/helpdesk")],
        [("resolutions.mint", "/helpdesk/atlas"), ("resolutions.mint", "/helpdesk/beacon")],
        [("resolutions.mint", "/helpdesk/beacon")],
        [("manifests.recall", "/helpdesk/atlas")],
        [],
    ],
    ids=["above", "here and elsewhere", "elsewhere", "more here than the admin", "nowhere"],
)
def test_an_admin_renews_no_key_that_reaches_past_their_own_rights(
    workspaces: Workspaces, held: list[tuple[str, str]]
) -> None:
    avery = workspaces.avery
    scopes = {scope.display_path: scope.id for scope in avery.scopes.list()}
    grants = [Grant(act=act, scope_id=scopes[place], effect="perform") for act, place in held]
    person = avery.actors.add(name="more than atlas", kind="human", grants=grants, reason="one right in each place")

    with pytest.raises(sp.AuthorizationRefused) as refused:
        workspaces.atlas_admin.actors.renew_key(person.actor.id, reason="to sign in as them")

    named = {place for place, scope_id in scopes.items() if scope_id in str(refused.value)}
    assert named <= {"/"}
    assert workspaces.world.login(person.credential).me.actor == person.actor


def test_who_may_not_add_people_renews_no_key_their_own_included(workspaces: Workspaces) -> None:
    rights = workspaces.end_user.at(workspaces.atlas)
    noa, dan = (
        workspaces.atlas_admin.actors.add(name=name, kind="human", grants=rights, reason="a member")
        for name in ("noa", "dan")
    )
    signed_in = workspaces.world.login(noa.credential)

    for actor in (dan.actor, noa.actor):
        with pytest.raises(sp.AuthorizationRefused, match="actors.mint"):
            signed_in.actors.renew_key(actor.id, reason="to sign in as them")
    assert workspaces.world.login(dan.credential).my_grants() == signed_in.my_grants() == rights


def test_who_holds_the_rights_above_renews_a_key_used_at_two_workspaces(workspaces: Workspaces) -> None:
    avery = workspaces.avery
    above = workspaces.atlas.parent_id
    assert above is not None
    lead = avery.actors.add(name="lead", kind="human", grants=workspaces.admin.at(above), reason="runs every workspace")
    both = workspaces.end_user.at(workspaces.atlas) + workspaces.admin.at(workspaces.beacon)
    member = avery.actors.add(name="works at both", kind="human", grants=both, reason="two workspaces")

    renewed = workspaces.world.login(lead.credential).actors.renew_key(member.actor.id, reason="a lost key")

    rights = workspaces.world.login(renewed.credential).my_grants()
    assert _grant_keys(rights) == _grant_keys(both)


def test_only_the_root_operator_renews_the_root_operators_key(workspaces: Workspaces) -> None:
    avery = workspaces.avery
    deputy = avery.actors.add(name="deputy", kind="human", grants=avery.my_grants(), reason="holds all avery holds")

    for acting in (workspaces.atlas_admin, workspaces.world.login(deputy.credential)):
        with pytest.raises(sp.AuthorizationRefused, match="root operator"):
            acting.actors.renew_key(avery.me.actor.id, reason="to sign in as avery")
    renewed = avery.actors.renew_key(avery.me.actor.id, reason="avery's own")

    with pytest.raises(sp.AuthenticationError):
        avery.my_grants()
    assert workspaces.world.login(renewed.credential).me.actor == avery.me.actor


def test_no_key_is_renewed_for_an_actor_it_would_not_sign_in(workspaces: Workspaces) -> None:
    avery, atlas_admin = workspaces.avery, workspaces.atlas_admin
    rights = workspaces.end_user.at(workspaces.atlas)
    gone = atlas_admin.actors.add(name="gone", kind="human", grants=rights, reason="leaves")
    late = atlas_admin.actors.add(
        name="late", kind="human", grants=rights, expires_at="2026-01-01T00:00:00+00:00", reason="ended long ago"
    )
    lead = avery.actors.add(
        name="lead", kind="human", grants=workspaces.admin.at(workspaces.atlas), reason="adds the orphan"
    )
    orphan = workspaces.world.login(lead.credential).actors.add(
        name="orphan", kind="human", grants=rights, reason="stands while its Sponsor does"
    )
    avery.revoke_actor(gone.actor.id, reason="left")
    avery.revoke_actor(lead.actor.id, reason="left")

    for actor in (gone.actor, late.actor, orphan.actor):
        with pytest.raises(sp.Conflict):
            atlas_admin.actors.renew_key(actor.id, reason="a key that signs nobody in")
    with pytest.raises(sp.NotFound):
        atlas_admin.actors.renew_key("sp://actor/nobody", reason="a mistyped id")


# --- making a release live per workspace ----------------------------------------


def test_make_live_is_proposed_and_decided_at_the_workspaces_scope(workspaces: Workspaces) -> None:
    atlas, beacon = workspaces.atlas, workspaces.beacon
    atlas_admin, beacon_admin = workspaces.atlas_admin, workspaces.beacon_admin
    release = _release(atlas_admin, atlas, "atlas")

    with pytest.raises(sp.AuthorizationRefused, match="deployments.propose-live"):
        beacon_admin.propose_live(name="atlas:prod", release=release, evidence=[], reason="x", scope=atlas)
    with pytest.raises(sp.AuthorizationRefused, match="deployments.propose-live"):
        atlas_admin.propose_live(name="atlas:prod", release=release, evidence=[], reason="x", scope=beacon)

    proposal = atlas_admin.propose_live(name="atlas:prod", release=release, evidence=[], reason="v1", scope=atlas)
    assert proposal.scope_id == atlas.id
    with pytest.raises(sp.AuthorizationRefused, match="deployments.set-live"):
        beacon_admin.decide(proposal, option="set-live", reason="the other workspace's admin")
    assert workspaces.avery.decision(proposal.id).status == "pending"

    atlas_admin.decide(proposal, option="set-live", reason="Atlas's admin")
    live = atlas_admin.live("atlas:prod")
    assert (live.release.id, live.scope_id) == (release.id, atlas.id)


def test_a_deployment_lives_at_one_scope(workspaces: Workspaces) -> None:
    """Naming your own scope never reaches another workspace's deployment."""
    atlas, beacon = workspaces.atlas, workspaces.beacon
    beacon_release = _release(workspaces.beacon_admin, beacon, "beacon")
    first = workspaces.beacon_admin.propose_live(
        name="beacon:prod", release=beacon_release, evidence=[], reason="v1", scope=beacon
    )
    workspaces.beacon_admin.decide(first, option="set-live", reason="Beacon's admin")
    atlas_release = _release(workspaces.atlas_admin, atlas, "atlas")

    with pytest.raises(sp.AuthorizationRefused, match="beacon:prod.*lives at"):
        workspaces.atlas_admin.propose_live(
            name="beacon:prod", release=atlas_release, evidence=[], reason="hijack", scope=atlas
        )
    # Left out, the scope is the deployment's own.
    again = workspaces.beacon_admin.propose_live(
        name="beacon:prod", release=beacon_release, evidence=[], reason="the same, by name"
    )
    assert again.scope_id == beacon.id
    with pytest.raises(sp.AuthorizationRefused):
        workspaces.atlas_admin.propose_live(
            name="beacon:prod", release=atlas_release, evidence=[], reason="by name only"
        )


def test_four_eyes_at_one_workspace_applies_there_only(workspaces: Workspaces) -> None:
    atlas, beacon, avery = workspaces.atlas, workspaces.beacon, workspaces.avery
    policy = avery.set_policy(
        act="deployments.set-live", scope=atlas, four_eyes=True, reason="Atlas wants a second admin"
    )
    # The workspace's policy keeps the human hand its parents demand.
    assert (policy.scope_id, policy.four_eyes, policy.human_hand) == (atlas.id, True, True)

    atlas_proposal = workspaces.atlas_admin.propose_live(
        name="atlas:prod", release=_release(workspaces.atlas_admin, atlas, "atlas"),
        evidence=[], reason="v1", scope=atlas,
    )
    with pytest.raises(sp.SelfResolutionRefused):
        workspaces.atlas_admin.decide(atlas_proposal, option="set-live", reason="my own proposal")
    second = workspaces.world.login(
        workspaces.atlas_admin.actors.add(
            name="atlas second admin", kind="human", grants=workspaces.admin.at(atlas), reason="four eyes"
        ).credential
    )
    second.decide(atlas_proposal, option="set-live", reason="a second admin of Atlas")
    assert avery.decision(atlas_proposal.id).resolved_by == second.me.actor.id

    beacon_proposal = workspaces.beacon_admin.propose_live(
        name="beacon:prod", release=_release(workspaces.beacon_admin, beacon, "beacon"),
        evidence=[], reason="v1", scope=beacon,
    )
    workspaces.beacon_admin.decide(beacon_proposal, option="set-live", reason="one admin is enough here")
    assert avery.live("beacon:prod").scope_id == beacon.id


def test_a_workspace_policy_still_demands_a_human_hand(workspaces: Workspaces) -> None:
    atlas, avery = workspaces.atlas, workspaces.avery
    avery.set_policy(act="deployments.set-live", scope=atlas, four_eyes=True, reason="a second admin")
    helper = workspaces.world.login(
        avery.actors.add(name="helper", kind="agent", grants=workspaces.admin.at(atlas), reason="an agent").credential
    )
    proposal = workspaces.atlas_admin.propose_live(
        name="atlas:prod", release=_release(workspaces.atlas_admin, atlas, "atlas"),
        evidence=[], reason="v1", scope=atlas,
    )

    with pytest.raises(sp.AuthorizationRefused, match="human"):
        helper.decide(proposal, option="set-live", reason="an agent tries")


# --- a release activator's call shape --------------------------------------------


def test_a_release_activators_call_shape_works(workspaces: Workspaces) -> None:
    """Seal at a scope, propose by name, decide, then turn the deployment off."""
    avery, atlas = workspaces.avery, workspaces.atlas
    first = _release(avery, sp.ROOT, "system")
    proposal = avery.propose_live(name="prod:system", release=first, evidence=["eval"], reason="v1")
    assert proposal.scope_id == sp.ROOT
    avery.decide(proposal, option="set-live", reason="v1")

    second = _release(avery, atlas, "system-2")
    moved = avery.propose_live(
        name="prod:system", release=second, evidence=[], reason="v2", expected_current=first, scope=sp.ROOT
    )
    avery.decide(moved, option="set-live", reason="v2")
    assert avery.live("prod:system").release.id == second.id
    off = avery.propose_live(name="prod:system", release=sp.NOTHING_LIVE, evidence=[], reason="off")
    avery.decide(off, option="set-live", reason="off")
    assert avery.live("prod:system").release is None


# --- recall at a workspace's scope ---------------------------------------------------


def test_a_release_is_recalled_where_it_was_sealed(workspaces: Workspaces) -> None:
    """A workspace admin given the recall right at their workspace recalls that workspace's release, and only it; the
    recall is listed at the workspace's scope, and the recalled release can never be proposed live again."""
    avery, atlas, beacon = workspaces.avery, workspaces.atlas, workspaces.beacon
    for admin, scope in ((workspaces.atlas_admin, atlas), (workspaces.beacon_admin, beacon)):
        avery.grant(
            admin.me.actor.id, Grant(act="manifests.recall", scope_id=scope.id, effect="perform"), reason="recall"
        )
    atlas_release = _release(workspaces.atlas_admin, atlas, "atlas")
    beacon_release = _release(workspaces.beacon_admin, beacon, "beacon")

    with pytest.raises(sp.AuthorizationRefused, match="manifests.recall"):
        workspaces.beacon_admin.recall(atlas_release.id, reason="the other workspace's release")
    recall = workspaces.atlas_admin.recall(atlas_release.id, reason="wrong guidance")

    assert recall.scope_id == atlas.id
    assert recall.subject == atlas_release.id
    assert [d.subject for d in avery.decisions.list(act="manifests.recall", scope=atlas)] == [atlas_release.id]
    assert avery.decisions.list(act="manifests.recall", scope=beacon) == []
    with pytest.raises(sp.AuthorizationRefused, match="condemned by recall"):
        workspaces.atlas_admin.propose_live(
            name="atlas:prod", release=atlas_release, evidence=[], reason="again", scope=atlas
        )
    # A grant at an ancestor still reaches the workspace's release, as every right does.
    avery.recall(beacon_release.id, reason="the operator recalls")
    assert avery.decisions.list(act="manifests.recall", scope=beacon)[0].subject == beacon_release.id
