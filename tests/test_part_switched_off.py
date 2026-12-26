"""A part that is switched off keeps its saved settings, and a build still belongs to its scope."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from hypster import HP

import sp

SKIPPABLE = ("agent.search.max_pages", "agent.search.mode")


@dataclass(frozen=True)
class Agent:
    tools: tuple[str, ...]
    max_pages: int | None
    seconds: int

    @property
    def input_signature(self) -> dict[str, str]:
        return {"question": "str"}


def search_space(hp: HP) -> int:
    hp.select(["words", "vectors"], default="words", name="mode", options_only=True)
    return hp.int(10, name="max_pages", min=1, max=50)


def tools_space(hp: HP) -> Agent:
    tools = hp.multi_select(["search", "note"], default=["search", "note"], name="tools", options_only=True)
    max_pages = hp.nest(search_space, name="search") if "search" in tools else None
    return Agent(tuple(tools), max_pages, hp.int(30, name="seconds", min=1))


def agent_space(hp: HP) -> Agent:
    return hp.nest(tools_space, name="agent")


@dataclass
class World:
    where: Path
    session: sp.Session
    desk: sp.Scope
    agent: sp.RegisteredRunnable
    admin: sp.Session


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    created = sp.init_gate(tmp_path / "world", operator="avery")
    opened = sp.open(tmp_path / "world")
    session = opened.login(created.credential)
    helpdesk = session.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk's own settings")
    desk = session.scopes.create(parent=helpdesk, path="desk", reason="one variant")
    agent = session.runnables.register("agent", space=agent_space, scope=sp.ROOT)
    session.layers.create(
        name="helpdesk-agent", scope=helpdesk, space="agent", overrides={"agent.search.max_pages": 7}, reason="Helpdesk's"
    )
    session.layers.create(
        name="desk-agent", scope=desk, space="agent",
        overrides={"agent.search.mode": "vectors", "agent.tools": ["note"]}, reason="no search here",
    )
    minted = session.actors.add(
        name="noa", kind="human", reason="the desk's own admin",
        grants=[
            sp.Grant(act=act, scope_id=desk.id, effect="perform")
            for act in ("resolutions.mint", "layers.set", "releases.seal")
        ],
    )
    try:
        yield World(tmp_path / "world", session, desk, agent, opened.login(minted.credential))
    finally:
        opened.close()


def layers_of(resolution: sp.Resolution) -> list[str]:
    return [edge.target for edge in resolution.provenance if edge.relation == "folded-layer"]


def seal(world: World, *builds: sp.Configured) -> sp.Manifest:
    fold = world.agent.overrides(scope=world.desk)
    return world.admin.releases.seal(
        "desk", {f"layer-{at}": layer for at, layer in enumerate(fold.layers)}, evidence={}, reason="publish",
        scope=world.desk, builds=builds,
    )


def test_a_desks_admin_builds_keeps_and_seals_with_a_part_off(world: World) -> None:
    ours = world.admin.runnable("agent", space=agent_space)
    built = ours.configure(scope=world.desk, trial={"agent.seconds": 60}, retirable=SKIPPABLE)
    record = built.resolution
    assert built.runtime == Agent(("note",), None, 60)
    assert record.scope_id == world.desk.id
    assert layers_of(record) == world.agent.overrides(scope=world.desk).layers and len(layers_of(record)) == 2
    assert record.submitted == {"agent.tools": ["note"], "agent.seconds": 60}
    assert {path: each["value"] for path, each in record.folded.items()} == {
        "agent.search.max_pages": 7, "agent.search.mode": "vectors", "agent.tools": ["note"],
    }
    assert world.agent.replay(record).runtime == built.runtime

    held = world.agent.overrides(scope=world.desk)
    world.admin.layers.set(
        scope=world.desk, space="agent", reason="kept",
        overrides={"agent.search.mode": "vectors", "agent.tools": ["note"], **record.trial},
    )
    assert world.agent.overrides(scope=world.desk).values == {**held.values, "agent.seconds": 60}
    release = seal(world, ours.configure(scope=world.desk, retirable=SKIPPABLE))
    with sp.read(world.where) as reading:
        rebuilt = reading.runnable("agent", space=agent_space).rebuild(release, retirable=SKIPPABLE)
    assert rebuilt.runtime == Agent(("note",), None, 60) and not rebuilt.moved


def test_a_build_with_the_part_on_is_the_build_it_was_before(world: World) -> None:
    on = {"agent.tools": ["search", "note"]}
    plain = world.agent.configure(scope=world.desk, trial=on)
    named = world.agent.configure(scope=world.desk, trial=on, retirable=SKIPPABLE)
    assert named.runtime == Agent(("search", "note"), 7, 30)
    assert named.resolution.state == plain.resolution.state


@pytest.mark.parametrize(
    "trial",
    [{"agent.search.max_pages": 15}, {"agent.search": {"max_pages": 15}}],
    ids=["by its path", "as a mapping"],
)
def test_a_tried_value_is_never_skipped(world: World, trial: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="agent.search"):
        world.agent.configure(scope=world.desk, trial=trial, retirable=SKIPPABLE)


def test_a_value_nobody_named_is_still_refused(world: World) -> None:
    with pytest.raises(ValueError, match="agent.search.mode"):
        world.agent.configure(scope=world.desk, retirable=["agent.search.max_pages"])
    with pytest.raises(ValueError, match="agent.secnods"):
        world.agent.configure(scope=world.desk, values={"agent.secnods": 5}, retirable=SKIPPABLE)


@pytest.mark.parametrize("with_build", [True, False], ids=["its build sealed", "layers alone"])
def test_a_release_whose_layer_states_a_part_it_switches_off_rebuilds(world: World, with_build: bool) -> None:
    builds = [world.agent.configure(scope=world.desk, retirable=SKIPPABLE)] if with_build else []
    release = seal(world, *builds)
    with sp.read(world.where) as reading:
        agent = reading.runnable("agent", space=agent_space)
        with pytest.raises(sp.RebuildRefused, match="agent.search"):
            agent.rebuild(release)
        assert agent.rebuild(release, retirable=SKIPPABLE).runtime == Agent(("note",), None, 30)
    checked = world.agent.configure(release=release, retirable=SKIPPABLE)
    assert checked.runtime == Agent(("note",), None, 30) and checked.resolution.scope_id == world.desk.id


def test_the_gate_takes_no_mint_that_hides_a_layers_value_it_read(world: World) -> None:
    built = world.agent.configure(scope=world.desk, trial={"agent.tools": ["search"]}, retirable=SKIPPABLE).resolution
    draft = {key: value for key, value in built.state.items() if key != "folded"}
    draft["submitted"] = {path: value for path, value in built.submitted.items() if path != "agent.search.max_pages"}
    with pytest.raises(sp.AuthorizationRefused, match="'agent.search.max_pages' must be minted with its folded value"):
        world.session._mint_resolution(draft, scope=world.desk.id, folded_layers=layers_of(built))
