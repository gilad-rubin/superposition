from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

import sp
from sp.gate import init_gate
from sp.local import InProcessGateServer


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> None:
    if config.option.markexpr.strip() == "not acceptance":
        config.option.numprocesses = 0


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    root = Path(__file__).resolve().parents[1]
    expected_files = {
        str(path.relative_to(root)) for path in (root / "tests").glob("test_*.py")
    }
    collected_files = {item.nodeid.split("::", 1)[0] for item in items}
    if not expected_files <= collected_files:
        return
    claim_map = json.loads((root / "tests" / "claim-map.json").read_text())
    by_node_id = {item.nodeid: item for item in items}
    for prd, claims in claim_map.items():
        for claim, home in claims.items():
            cheap = home.get("cheap")
            if cheap is None:
                continue
            matches = [
                item
                for node_id, item in by_node_id.items()
                if node_id == cheap or node_id.startswith(cheap + "[")
            ]
            if not matches:
                raise pytest.UsageError(
                    f"{prd} {claim} cheap counterpart is not collected: {cheap}"
                )
            if any(item.get_closest_marker("acceptance") for item in matches):
                raise pytest.UsageError(
                    f"{prd} {claim} cheap counterpart is acceptance-marked: {cheap}"
                )


@pytest.fixture(scope="session")
def gate_server() -> InProcessGateServer:
    # The suite mounts the handbook composition (its tests exercise the
    # demo routes); sp.local's default stays the core gate.
    from projects.handbook_demo.gate import create_app

    server = InProcessGateServer(app_factory=create_app)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This process's temporary folder, empty: what an open leaves behind is what is in it."""
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@dataclass(frozen=True)
class CliWorld:
    """A world with a real ADDRESS — which is what a CLI needs.

    The ``sp`` command reaches its Gate over ``SP_GATE_URL``, so a CLI test
    cannot ride ``sp.local.sandbox()``: that is the in-process door and has
    no address a socket could answer. This is the loopback mount plus the
    sandbox's one convenience — ``login()`` with no argument speaks the
    operator who bootstrapped the world.
    """

    world: sp.World
    credential: sp.Credential

    @property
    def url(self) -> str:
        return self.world.url

    def login(self, credential: sp.Credential | None = None) -> sp.Session:
        return self.world.login(
            credential if credential is not None else self.credential
        )


@pytest.fixture(scope="module")
def cli_world(
    tmp_path_factory: pytest.TempPathFactory,
    gate_server: InProcessGateServer,
) -> Iterator[CliWorld]:
    """One freshly bootstrapped loopback world per CLI test module."""
    data_dir = tmp_path_factory.mktemp("cli-world") / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    mount = gate_server.mount(data_dir)
    connected = sp.connect(mount.url)
    try:
        yield CliWorld(connected, bootstrap.credential)
    finally:
        connected.close()
        mount.terminate()
        mount.wait(timeout=10)
