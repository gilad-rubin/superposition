"""Install a built wheel the way a user does, and use it outside the checkout.

python scripts/smoke_installed_wheel.py dist/*.whl

The bare wheel gets one clean environment, the README quickstart with the one
extra it names another, and the same quickstart with every extra a third. Every
dependency comes from PyPI, as in a user's install.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = """
import importlib, importlib.util, tempfile
import sp

assert importlib.util.find_spec("projects") is None
with tempfile.TemporaryDirectory() as directory:
    operator = sp.init_gate(directory + "/gate", operator="maya")
    with sp.open(directory + "/gate") as world:
        assert world.login(operator.credential).me.name == "maya"

import sp.local

for absent in ("phoenix", "agents", "opentelemetry.sdk", "hypergraph", "hypster"):
    assert importlib.util.find_spec(absent) is None, f"the bare wheel installed {absent}"
with sp.local.sandbox(operator="maya") as world:
    session = world.login()
    desk = session.scopes.create(parent=sp.ROOT, path="desk", reason="use the sandbox")
    session.instances.create(
        kind="test-set",
        name="goldens",
        content={"items": []},
        scope=desk,
        reason="record one document",
    )
    assert session.instances.select("test-set/goldens").content() == {"items": []}
    assert session.verify_chain().valid
print("core: sp.local.sandbox ok")


def refuses(load, extra):
    try:
        load()
    except RuntimeError as error:
        assert f"superposition-py[{extra}]" in str(error), error
    else:
        raise AssertionError(f"the bare wheel has no {extra} extra, so this must refuse")


refuses(lambda: importlib.import_module("sp.engine"), "engine")
refuses(lambda: sp.PhoenixBridge, "phoenix")
refuses(lambda: sp.local.InMemoryBridge, "phoenix")
refuses(lambda: sp.local.RecordedBridge, "phoenix")
print("core: ok")
"""


def _run(command: list[str], *, cwd: Path) -> None:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "VIRTUAL_ENV"}
    }
    subprocess.run(command, cwd=cwd, env=environment, check=True)


def _use(requirements: list[str], script: str, *, python: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        interpreter = home / "venv" / "bin" / "python"
        (home / "use.py").write_text(script, encoding="utf-8")
        _run(["uv", "venv", "-q", "--python", python, "venv"], cwd=home)
        _run(
            ["uv", "pip", "install", "-q", "--python", str(interpreter), *requirements],
            cwd=home,
        )
        _run([str(interpreter), "-I", "use.py"], cwd=home)
        _run([str(interpreter.with_name("sp")), "--help"], cwd=home)


def quickstart() -> str:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    found = re.search(r"^```python\n(.*?)^```", readme, re.MULTILINE | re.DOTALL)
    assert found, "README.md has no Python block"
    return found[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--python", default="3.11")
    options = parser.parse_args()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    name = project["name"]
    wheel = options.wheel.resolve().as_uri()

    scripts = {
        f"{name} @ {wheel}": CORE,
        f"{name}[engine] @ {wheel}": quickstart(),
        f"{name}[engine,phoenix,s3] @ {wheel}": quickstart(),
    }
    with ThreadPoolExecutor() as pool:
        uses = [
            pool.submit(_use, [requirement], script, python=options.python)
            for requirement, script in scripts.items()
        ]
        for use in uses:
            use.result()


if __name__ == "__main__":
    main()
