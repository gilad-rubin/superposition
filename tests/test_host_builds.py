"""A runnable built for a scope with the Host's live parts.

The Host's resources (model clients, lanes, an opened corpus) reach the runtime and never the record; the layers' read
is public and is what configure builds with; a trial value is recorded as a trial; and a reader with no key (a
production host) rebuilds a sealed release as the build of that selection, or refuses, naming what this code no longer takes.
Two workspaces, always.
"""

from __future__ import annotations

import importlib
import json
import linecache
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest
from hypster import HP

import sp


class Client:
    """A live model client: its key and its connection pool are the Host's, never a setting."""

    def __init__(self, key: str) -> None:
        self.key = key
        self._pool = threading.Lock()


class Lane:
    """One provider quota's lane, shared by every workspace."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self._turns = threading.Semaphore(4)


@dataclass(frozen=True)
class Answerer:
    client: Client
    lane: Lane
    model: str
    top_k: int

    @property
    def input_signature(self) -> dict[str, str]:
        return {"question": "str"}


def answerer_space(hp: HP, *, client: Client, lanes: dict[str, Lane]) -> Answerer:
    return Answerer(
        client=client,
        lane=lanes["openai"],
        model=hp.select(["gpt-5.4", "gpt-5.4-mini"], name="model", options_only=True),
        top_k=hp.int(5, name="top_k", min=1),
    )


@dataclass(frozen=True)
class Members:
    client: Client
    instructions: sp.InstanceVersion
    max_turns: int

    @property
    def input_signature(self) -> dict[str, str]:
        return {"question": "str"}


def members_space(hp: HP, instructions: sp.InstanceVersion, *, client: Client) -> Members:
    """The members' agent: its instructions are content, bound by version; its client is the Host's."""
    return Members(client=client, instructions=instructions, max_turns=hp.int(6, name="max_turns", min=1))


def parts(key: str = "pre-prod's key") -> dict[str, object]:
    """What a server builds once at startup and hands every workspace's build."""
    return {"client": Client(key), "lanes": {"openai": Lane("openai")}}


@dataclass
class Workspaces:
    where: Path
    session: sp.Session
    helpdesk: sp.Scope
    atlas: sp.Scope
    beacon: sp.Scope
    answerer: sp.RegisteredRunnable
    helpdesk_layer: sp.InstanceVersion
    atlas_layer: sp.InstanceVersion


@pytest.fixture
def workspaces(tmp_path: Path) -> Iterator[Workspaces]:
    """Helpdesk's settings at its own scope, each workspace's layer over them: Atlas reads more pages, Beacon runs
    the smaller model."""
    where = tmp_path / "world"
    created = sp.init_gate(where, operator="avery")
    world = sp.open(where)
    session = world.login(created.credential)
    helpdesk = session.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk's own settings")
    atlas = session.scopes.create(parent=helpdesk, path="atlas", reason="Atlas")
    beacon = session.scopes.create(parent=helpdesk, path="beacon", reason="Beacon")
    answerer = session.runnables.register("answerer", space=answerer_space, scope=sp.ROOT)
    helpdesk_layer = session.layers.create(
        name="helpdesk-answerer", scope=helpdesk, space="answerer", overrides={"model": "gpt-5.4", "top_k": 5},
        reason="Helpdesk's defaults",
    )
    atlas_layer = session.layers.create(
        name="atlas-answerer", scope=atlas, space="answerer", overrides={"top_k": 8}, reason="Atlas reads more",
    )
    session.layers.create(
        name="beacon-answerer", scope=beacon, space="answerer", overrides={"model": "gpt-5.4-mini"},
        reason="Beacon's smaller model",
    )
    try:
        yield Workspaces(where, session, helpdesk, atlas, beacon, answerer, helpdesk_layer, atlas_layer)
    finally:
        world.close()


def values(resolution: sp.Resolution) -> dict[str, object]:
    return {parameter.path: parameter.selected for parameter in resolution.parameters}


def folded_layers(resolution: sp.Resolution) -> list[str]:
    return [edge.target for edge in resolution.provenance if edge.relation == "folded-layer"]


def test_resources_reach_the_runtime_and_never_the_record(workspaces: Workspaces) -> None:
    server = parts()
    atlas = workspaces.answerer.configure(scope=workspaces.atlas, resources=server)
    beacon = workspaces.answerer.configure(scope=workspaces.beacon, resources=server)

    # Each workspace's runtime holds the server's own live objects, shared, with its own values.
    assert atlas.runtime.client is server["client"] and beacon.runtime.client is server["client"]
    assert atlas.runtime.lane is server["lanes"]["openai"]  # type: ignore[index]
    assert (atlas.runtime.model, atlas.runtime.top_k) == ("gpt-5.4", 8)
    assert (beacon.runtime.model, beacon.runtime.top_k) == ("gpt-5.4-mini", 5)
    assert values(atlas.resolution) == {"model": "gpt-5.4", "top_k": 8}
    assert values(beacon.resolution) == {"model": "gpt-5.4-mini", "top_k": 5}

    # Another server's objects (another key, another pool) give the same record at the same address.
    elsewhere = workspaces.answerer.configure(scope=workspaces.atlas, resources=parts("prod's key"))
    assert elsewhere.runtime.client.key == "prod's key"
    assert elsewhere.resolution.id == atlas.resolution.id
    assert "pre-prod's key" not in json.dumps(atlas.resolution.model_dump(mode="json"))
    assert sorted(atlas.resolution.state) == [
        "branches", "chosen", "code_digest", "configured_behavior_digest", "defaulted", "effective_fingerprint",
        "folded", "parameters", "runnable", "submitted",
    ]


def test_a_resource_is_a_live_object_the_space_names(workspaces: Workspaces) -> None:
    with pytest.raises(TypeError, match=r"required resources \['lanes'\] are missing"):
        workspaces.answerer.configure(scope=workspaces.atlas, resources={"client": Client("k")})
    with pytest.raises(TypeError, match=r"unknown resources \['corpus'\]"):
        workspaces.answerer.configure(scope=workspaces.atlas, resources={**parts(), "corpus": object()})
    with pytest.raises(TypeError, match="resource 'client' is a str, not a live object"):
        workspaces.answerer.configure(scope=workspaces.atlas, resources={**parts(), "client": "sk-123"})


def test_the_overrides_read_is_what_configure_builds_with(workspaces: Workspaces) -> None:
    for workspace in (workspaces.atlas, workspaces.beacon):
        read = workspaces.answerer.overrides(scope=workspace)
        built = workspaces.answerer.configure(scope=workspace, resources=parts()).resolution
        assert read.values == {field: entry["value"] for field, entry in built.folded.items()}
        assert read.values == values(built)
        assert read.sources == {field: entry["layer"] for field, entry in built.folded.items()}
        assert read.layers == folded_layers(built)
    atlas = workspaces.answerer.overrides(scope=workspaces.atlas)
    assert atlas.values == {"model": "gpt-5.4", "top_k": 8}
    assert atlas.sources == {"model": workspaces.helpdesk_layer.address, "top_k": workspaces.atlas_layer.address}
    assert atlas.layers == [workspaces.helpdesk_layer.id, workspaces.atlas_layer.id]


def test_a_trial_overrides_a_layer_for_one_build_and_is_recorded_as_one(workspaces: Workspaces) -> None:
    committed = workspaces.answerer.configure(scope=workspaces.atlas, resources=parts()).resolution
    tried = workspaces.answerer.configure(scope=workspaces.atlas, resources=parts(), trial={"top_k": 12})

    assert tried.runtime.top_k == 12
    assert tried.resolution.trial == {"top_k": 12}
    assert tried.resolution.provenance_of("top_k") == "trial"
    assert tried.resolution.provenance_of("model") == f"folded:{workspaces.helpdesk_layer.address}"
    # The layer's committed value stays on the record beside the value tried.
    assert tried.resolution.folded["top_k"] == {"value": 8, "layer": workspaces.atlas_layer.address}
    assert tried.resolution.id != committed.id

    # Nothing committed moved: the layer still says 8, and a build without a trial is the committed one, unmarked.
    assert workspaces.answerer.overrides(scope=workspaces.atlas).values["top_k"] == 8
    plain = workspaces.answerer.configure(scope=workspaces.atlas, resources=parts()).resolution
    assert plain.id == committed.id
    assert "trial" not in plain.state and plain.trial == {}
    assert plain.provenance_of("top_k") == f"folded:{workspaces.atlas_layer.address}"

    # The other workspace never sees it.
    assert workspaces.answerer.configure(scope=workspaces.beacon, resources=parts()).runtime.top_k == 5

    # A layer's value is overridden only by a trial, and a value is stated or tried, never both.
    with pytest.raises(sp.Conflict, match="owned by the cascade"):
        workspaces.answerer.configure(scope=workspaces.atlas, resources=parts(), values={"top_k": 12})
    with pytest.raises(TypeError, match="both stated in values= and tried in trial="):
        workspaces.answerer.configure(resources=parts(), values={"top_k": 3}, trial={"top_k": 4})


def publish(session: sp.Session, scope: sp.Scope, name: str, versions: list[str]) -> sp.Manifest:
    """Publish as a host does: the selection's exact versions sealed at the workspace's scope, each under its part's name,
    and made live there."""
    release = session.releases.seal(
        name, {session.resolve(version).subject: version for version in versions}, evidence={"checked": True},
        reason="publish", scope=scope,
    )
    proposal = session.propose_live(name=name, release=release, evidence=["checked"], reason="make live", scope=scope)
    session.decide(proposal, option="set-live", reason="checked")
    return release


def test_a_keyless_reader_rebuilds_a_sealed_release_as_its_build_and_a_later_default_does_not_move_it(
    workspaces: Workspaces,
) -> None:
    session = workspaces.session
    scopes = {"atlas": workspaces.atlas, "beacon": workspaces.beacon}
    builds = {name: workspaces.answerer.configure(scope=scope, resources=parts()) for name, scope in scopes.items()}
    releases = {
        name: publish(session, scopes[name], name, folded_layers(built.resolution)) for name, built in builds.items()
    }

    # After the seal, Helpdesk's own layer moves every workspace (a smaller model, more pages) and Atlas's its own:
    # a new build follows them.
    moved = [
        session.layers.set(
            scope=workspaces.helpdesk, space="answerer", overrides={"model": "gpt-5.4-mini", "top_k": 6},
            reason="a cheaper model for everyone",
        ).id,
        session.layers.set(scope=workspaces.atlas, space="answerer", overrides={"top_k": 3}, reason="fewer").id,
    ]
    now = {name: workspaces.answerer.configure(scope=scope, resources=parts()).runtime for name, scope in scopes.items()}
    assert {name: (runtime.model, runtime.top_k) for name, runtime in now.items()} == {
        "atlas": ("gpt-5.4-mini", 3), "beacon": ("gpt-5.4-mini", 6),
    }

    prod = parts("prod's key")
    with sp.read(workspaces.where) as reading:
        answerer = reading.runnable("answerer", space=answerer_space)
        rebuilt = {name: answerer.rebuild(reading.live(name).release, resources=prod) for name in scopes}
        # The Host states only what no sealed layer owns.
        with pytest.raises(sp.Conflict, match="'top_k' is owned by the cascade"):
            answerer.rebuild(releases["atlas"], values={"top_k": 12}, resources=prod)

    assert {name: (again.runtime.model, again.runtime.top_k) for name, again in rebuilt.items()} == {
        "atlas": ("gpt-5.4", 8), "beacon": ("gpt-5.4-mini", 5),
    }
    for name, built in builds.items():
        record, again = built.resolution, rebuilt[name]
        # The release, rebuilt, is the build record of that selection: the same layer versions, each field from the
        # same version, the same values, the same code and the same effective build. Only the stamp is missing.
        assert again.release.id == releases[name].id
        assert again.layers == folded_layers(record)
        assert again.folded == record.folded
        assert again.parameters == record.parameters
        assert (again.code_digest, again.effective_fingerprint) == (record.code_digest, record.effective_fingerprint)
        assert not set(moved) & set(again.layers)
        assert again.runtime.client is prod["client"]


def test_a_check_of_a_sealed_release_builds_exactly_the_seal_and_records_it(workspaces: Workspaces) -> None:
    """A host's release check: pre-prod builds what a sealed release holds with its own key and keeps
    the build record, so the check's run names one record and a worker anywhere replays it. The fold is the
    release's, so a layer moved after the seal moves neither the build nor its record."""
    session = workspaces.session
    scopes = {"atlas": workspaces.atlas, "beacon": workspaces.beacon}
    builds = {name: workspaces.answerer.configure(scope=scope, resources=parts()) for name, scope in scopes.items()}
    releases = {
        name: publish(session, scopes[name], name, folded_layers(built.resolution)) for name, built in builds.items()
    }
    moved = session.layers.set(
        scope=workspaces.helpdesk, space="answerer", overrides={"model": "gpt-5.4-mini", "top_k": 6},
        reason="a cheaper model for everyone",
    ).id

    checked = {name: workspaces.answerer.configure(release=release, resources=parts()) for name, release in releases.items()}

    assert {name: (built.runtime.model, built.runtime.top_k) for name, built in checked.items()} == {
        "atlas": ("gpt-5.4", 8), "beacon": ("gpt-5.4-mini", 5),
    }
    for name, built in builds.items():
        record = checked[name].resolution
        # The build record of that selection: the release's scope, the layer versions it seals, the same values.
        assert record.id != built.resolution.id
        assert folded_layers(record) == folded_layers(built.resolution) and moved not in folded_layers(record)
        assert record.folded == built.resolution.folded and values(record) == values(built.resolution)
        assert workspaces.answerer.release_fold(releases[name]).layers == folded_layers(record)
        assert [edge.target for edge in record.provenance if edge.relation == "built-from-release"] == [releases[name].id]
        assert record.scope_id == scopes[name].id
        assert values(workspaces.answerer.replay(record, resources=parts()).resolution) == values(record)
    with pytest.raises(TypeError, match="no scope= or trial="):
        workspaces.answerer.configure(release=releases["atlas"], scope=workspaces.atlas)
    with pytest.raises(TypeError, match="no scope= or trial="):
        workspaces.answerer.configure(release=releases["atlas"], trial={"top_k": 9})
    with pytest.raises(sp.Conflict, match="'top_k' is owned by the cascade"):
        workspaces.answerer.configure(release=releases["atlas"], values={"top_k": 12})


def test_a_rebuild_binds_only_the_content_its_release_seals(workspaces: Workspaces) -> None:
    session = workspaces.session
    session.register_kind(sp.KindManifest(kind="instructions", family="document-payload"))
    sealed = session.instances.create(
        kind="instructions", name="atlas-agent", content={"text": "answer from the runbooks"},
        scope=workspaces.atlas, reason="the agent's instructions",
    )
    session.runnables.register("members", space=members_space, scope=sp.ROOT)
    built = session.runnable("members", space=members_space).configure(
        scope=workspaces.atlas, uses={"instructions": sealed}, resources={"client": Client("k")}
    )
    release = publish(session, workspaces.atlas, "atlas-members", [sealed.id, *folded_layers(built.resolution)])
    later = session.instances.select("instructions/atlas-agent").publish(
        content={"text": "answer in one line"}, reason="shorter answers"
    )

    with sp.read(workspaces.where) as reading:
        members = reading.runnable("members", space=members_space)
        rebuilt = members.rebuild(release, uses={"instructions": "atlas-agent"}, resources={"client": Client("p")})
        with pytest.raises(sp.RebuildRefused, match=r"seals no 'atlas-rubric' \(uses\['instructions'\]\)"):
            members.rebuild(release, uses={"instructions": "atlas-rubric"}, resources={"client": Client("p")})

    assert rebuilt.runtime.instructions.id == sealed.id != later.id
    assert rebuilt.uses == built.resolution.uses == {"instructions": sealed.id}
    assert rebuilt.effective_fingerprint == built.resolution.effective_fingerprint
    # A check of the release, recorded, binds the same content by the release's material name.
    checked = session.runnable("members", space=members_space).configure(
        release=release, uses={"instructions": "atlas-agent"}, resources={"client": Client("k")}
    )
    assert checked.runtime.instructions.id == sealed.id and checked.resolution.uses == {"instructions": sealed.id}
    with pytest.raises(TypeError, match="by its name"):
        session.runnable("members", space=members_space).configure(
            release=release, uses={"instructions": later}, resources={"client": Client("k")}
        )


def test_a_release_with_two_versions_of_one_layer_gives_no_one_build(workspaces: Workspaces) -> None:
    later = workspaces.session.layers.set(
        scope=workspaces.atlas, space="answerer", overrides={"top_k": 3}, reason="fewer pages"
    )
    release = workspaces.session.releases.seal(
        "atlas", {"then": workspaces.atlas_layer.id, "now": later.id}, evidence={}, reason="a wrong seal",
        scope=workspaces.atlas,
    )
    with sp.read(workspaces.where) as reading, pytest.raises(sp.Conflict, match="seals two layers of 'answerer'"):
        reading.runnable("answerer", space=answerer_space).rebuild(release, resources=parts())


SPACE_SOURCE = '''
from dataclasses import dataclass

from hypster import HP


@dataclass(frozen=True)
class Routing:
    client: object
    threshold: int

    @property
    def input_signature(self) -> dict[str, str]:
        return {{"question": "str"}}


def routing_space(hp: HP, *, client: object) -> Routing:
    return Routing(client=client, threshold=hp.int(2, name="threshold", max={most}))
'''


def _space_module(folder: Path, most: int) -> ModuleType:
    """The Host's code, written where it is imported from; a second call is a code deploy."""
    path = folder / "host_routing_code.py"
    path.write_text(SPACE_SOURCE.format(most=most), encoding="utf-8")
    linecache.checkcache(str(path))
    if "host_routing_code" in sys.modules:
        return importlib.reload(sys.modules["host_routing_code"])
    return importlib.import_module("host_routing_code")


def test_a_release_this_code_refuses_is_refused_by_name_and_a_new_release_is_the_way_forward(
    workspaces: Workspaces, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = tmp_path / "code"
    code.mkdir()
    monkeypatch.syspath_prepend(str(code))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    session, atlas = workspaces.session, workspaces.atlas
    host = {"client": Client("k")}
    first = _space_module(code, most=9)
    try:
        session.runnables.register("routing", space=first.routing_space, scope=sp.ROOT)
        layer = session.layers.create(
            name="atlas-routing", scope=atlas, space="routing", overrides={"threshold": 7}, reason="Atlas waits longer"
        )
        built = session.runnable("routing", space=first.routing_space).configure(scope=atlas, resources=host)
        release = publish(session, atlas, "atlas-routing", folded_layers(built.resolution))
        assert built.runtime.threshold == 7

        deployed = _space_module(code, most=5)  # a code deploy: a threshold is now at most 5
        with sp.read(workspaces.where) as reading:
            routing = reading.runnable("routing", space=deployed.routing_space)
            with pytest.raises(sp.RebuildRefused) as refused:
                routing.rebuild(reading.live("atlas-routing").release, resources=host)
        assert refused.value.release == release.id
        assert str(refused.value) == (
            f"release {release.id} of 'routing' no longer builds on this code: Parameter 'threshold': value 7 exceeds "
            f"maximum bound 5 (the release seals threshold=7 from {layer.address}); seal a new release from a draft "
            "this code builds"
        )

        # The way forward: pre-prod saves a value this code takes and publishes again; prod rebuilds that release, and
        # it is the build pre-prod makes of the same selection on the same code.
        session.layers.set(scope=atlas, space="routing", overrides={"threshold": 4}, reason="at most 5 now")
        fresh = session.runnable("routing", space=deployed.routing_space).configure(scope=atlas, resources=host)
        again = publish(session, atlas, "atlas-routing", folded_layers(fresh.resolution))
        with sp.read(workspaces.where) as reading:
            rebuilt = reading.runnable("routing", space=deployed.routing_space).rebuild(
                reading.live("atlas-routing").release, resources=host
            )
        assert (rebuilt.release.id, rebuilt.runtime.threshold) == (again.id, 4)
        assert (rebuilt.code_digest, rebuilt.effective_fingerprint) == (
            fresh.resolution.code_digest, fresh.resolution.effective_fingerprint
        )
        assert rebuilt.code_digest != built.resolution.code_digest
    finally:
        sys.modules.pop("host_routing_code", None)


def test_explore_takes_the_hosts_resources(workspaces: Workspaces) -> None:
    workspaces.session.register_kind(sp.KindManifest(kind="instructions", family="document-payload"))
    instructions = workspaces.session.instances.create(
        kind="instructions", name="atlas-agent", content={"text": "answer from the runbooks"},
        scope=workspaces.atlas, reason="the agent's instructions",
    )
    explored = workspaces.answerer.explore(instructions, resources=parts())
    assert {parameter.path: parameter.options for parameter in explored.parameters} == {
        "model": ["gpt-5.4", "gpt-5.4-mini"],
        "top_k": None,
    }
