"""An Agents SDK agent is recorded by its space's values, and a layer is saved from the version it was edited at.

ADR 0021: a workspace's members' agent, whose function tools refer
back to themselves, is configured, recorded and replayed like any runnable; and a form that saves a layer from a version
someone else has since moved is refused as stale, naming both versions, with nothing written. Two workspaces, always.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from agents import Agent, function_tool
from hypster import HP

import sp


class Client:
    """A live model client: the Host's, never a setting."""

    def __init__(self, key: str) -> None:
        self.key = key
        self._pool = threading.Lock()


@function_tool
def look_up(term: str) -> str:
    """Look a term up in the workspace's documents."""
    return term


def members_agent_space(hp: HP, *, client: Client) -> Agent:
    """A members' agent as a host builds one: an SDK agent with a function tool, on the Host's client."""
    model = hp.select(["gpt-5.4", "gpt-5.4-mini"], name="model", options_only=True)
    instructions = hp.text("Answer from the runbooks.", name="instructions")
    del client  # the Host's client reaches the agent's model in Helpdesk; this agent needs only its name
    return Agent(name="member", instructions=instructions, model=model, tools=[look_up])


@dataclass
class World:
    session: sp.Session
    atlas: sp.Scope
    beacon: sp.Scope
    agent: sp.RegisteredRunnable
    atlas_layer: sp.InstanceVersion


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    created = sp.init_gate(tmp_path / "world", operator="avery")
    opened = sp.open(tmp_path / "world")
    session = opened.login(created.credential)
    helpdesk = session.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk's own settings")
    atlas = session.scopes.create(parent=helpdesk, path="atlas", reason="Atlas")
    beacon = session.scopes.create(parent=helpdesk, path="beacon", reason="Beacon")
    agent = session.runnables.register("members-agent", space=members_agent_space, scope=sp.ROOT)
    session.layers.create(
        name="helpdesk.members-agent", scope=helpdesk, space="members-agent", overrides={"model": "gpt-5.4"},
        reason="Helpdesk's defaults",
    )
    atlas_layer = session.layers.create(
        name="atlas.members-agent", scope=atlas, space="members-agent",
        overrides={"instructions": "Answer from Atlas's procedures."}, reason="Atlas's instructions",
    )
    session.layers.create(
        name="beacon.members-agent", scope=beacon, space="members-agent", overrides={"model": "gpt-5.4-mini"},
        reason="Beacon's smaller model",
    )
    try:
        yield World(session, atlas, beacon, agent, atlas_layer)
    finally:
        opened.close()


def values(resolution: sp.Resolution) -> dict[str, object]:
    return {parameter.path: parameter.selected for parameter in resolution.parameters}


def test_an_agent_whose_tools_refer_to_themselves_is_recorded_by_its_values(world: World) -> None:
    client = Client("pre-prod's key")
    atlas = world.agent.configure(scope=world.atlas, resources={"client": client})
    beacon = world.agent.configure(scope=world.beacon, resources={"client": client})

    assert isinstance(atlas.runtime, Agent) and [tool.name for tool in atlas.runtime.tools] == ["look_up"]
    assert values(atlas.resolution) == {"model": "gpt-5.4", "instructions": "Answer from Atlas's procedures."}
    assert values(beacon.resolution) == {"model": "gpt-5.4-mini", "instructions": "Answer from the runbooks."}
    assert atlas.resolution.id != beacon.resolution.id
    # The same values build the same record, whichever objects the Host built.
    again = world.agent.configure(scope=world.atlas, resources={"client": Client("prod's key")})
    assert again.resolution.id == atlas.resolution.id
    # A keyless rebuild of the record states every recorded value, and the agent it builds reads them.
    rebuilt = world.agent.replay(atlas.resolution, resources={"client": client})
    assert rebuilt.resolution.id == atlas.resolution.id
    assert (rebuilt.runtime.model, rebuilt.runtime.instructions) == ("gpt-5.4", "Answer from Atlas's procedures.")


def test_a_layer_saved_from_a_version_that_moved_is_refused_and_nothing_is_written(world: World) -> None:
    edited = world.atlas_layer
    moved = world.session.layers.set(
        scope=world.atlas, space="members-agent", overrides={"instructions": "Answer briefly."},
        reason="one admin's save", expected=edited,
    )
    with pytest.raises(sp.StaleSubject) as stale:
        world.session.layers.set(
            scope=world.atlas, space="members-agent", overrides={"instructions": "Answer at length."},
            reason="another admin's save, from the version before", expected=edited.id,
        )
    assert (stale.value.pinned, stale.value.current) == (edited.id, moved.id)
    fold = world.agent.overrides(scope=world.atlas)
    assert fold.values["instructions"] == "Answer briefly." and fold.layers[-1] == moved.id
    # Beacon's layer never took part, and a save without a version still writes from the current one.
    assert world.agent.overrides(scope=world.beacon).values == {"model": "gpt-5.4-mini"}
    latest = world.session.layers.set(
        scope=world.atlas, space="members-agent", overrides={"instructions": "Answer at length."}, reason="a script",
    )
    assert world.agent.overrides(scope=world.atlas).layers[-1] == latest.id
    assert latest.version == moved.version + 1


def test_a_layer_saved_from_none_is_refused_and_leaving_the_version_out_writes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def save(**pin: object) -> sp.InstanceVersion:
        return world.session.layers.set(
            scope=world.atlas, space="members-agent", overrides={"instructions": "Answer briefly."},
            reason="a save", **pin,
        )

    with monkeypatch.context() as patched:
        patched.setattr(sp.Session, "_request", lambda *_args, **_kwargs: pytest.fail("a request was sent"))
        with pytest.raises(TypeError, match=r"expected=None.*leave it out"):
            save(expected=None)

    wire = {
        "scope": world.atlas.id, "space": "members-agent",
        "overrides": {"instructions": "Answer at length."}, "reason": "a save over the wire",
    }
    with pytest.raises(sp.SpError, match=r"422.*leave the field out"):
        world.session._request("POST", "/layers/set", json={**wire, "expected": None})
    assert world.agent.overrides(scope=world.atlas).layers[-1] == world.atlas_layer.id

    unbound = save()
    assert unbound.version == world.atlas_layer.version + 1
    over_the_wire = world.session._request("POST", "/layers/set", json=wire)
    assert world.agent.overrides(scope=world.atlas).layers[-1] == over_the_wire["id"]
    assert save(expected=over_the_wire["id"]).version == unbound.version + 2
    with pytest.raises(sp.StaleSubject):
        save(expected=unbound)


def test_a_session_reads_one_exact_versions_content_after_it_moved(world: World) -> None:
    edited = world.atlas_layer
    world.session.layers.set(
        scope=world.atlas, space="members-agent", overrides={"instructions": "Answer briefly."}, reason="a save",
    )
    assert world.session.content(edited) == {
        "space": "members-agent", "overrides": {"instructions": "Answer from Atlas's procedures."},
    }
    assert world.session.content(edited.id) == world.session.content(edited)


def _guide(world: World, name: str, text: str) -> sp.InstanceVersion:
    try:
        world.session.kind("guide")
    except sp.NotFound:
        world.session.register_kind(sp.KindManifest(kind="guide", family="document-payload"))
    return world.session.instances.create(kind="guide", name=name, content={"text": text}, scope=world.atlas,
                                          reason="a source's guide")


def test_parts_published_together_are_all_written_or_none(world: World) -> None:
    procedures, services = _guide(world, "atlas.PROC", "Procedures v1"), _guide(world, "atlas.SERV", "Services v1")
    layer = world.atlas_layer
    # One admin's form moved one of the three parts after another's form read them.
    moved = world.session.instances.select(procedures).publish(content={"text": "Procedures, admin A"}, reason="A")
    with pytest.raises(sp.StaleSubject) as stale:
        world.session.instances.publish_together(
            [
                (services, {"text": "Services, admin B"}),
                (layer, {"space": "members-agent", "overrides": {"instructions": "admin B"}}),
                (procedures, {"text": "Procedures, admin B"}),
            ],
            reason="admin B, from before A",
        )
    assert (stale.value.pinned, stale.value.current) == (procedures.id, moved.id)
    # Nothing of B's was written, not even the parts before the one that moved.
    assert world.session.instances.select("guide/atlas.SERV").content() == {"text": "Services v1"}
    assert world.agent.overrides(scope=world.atlas).layers[-1] == layer.id
    assert world.session.instances.select("guide/atlas.PROC").version.id == moved.id

    written = world.session.instances.publish_together(
        [
            (services, {"text": "Services, admin B"}),
            (layer, {"space": "members-agent", "overrides": {"instructions": "admin B"}}),
            (moved, {"text": "Procedures, admin B"}),
        ],
        reason="admin B, again from what is there now",
    )
    assert [version.version for version in written] == [2, 2, 3]
    assert world.session.instances.select("guide/atlas.SERV").content() == {"text": "Services, admin B"}
    assert world.agent.overrides(scope=world.atlas).values["instructions"] == "admin B"
    assert world.agent.overrides(scope=world.beacon).values == {"model": "gpt-5.4-mini"}
