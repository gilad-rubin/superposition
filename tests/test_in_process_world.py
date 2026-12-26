"""Two doors to one Gate: the same world verbs over loopback and in-process.

``sp.connect(url)`` reaches a gate process over a socket; ``sp.open(data_dir)``
hosts the SAME FastAPI app in this process and reaches it through an ASGI
call. One test body runs over both, because "same door minus the transport"
is a claim only a shared body can keep honest: same route dependencies, same
idempotency middleware, same AARP envelope, same typed refusals.

The falsifier is the absence a socket cannot prove by probing: there is no
port to probe. So the in-process door must (a) call itself ``in-process`` in
its url and repr and (b) never reach for a port at all — ``sp.local._free_port``
is monkeypatched to explode while the in-process world is built.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request

import sp
from sp.gate import create_app as create_core_app, init_gate
from sp.local import InProcessGateServer
from sp.records import KindManifest, RecordFilter

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Door:
    """One transport-shaped way into a freshly bootstrapped handbook world."""

    transport: str
    world: sp.World
    credential: sp.Credential


def _refuse_a_port(*arguments: object, **keywords: object) -> int:
    raise AssertionError(
        "the in-process door asked for a TCP port; it must never open one"
    )


@pytest.fixture(params=["loopback", "in-process"])
def door(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    gate_server: InProcessGateServer,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Door]:
    # Both doors mount the same composition the suite runs everywhere else.
    from projects.handbook_demo.gate import create_app

    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    if request.param == "loopback":
        mount = gate_server.mount(data_dir)
        world = sp.connect(mount.url)
        try:
            yield Door("loopback", world, bootstrap.credential)
        finally:
            world.close()
            mount.terminate()
            mount.wait(timeout=10)
    else:
        monkeypatch.setattr(sp.local, "_free_port", _refuse_a_port)
        world = sp.open(data_dir, app_factory=create_app)
        try:
            yield Door("in-process", world, bootstrap.credential)
        finally:
            world.close()


def test_the_gate_answers_the_same_through_both_doors(door: Door) -> None:
    """One body, two transports: authority, records, and refusals unchanged."""
    world = door.world
    session = world.login(door.credential)
    assert session.me.name == "maya"
    assert session.me.channel == "bearer"

    # Authentication still refuses at login, never on the tenth call.
    with pytest.raises(sp.AuthenticationError):
        world.login(sp.Credential("sp_ak_not-a-real-key"))

    # Scopes: a gated write, then the listing that must show it.
    desk = session.scopes.create(
        parent=sp.ROOT, path="desk", reason="two-door witness"
    )
    assert desk.display_path == "/desk"
    assert "/desk" in [scope.display_path for scope in session.scopes.list()]

    # Content birth, then an explicit next version, then the whole history.
    # The seeded ``test-set`` kind is config-backed, so a content-backed
    # instance needs a document-payload kind — registering it is one more
    # gated act both doors must carry.
    session.register_kind(KindManifest(kind="definition", family="document-payload"))
    born = session.instances.create(
        kind="definition",
        name="two-door-set",
        content={"cases": ["first"]},
        reason="record the two-door definition",
        scope=sp.ROOT,
    )
    handle = session.instances.select(born)
    published = handle.publish(
        content={"cases": ["first", "second"]},
        reason="advance the two-door definition",
    )
    assert published.id != born.id
    assert [version.id for version in handle.history()] == [born.id, published.id]
    assert handle.content() == {"cases": ["first"]}  # the handle stays pinned
    current = session.instances.select(sp.format_address("definition", "two-door-set"))
    assert current.pin == published.id
    assert current.content() == {"cases": ["first", "second"]}

    # A refused act: an actor minted with zero grants writes nothing.
    powerless = session.actors.add(
        name="zero", kind="agent", grants=[], reason="two-door powerless actor"
    )
    with pytest.raises(sp.AuthorizationRefused) as refused:
        world.login(powerless.credential).scopes.create(
            parent=sp.ROOT, path="never", reason="powerless actor writes"
        )
    assert "act 'scopes.create'" in str(refused.value)
    assert "missing perform grant" in str(refused.value)
    assert "/never" not in [scope.display_path for scope in session.scopes.list()]

    # THE read primitive over the spine both doors appended to.
    manifests = session.query(RecordFilter(record="manifest"))
    assert manifests.count == len(manifests.records)
    assert manifests.next_cursor is None
    assert (
        session.query(RecordFilter(record="manifest", role="instance-version")).count
        == 2
    )

    # Seal the exact version, propose it live, decide it, read it back.
    release = session.releases.seal(
        "two-door",
        {"set": published},
        {"checked": True},
        "seal the two-door definition",
        sp.ROOT,
    )
    assert release.role == "release"
    assert session.query(RecordFilter(record="manifest", role="release")).count == 1
    proposal = session.propose_live(
        name="two-door-prod",
        release=release,
        evidence=["evaluation:two-door"],
        reason="propose the two-door release",
    )
    applied = session.decide(
        proposal, option="set-live", reason="a human sets it live"
    )
    assert applied.id == release.id
    assert session.live("two-door-prod").release.id == release.id


def test_the_in_process_door_has_no_address_to_listen_on(door: Door) -> None:
    """The falsifier: a socketless door names itself, both doors log in.

    Loopback keeps a real host:port; in-process has neither — its url IS the
    door's name and its repr says so. The fixture already proved the stronger
    half for in-process: building it never asked ``sp.local`` for a port.
    """
    world = door.world
    assert world.login(door.credential).me.name == "maya"
    if door.transport == "in-process":
        assert world.url == "http://in-process"
        assert "in-process" in repr(world)
    else:
        assert world.url.startswith("http://127.0.0.1:")
        assert "in-process" not in repr(world)


def test_sp_open_defaults_to_the_core_gate_app_and_closes_quiescent(
    tmp_path: Path,
) -> None:
    """No factory given: ``sp.open`` opens ``sp.gate.create_app``'s own app.

    And ``close()`` leaves the world quiescent — the store runs in THIS
    process, so closing the door has to release its pooled connections, not
    just the client. Checkpointing out of WAL is the witness: it is
    impossible while any connection on this database is still open.
    """
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    with sp.open(data_dir) as world:
        session = world.login(bootstrap.credential)
        assert session.me.name == "maya"
        scope = session.scopes.create(
            parent=sp.ROOT, path="desk", reason="core-gate witness"
        )
        assert scope.display_path == "/desk"
    assert world._client.is_closed
    # Nothing in this process still holds the database: it checkpoints out of
    # WAL, which is impossible while any connection is open.
    sp.local.checkpoint_world(data_dir)


# Class: ``sp.open`` breaks or warns whenever the web framework changes its test client, because the door every
# in-process world is served through was that test client.


def test_the_in_process_door_needs_no_test_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("starlette.testclient", "fastapi.testclient"):
        monkeypatch.setitem(sys.modules, module, None)  # importing it raises, as a release without it would
    bootstrap = init_gate(tmp_path / "gate", operator="maya")
    with sp.open(tmp_path / "gate") as world:
        assert world.login(bootstrap.credential).me.name == "maya"
    with sp.local.sandbox(operator="maya") as world:
        assert world.login().me.name == "maya"


_ASKED_BY: ContextVar[str] = ContextVar("asked_by", default="nobody")


def test_the_in_process_door_serves_a_host_app_as_a_server_would(tmp_path: Path) -> None:
    """Its startup and shutdown run and share their state; its own bug is a 500, never an exception in the caller;
    the caller's context (a trace, a command) reaches the route."""
    seen: list[str] = []

    @asynccontextmanager
    async def life(_app: FastAPI) -> AsyncIterator[dict[str, str]]:
        seen.append("up")
        yield {"model": "warm"}
        seen.append("down")

    def hosted(where: Any) -> FastAPI:
        host = FastAPI(lifespan=life)

        @host.get("/host/state")
        def state(request: Request) -> dict[str, str]:
            return {"model": request.state.model, "asked_by": _ASKED_BY.get()}

        @host.get("/host/breaks")
        def breaks() -> None:
            raise RuntimeError("the host's own bug")

        host.mount("/", create_core_app(where))
        return host

    bootstrap = init_gate(tmp_path, operator="maya")
    _ASKED_BY.set("maya")
    with sp.open(tmp_path, app_factory=hosted) as world:
        assert seen == ["up"]
        assert world._client.get("/host/state").json() == {"model": "warm", "asked_by": "maya"}
        assert world._client.get("/host/breaks").status_code == 500
        assert world.login(bootstrap.credential).me.name == "maya"
    assert seen == ["up", "down"]


def test_the_in_process_door_serves_an_app_that_has_no_lifespan(tmp_path: Path) -> None:
    def bare(where: Any) -> Any:
        gate = create_core_app(where)

        async def app(scope: Any, receive: Any, send: Any) -> None:
            assert scope["type"] == "http"
            await gate(scope, receive, send)

        return app

    bootstrap = init_gate(tmp_path, operator="maya")
    with sp.open(tmp_path, app_factory=bare) as world:
        assert world.login(bootstrap.credential).me.name == "maya"


def test_an_app_whose_startup_fails_opens_no_world_and_leaves_no_thread(tmp_path: Path) -> None:
    @asynccontextmanager
    async def life(_app: FastAPI) -> AsyncIterator[None]:
        raise RuntimeError("no model")
        yield

    def hosted(_where: Any) -> FastAPI:
        return FastAPI(lifespan=life)

    init_gate(tmp_path, operator="maya")
    before = set(threading.enumerate())
    with pytest.raises(RuntimeError, match="no model"):
        sp.open(tmp_path, app_factory=hosted)
    assert set(threading.enumerate()) <= before
