"""L-15 — the actor plane leaves records, like every other plane.

Register, mint, grant, revoke and alias each mint ONE chained
``role="actor"`` manifest inside the verb's own transaction, so "who
granted what, when, and why" reads back out of the store instead of out of
somebody's memory. The manifest names the acting principal, its Sponsor
lineage, the stated reason, and the authorization receipt the act ran
under.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

import sp
from sp import init_gate
from sp.local import InProcessGate, InProcessGateServer, mutating_headers
from sp.records import Grant, Manifest, RecordFilter


@dataclass
class ActorPlaneWorld:
    operator: sp.Session
    process: InProcessGate
    sp_world: sp.World


@pytest.fixture
def world(tmp_path: Path, gate_server: InProcessGateServer) -> ActorPlaneWorld:
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    current = ActorPlaneWorld(
        operator=sp_world.login(bootstrap.credential),
        process=process,
        sp_world=sp_world,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()


def _actor_manifests(session: sp.Session) -> list[Manifest]:
    return [
        Manifest.from_wire(payload)
        for payload in session._query_records(
            RecordFilter(record="manifest", role="actor")
        )
    ]


def test_every_actor_plane_act_leaves_one_chained_manifest(
    world: ActorPlaneWorld,
) -> None:
    maya = world.operator
    maya_id = maya.me.actor.id

    dan = maya.actors.add(
        name="dan", kind="human", role="expert", reason="dan reviews the goldens"
    )
    bot = maya.actors.add(
        name="ingest-bot",
        kind="agent",
        grants=[],
        reason="the ingest bot runs unattended",
    )
    maya.grant(
        bot.actor.id,
        Grant(act="instances.create", scope_id=sp.ROOT, effect="perform"),
        reason="the bot may create uploads",
    )
    maya.revoke_actor(dan.actor.id, reason="dan left the workspace")
    maya.set_actor_alias(
        bot.actor.id,
        system="phoenix",
        alias="ingest-bot@example.test",
        reason="bind the bot to its Phoenix identity",
    )

    assert maya.verify_chain().valid

    recorded = _actor_manifests(maya)
    assert [manifest.state["act"] for manifest in recorded] == [
        "actors.register",
        "actors.mint",
        "actors.grant",
        "actors.revoke",
        "actors.alias",
    ]
    assert [manifest.subject for manifest in recorded] == [
        dan.actor.id,
        bot.actor.id,
        bot.actor.id,
        dan.actor.id,
        bot.actor.id,
    ]
    assert [manifest.state["reason"] for manifest in recorded] == [
        "dan reviews the goldens",
        "the ingest bot runs unattended",
        "the bot may create uploads",
        "dan left the workspace",
        "bind the bot to its Phoenix identity",
    ]
    for manifest in recorded:
        assert manifest.principal == maya_id
        assert manifest.under == []
        assert manifest.scope_id == sp.ROOT
        assert manifest.authorization_decision
        assert manifest.state["actor"]["id"] == manifest.subject

    # What each act states beyond the actor itself.
    register, mint, granted, revoked, aliased = recorded
    assert {
        "act": "instances.upload",
        "scope_id": sp.ROOT,
        "effect": "perform",
        "attributes": {},
    } in (
        register.state["grants"]
    )
    assert all(item["scope_id"] == sp.ROOT for item in register.state["grants"])
    assert register.state["actor"]["role"] == "expert"
    assert mint.state["grants"] == []
    assert mint.state["actor"] == {
        "id": bot.actor.id,
        "name": "ingest-bot",
        "kind": "agent",
        "role": "minted",
        "sponsor": maya_id,
        "expires_at": None,
    }
    assert granted.state["grants"] == [
        {
            "act": "instances.create",
            "scope_id": sp.ROOT,
            "effect": "perform",
            "expires_at": None,
            "attributes": {},
        }
    ]
    assert revoked.state["revoked_at"]
    assert aliased.state["alias"] == {
        "system": "phoenix",
        "alias": "ingest-bot@example.test",
    }

    # Each act chains to the previous one ON THE SAME ACTOR: dan's plane is
    # register → revoke, the bot's is mint → grant → alias.
    assert register.provenance == []
    assert mint.provenance == []
    assert [edge.target for edge in revoked.provenance] == [register.id]
    assert [edge.target for edge in granted.provenance] == [mint.id]
    assert [edge.target for edge in aliased.provenance] == [granted.id]


def test_an_actor_address_dereferences_to_its_latest_act(
    world: ActorPlaneWorld,
) -> None:
    maya = world.operator
    bot = maya.actors.add(
        name="ingest-bot", kind="agent", grants=[], reason="born to be aliased"
    )
    minted = maya.resolve(f"{bot.actor.id}")
    assert minted.state["act"] == "actors.mint"

    maya.set_actor_alias(
        bot.actor.id, system="slack", alias="U0BOT", reason="the bot joins Slack"
    )
    latest = maya.resolve(bot.actor.id)
    assert latest.role == "actor"
    assert latest.subject == bot.actor.id
    assert latest.state["act"] == "actors.alias"
    assert [edge.target for edge in latest.provenance] == [minted.id]

    with pytest.raises(sp.NotFound):
        maya.resolve("sp://actor/never-registered")


def test_a_delegates_act_names_the_lineage_it_acted_under(
    world: ActorPlaneWorld,
) -> None:
    """``under`` answers "on whose authority" without walking the store."""
    maya = world.operator
    maya_id = maya.me.actor.id
    delegate = maya.actors.add(
        name="onboarding-bot",
        kind="agent",
        grants=[Grant(act="actors.mint", scope_id=sp.ROOT, effect="perform")],
        reason="the onboarding bot mints seat credentials",
    )
    bot_session = world.sp_world.login(delegate.credential)
    seat = bot_session.actors.add(
        name="seat-0001", kind="agent", grants=[], reason="a seat for the new hire"
    )

    recorded = _actor_manifests(maya)
    delegated = next(item for item in recorded if item.subject == seat.actor.id)
    assert delegated.principal == delegate.actor.id
    assert delegated.under == [maya_id]
    assert delegated.state["actor"]["sponsor"] == delegate.actor.id


def test_the_genesis_operator_has_no_recorded_act(world: ActorPlaneWorld) -> None:
    """``initialize()`` has no acting principal, so it states nothing."""
    maya = world.operator
    assert _actor_manifests(maya) == []
    with pytest.raises(sp.NotFound):
        maya.resolve(maya.me.actor.id)


def test_revoking_an_already_revoked_actor_is_a_conflict(
    world: ActorPlaneWorld,
) -> None:
    maya = world.operator
    dan = maya.actors.add(
        name="dan", kind="human", role="expert", reason="revocation witness"
    )
    maya.revoke_actor(dan.actor.id, reason="dan left the workspace")
    with pytest.raises(sp.Conflict, match="already revoked"):
        maya.revoke_actor(dan.actor.id, reason="dan left again")
    assert [
        manifest.state["act"]
        for manifest in _actor_manifests(maya)
        if manifest.subject == dan.actor.id
    ] == ["actors.register", "actors.revoke"]


def test_a_renewed_key_is_recorded_without_the_key(world: ActorPlaneWorld) -> None:
    maya = world.operator
    bot = maya.actors.add(name="ingest-bot", kind="agent", grants=[], reason="a new bot")

    renewed = maya.actors.renew_key(bot.actor.id, reason="the bot's key leaked")

    minted, recorded = _actor_manifests(maya)
    assert recorded.subject == bot.actor.id and recorded.principal == maya.me.actor.id
    assert recorded.state == {
        "act": "actors.renew-key",
        "reason": "the bot's key leaked",
        "actor": minted.state["actor"],
    }
    assert [edge.target for edge in recorded.provenance] == [minted.id]
    assert recorded.authorization_decision
    assert renewed.reveal_credential() not in repr(renewed)
    assert maya.verify_chain().valid


def test_a_reason_is_not_optional_at_the_sdk_or_on_the_wire(
    world: ActorPlaneWorld,
) -> None:
    maya = world.operator
    bot = maya.actors.add(
        name="ingest-bot", kind="agent", grants=[], reason="falsifier subject"
    )
    grant = Grant(act="instances.create", scope_id=sp.ROOT, effect="perform")

    with pytest.raises(TypeError):
        maya.grant(bot.actor.id, grant)  # type: ignore[call-arg]

    with httpx.Client(base_url=world.process.url) as client:
        response = client.post(
            f"/actors/{bot.actor.id}/grants",
            json={"grant": grant.model_dump(mode="json")},
            headers=mutating_headers(maya),
        )
    assert response.status_code == 422
    assert maya.permissions(bot.actor.id) == []


def test_revoking_an_unknown_actor_is_not_found() -> None:
    """A typo'd id is a missing subject, never a conflict."""
    with sp.local.sandbox(operator="maya") as world:
        operator = world.login()
        with pytest.raises(sp.NotFound):
            operator.revoke_actor("sp://actor/" + "0" * 32, reason="typo")
