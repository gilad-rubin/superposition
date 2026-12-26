"""A release seals what its runnables were built with (ADR 0026).

A release that sealed only layer versions would, when new code moved a default no layer set, let a production host's
keyless rebuild quietly build the new value. So a release seals each runnable's build record beside its layers, and a
rebuild, or a check of the release with a key, states every value that build recorded: a default the code moved stays
as sealed and is named, a setting new to the code takes its default and is named, one the code no longer reads is
dropped and named, and a sealed value the code refuses is refused by name.
"""

from __future__ import annotations

import importlib
import linecache
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

import sp
from sp.mint import rebuild_release

FIRST = '''
from dataclasses import dataclass

from hypster import HP


@dataclass(frozen=True)
class Reader:
    client: object
    model: str
    top_k: int
    style: str | None
    rerank: bool
    cache: str

    @property
    def input_signature(self) -> dict[str, str]:
        return {"question": "str"}


def cache_space(hp: HP) -> str:
    return hp.text("", name="component")


def reader_space(hp: HP, *, client: object) -> Reader:
    return Reader(
        client=client,
        model=hp.select(["gpt-5.4", "gpt-5.4-mini"], name="model", options_only=True),
        top_k=hp.int(5, name="top_k", min=1),
        style=hp.text("short", name="style"),
        rerank=False,
        # A value the code supplies beside a declared default: never a moved default.
        cache=hp.nest(cache_space, name="cache", values={"component": "reader"}),
    )
'''

#: A code deploy: `top_k`'s default moves from 5 to 7, `style` is retired, and `rerank` is a new setting.
DEPLOYED = FIRST.replace('hp.int(5, name="top_k", min=1)', 'hp.int(7, name="top_k", min=1)').replace(
    'style=hp.text("short", name="style")', "style=None"
).replace("rerank=False", 'rerank=hp.bool(True, name="rerank")')

#: A code deploy that refuses the default the release took: a `top_k` is now at most 4.
NARROWED = FIRST.replace('hp.int(5, name="top_k", min=1)', 'hp.int(3, name="top_k", min=1, max=4)')


@dataclass
class World:
    where: Path
    session: sp.Session
    atlas: sp.Scope
    beacon: sp.Scope
    code: Path


def deploy(world: World, source: str) -> ModuleType:
    """The Host's code, written where it is imported from; a second call is a code deploy."""
    path = world.code / "host_reader_code.py"
    path.write_text(source, encoding="utf-8")
    linecache.checkcache(str(path))
    if "host_reader_code" in sys.modules:
        return importlib.reload(sys.modules["host_reader_code"])
    return importlib.import_module("host_reader_code")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    code = tmp_path / "code"
    code.mkdir()
    monkeypatch.syspath_prepend(str(code))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    where = tmp_path / "world"
    created = sp.init_gate(where, operator="avery")
    opened = sp.open(where)
    session = opened.login(created.credential)
    helpdesk = session.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk's own settings")
    atlas = session.scopes.create(parent=helpdesk, path="atlas", reason="Atlas")
    beacon = session.scopes.create(parent=helpdesk, path="beacon", reason="Beacon")
    held = World(where, session, atlas, beacon, code)
    first = deploy(held, FIRST)
    session.runnables.register("reader", space=first.reader_space, scope=sp.ROOT)
    session.layers.create(
        name="atlas-reader", scope=atlas, space="reader", overrides={"model": "gpt-5.4-mini"}, reason="smaller"
    )
    try:
        yield held
    finally:
        sys.modules.pop("host_reader_code", None)
        opened.close()


HOST = {"client": object()}


def folded(resolution: sp.Resolution) -> list[str]:
    return [edge.target for edge in resolution.provenance if edge.relation == "folded-layer"]


def publish(world: World, built: sp.Configured, *, scope: sp.Scope | None = None) -> sp.Manifest:
    """Publish as a host does: the selection's layer versions sealed with the build of it, made live at the workspace."""
    scope = scope or world.atlas
    session = world.session
    release = session.releases.seal(
        "atlas-reader",
        {session.resolve(layer).subject: layer for layer in folded(built.resolution)},
        evidence={"checked": True},
        reason="publish",
        scope=scope,
        builds=[built],
    )
    proposal = session.propose_live(name="atlas-reader", release=release, evidence=["ok"], reason="live", scope=scope)
    session.decide(proposal, option="set-live", reason="checked")
    return release


def test_new_code_builds_the_release_as_sealed_and_names_what_moved(world: World) -> None:
    first = sys.modules["host_reader_code"]
    built = world.session.runnable("reader", space=first.reader_space).configure(scope=world.atlas, resources=HOST)
    release = publish(world, built)
    assert release.state["builds"] == {"reader": built.resolution.id}
    assert [edge.target for edge in release.provenance if edge.relation == "sealed-build"] == [built.resolution.id]

    # On the code it was sealed on, the rebuild is the sealed build, and nothing moved.
    with sp.read(world.where) as reading:
        same = reading.runnable("reader", space=first.reader_space).rebuild(reading.live("atlas-reader").release, resources=HOST)
    assert same.parameters == built.resolution.parameters and same.effective_fingerprint == built.resolution.effective_fingerprint
    assert same.moved is not None and not same.moved

    deployed = deploy(world, DEPLOYED)
    with sp.read(world.where) as reading:
        rebuilt = reading.runnable("reader", space=deployed.reader_space).rebuild(
            reading.live("atlas-reader").release, resources=HOST
        )
    runtime = rebuilt.runtime
    # The sealed default holds, the new setting takes its default, the layer's value holds, the retired one is gone.
    assert (runtime.model, runtime.top_k, runtime.style, runtime.rerank, runtime.cache) == (
        "gpt-5.4-mini", 5, None, True, "reader"
    )
    # The moved default is recorded as stated (the code no longer gives it); the rest as the sealed build had them.
    sources = {parameter.path: parameter.source for parameter in rebuilt.parameters}
    assert sources == {"model": "chosen", "top_k": "chosen", "rerank": "defaulted", "cache.component": "defaulted"}
    assert rebuilt.moved == sp.Moved(
        since=built.resolution.id,
        new={"rerank": True},
        defaults={"top_k": sp.MovedDefault(sealed=5, default=7)},
        retired={"style": "short"},
    )
    assert rebuilt.code_digest != built.resolution.code_digest

    # The check after the deploy, with a key: a new build record on the new code, the same values, naming what moved.
    checked = world.session.runnable("reader", space=deployed.reader_space).configure(release=release, resources=HOST)
    assert (checked.runtime.top_k, checked.runtime.rerank) == (5, True)
    assert checked.resolution.moved == rebuilt.moved
    assert checked.resolution.effective_fingerprint == rebuilt.effective_fingerprint
    assert "style" not in checked.resolution.submitted
    # Asked again on the same code, the same record: one per release, code and selection.
    again = world.session.runnable("reader", space=deployed.reader_space).configure(release=release, resources=HOST)
    assert again.resolution.id == checked.resolution.id

    # A draft built on the new code takes the new default: publishing it is how a workspace takes it.
    draft = world.session.runnable("reader", space=deployed.reader_space).configure(scope=world.atlas, resources=HOST)
    assert draft.runtime.top_k == 7 and draft.resolution.moved is None


def test_a_release_sealed_without_its_builds_still_follows_the_code_and_names_nothing(world: World) -> None:
    first = sys.modules["host_reader_code"]
    built = world.session.runnable("reader", space=first.reader_space).configure(scope=world.atlas, resources=HOST)
    release = world.session.releases.seal(
        "atlas-old", {"atlas-reader": folded(built.resolution)[0]}, evidence={}, reason="before builds",
        scope=world.atlas,
    )
    assert "builds" not in release.state
    deployed = deploy(world, DEPLOYED)
    with sp.read(world.where) as reading:
        rebuilt = reading.runnable("reader", space=deployed.reader_space).rebuild(release, resources=HOST)
    assert (rebuilt.runtime.top_k, rebuilt.moved) == (7, None)


def test_a_sealed_value_this_code_refuses_is_refused_by_name(world: World) -> None:
    first = sys.modules["host_reader_code"]
    built = world.session.runnable("reader", space=first.reader_space).configure(scope=world.atlas, resources=HOST)
    release = publish(world, built)
    narrowed = deploy(world, NARROWED)
    with sp.read(world.where) as reading, pytest.raises(sp.RebuildRefused) as refused:
        reading.runnable("reader", space=narrowed.reader_space).rebuild(release, resources=HOST)
    assert refused.value.release == release.id
    assert str(refused.value) == (
        f"release {release.id} of 'reader' no longer builds on this code: Parameter 'top_k': value 5 exceeds maximum "
        f"bound 4. Value must be in range [1, 4] (the release seals top_k=5 as the default its build "
        f"{built.resolution.id} took); seal a new release from a draft this code builds"
    )


def test_the_host_states_nothing_its_release_build_recorded_otherwise(world: World) -> None:
    first = sys.modules["host_reader_code"]
    built = world.session.runnable("reader", space=first.reader_space).configure(scope=world.atlas, resources=HOST)
    release = publish(world, built)
    with sp.read(world.where) as reading, pytest.raises(sp.Conflict, match="'top_k' is owned by the build release"):
        reading.runnable("reader", space=first.reader_space).rebuild(release, values={"top_k": 9}, resources=HOST)


def test_the_gate_mints_a_release_build_only_with_the_values_its_sealed_build_recorded(world: World) -> None:
    """A client that skips the sealed values (as a rebuild did before) is refused at the Gate."""
    first = sys.modules["host_reader_code"]
    built = world.session.runnable("reader", space=first.reader_space).configure(scope=world.atlas, resources=HOST)
    release = publish(world, built)
    deployed = deploy(world, DEPLOYED)
    runnable = world.session.runnable("reader", space=deployed.reader_space)
    fold = runnable.release_fold(release)
    _runtime, draft, _moved = rebuild_release(deployed.reader_space, release, fold, runnable="reader", resources=HOST)
    # Refused as every mint the Gate re-derives and disagrees with (test_layers_and_cascade).
    with pytest.raises(sp.AuthorizationRefused, match=r"must hold the values its sealed build .* recorded: \['top_k'\] differ"):
        world.session._mint_resolution(draft.model_dump(mode="json"), folded_layers=fold.layers, release=release.id)


def test_a_release_seals_only_builds_of_exactly_what_it_seals(world: World) -> None:
    session = world.session
    first = sys.modules["host_reader_code"]
    reader = session.runnable("reader", space=first.reader_space)
    built = reader.configure(scope=world.atlas, resources=HOST)
    layer = folded(built.resolution)[0]

    def seal(*builds: object, scope: sp.Scope = world.atlas) -> sp.Manifest:
        return session.releases.seal("atlas-reader", {"atlas-reader": layer}, evidence={}, reason="publish",
                                     scope=scope, builds=builds)

    tried = reader.configure(scope=world.atlas, trial={"top_k": 9}, resources=HOST)
    with pytest.raises(sp.Conflict, match=r"tried \['top_k'\]: a trial is never sealed into a release"):
        seal(tried)
    with pytest.raises(sp.Conflict, match="seals two builds of 'reader'"):
        seal(built, built.resolution.id)
    elsewhere = reader.configure(scope=world.beacon, resources=HOST)
    with pytest.raises(sp.Conflict, match="is not a build of what release 'atlas-reader' seals"):
        seal(elsewhere)
    # A Save after the build: the build folds the layer's earlier version, the release seals its newer one.
    later = session.layers.set(scope=world.atlas, space="reader", overrides={"model": "gpt-5.4"}, reason="bigger")
    with pytest.raises(sp.Conflict, match="is not a build of what release 'atlas-reader' seals"):
        session.releases.seal("atlas-reader", {"atlas-reader": later.id}, evidence={}, reason="publish",
                              scope=world.atlas, builds=[built])
    with pytest.raises(sp.Conflict, match="a release seals build records"):
        seal(layer)
    assert seal(built).state["builds"] == {"reader": built.resolution.id}
