"""Install a built wheel the way a user does, and use it outside the checkout.

python scripts/smoke_installed_wheel.py dist/*.whl [--engine-from-index]

The core gets one clean environment and the README quickstart, with its extras,
another. Until hypergraph-py is on PyPI the quickstart takes it from the
revision in [tool.uv.sources]; --engine-from-index takes it from PyPI, as a
user's install does, so a release cannot go out before it.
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
import importlib.util, tempfile
import sp

assert importlib.util.find_spec("projects") is None
with tempfile.TemporaryDirectory() as directory:
    operator = sp.init_gate(directory + "/gate", operator="maya")
    with sp.open(directory + "/gate") as world:
        assert world.login(operator.credential).me.name == "maya"
try:
    import sp.engine
except RuntimeError as error:
    assert "superposition-py[engine]" in str(error), error
else:
    raise AssertionError("the core install has no engine, so sp.engine must refuse")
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
    parser.add_argument("--engine-from-index", action="store_true")
    parser.add_argument("--python", default="3.11")
    options = parser.parse_args()
    configuration = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    name = configuration["project"]["name"]
    wheel = options.wheel.resolve().as_uri()

    requirements = [f"{name}[engine,phoenix,s3] @ {wheel}"]
    if not options.engine_from_index:
        source = configuration["tool"]["uv"]["sources"]["hypergraph-py"]
        requirements.append(f"hypergraph-py @ git+{source['git']}@{source['rev']}")
    with ThreadPoolExecutor() as pool:
        uses = [
            pool.submit(_use, [f"{name} @ {wheel}"], CORE, python=options.python),
            pool.submit(_use, requirements, quickstart(), python=options.python),
        ]
        for use in uses:
            use.result()


if __name__ == "__main__":
    main()
