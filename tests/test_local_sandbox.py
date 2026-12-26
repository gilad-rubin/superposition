"""sp.local.sandbox — the public disposable world (P14's second half, T15).

One line to a working local world, three lifecycles (notebooks span cells):
context manager, explicit ``.close()``, and an atexit fallback proven by a
subprocess that exits WITHOUT closing and leaves no files behind.
The sandbox rides ``sp.open``'s door — the SAME Gate app, reached in this
process — so there is no listener to leak in the first place: its url has no
port at all. sp.local is the promoted ``tests.tier_support``, not a second
implementation.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import sp

pytestmark = pytest.mark.integration


def _never_had_a_listener(url: str) -> bool:
    """Stronger than "the port is closed": there is no port to close.

    A sandbox reaches the Gate app in this process, so its address is the
    in-process door's name — no host, no port, nothing a socket could ever
    have bound.
    """
    parts = urlsplit(url)
    return url == "http://in-process" and parts.port is None


def test_sandbox_context_manager_lifecycle() -> None:
    with sp.local.sandbox(operator="maya") as world:
        session = world.login()  # the operator's bootstrap credential
        assert session.me.name == "maya"
        assert session.me.channel == "bearer"
        scope = session.scopes.create(
            parent=sp.ROOT, path="desk", reason="sandbox witness"
        )
        assert scope.display_path == "/desk"
        data_dir = world.data_dir
        url = world.url
        assert data_dir.exists()
    # __exit__ closed everything: files gone, client closed — and there was
    # never a listener to shut down.
    assert not data_dir.exists()
    assert _never_had_a_listener(url)
    assert world._client.is_closed


def test_sandbox_explicit_close_lifecycle() -> None:
    world = sp.local.sandbox(operator="maya")
    try:
        session = world.login()
        assert session.me.name == "maya"
        data_dir = world.data_dir
        url = world.url
    finally:
        world.close()
    assert not data_dir.exists()
    assert _never_had_a_listener(url)
    # close() is idempotent — a second call is a no-op, not an error.
    world.close()


@pytest.mark.acceptance  # subprocess witness, per the suite's marker taxonomy
def test_sandbox_atexit_fallback_leaves_no_processes_or_files(
    tmp_path: Path,
) -> None:
    """A subprocess creates a sandbox and exits WITHOUT closing: the atexit
    fallback must clean up — no sandbox files survive and no child processes
    stay behind (the Gate app answers inside the process, so process exit
    plus the atexit hook is the whole story; there is no listener and no
    port in the sandbox's url at all)."""
    program = """
import json, sys
import sp

world = sp.local.sandbox(operator="maya")
session = world.login()
assert session.me.name == "maya"
print(json.dumps({"data_dir": str(world.data_dir), "url": world.url}))
# Exit WITHOUT close(): atexit must clean up.
"""
    completed = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    handle = json.loads(completed.stdout.strip().splitlines()[-1])
    assert not Path(handle["data_dir"]).exists()
    assert _never_had_a_listener(handle["url"])


def test_sandbox_keeps_a_caller_supplied_data_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "kept-world"
    with sp.local.sandbox(operator="maya", data_dir=data_dir) as world:
        world.login().scopes.create(
            parent=sp.ROOT, path="kept", reason="kept-dir witness"
        )
    # The caller owns the directory: close() never deletes it.
    assert data_dir.exists()
    assert (data_dir / "gate.db").exists()


def test_sandbox_is_a_world_speaking_the_same_gate() -> None:
    """No second implementation: the sandbox is a World over the same Gate
    app ``sp.open`` opens — the SDK surface works unchanged."""
    with sp.local.sandbox(operator="maya") as world:
        assert isinstance(world, sp.World)
        session = world.login()
        # A second identity through the same public verbs.
        created = session.actors.add(
            name="dan", kind="human", role="expert", reason="sandbox actor"
        )
        dan = world.login(created.credential)
        assert dan.me.name == "dan"


def test_a_sandbox_that_cannot_open_leaves_no_folder(temp: Path) -> None:
    def broken(_where: object) -> object:
        raise RuntimeError("the composition's own bug")

    with pytest.raises(ValueError, match="actor name"):
        sp.local.sandbox(operator="maya; drop")
    with pytest.raises(RuntimeError, match="own bug"):
        sp.local.sandbox(operator="maya", app_factory=broken)
    assert list(temp.iterdir()) == []


WITHOUT_THE_PHOENIX_EXTRA = """
import sys

ABSENT = ("phoenix", "agents", "opentelemetry.sdk", "opentelemetry.exporter")


class Absent:
    def find_spec(self, name, path=None, target=None):
        if any(name == root or name.startswith(root + ".") for root in ABSENT):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)


sys.meta_path.insert(0, Absent())

import sp
import sp.local

for name in (
    "InProcessGate",
    "InProcessGateServer",
    "bearer_header",
    "mutating_headers",
    "copy_world",
    "checkpoint_world",
):
    assert callable(getattr(sp.local, name)), name

with sp.local.sandbox(operator="maya") as world:
    session = world.login()
    session.instances.create(
        kind="test-set",
        name="goldens",
        content={"items": []},
        scope=sp.ROOT,
        reason="work in a sandbox without the phoenix extra",
    )
    assert session.instances.select("test-set/goldens").content() == {"items": []}

for owner, name in (
    (sp, "PhoenixBridge"),
    (sp.local, "InMemoryBridge"),
    (sp.local, "RecordedBridge"),
):
    try:
        getattr(owner, name)
    except RuntimeError as error:
        assert "superposition-py[phoenix]" in str(error), error
    else:
        raise AssertionError(f"{name} loaded without the phoenix extra")
assert not hasattr(sp.local, "NoSuchBridge")
print("ok")
"""


def test_the_sandbox_needs_no_phoenix_extra_and_the_bridges_name_it() -> None:
    finished = subprocess.run(
        [sys.executable, "-c", WITHOUT_THE_PHOENIX_EXTRA],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout.strip() == "ok"
