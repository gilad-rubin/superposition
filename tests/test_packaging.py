"""What the published package promises: its files and its declared dependencies."""

from __future__ import annotations

import ast
import io
import re
import sys
import tarfile
import tomllib
import zipfile
from importlib.metadata import packages_distributions
from pathlib import Path

import pytest

from scripts.verify_distribution import verify_sdist, verify_wheel

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
PACKAGE = {"sp/__init__.py", "sp/py.typed"}

pytestmark = pytest.mark.unit


def _wheel(path: Path, members: set[str], requires: str = "httpx>=0.28") -> Path:
    metadata = (
        f"Metadata-Version: 2.4\nName: {PROJECT['name']}\n"
        f"Version: {PROJECT['version']}\nRequires-Dist: {requires}\n"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("built.dist-info/METADATA", metadata)
        for member in members:
            archive.writestr(member, "")
    return path


def _sdist(path: Path, members: set[str]) -> Path:
    with tarfile.open(path, "w:gz") as archive:
        for member in members:
            archive.addfile(tarfile.TarInfo(f"built/{member}"), io.BytesIO())
    return path


def test_a_wheel_of_the_package_alone_passes(tmp_path: Path) -> None:
    assert verify_wheel(_wheel(tmp_path / "w.whl", PACKAGE), PACKAGE, PROJECT) == []


@pytest.mark.parametrize(
    ("members", "requires", "problem"),
    [
        (PACKAGE | {"projects/__init__.py"}, "httpx", "must not ship projects/__init__.py"),
        (PACKAGE | {"AGENTS.md"}, "httpx", "must not ship AGENTS.md"),
        (PACKAGE - {"sp/py.typed"}, "httpx", "is missing sp/py.typed"),
        (PACKAGE, "hypster @ git+https://example.com/hypster", "requires a direct URL"),
    ],
)
def test_a_wheel_that_breaks_the_promise_is_named(
    tmp_path: Path, members: set[str], requires: str, problem: str
) -> None:
    problems = verify_wheel(
        _wheel(tmp_path / "w.whl", members, requires), PACKAGE, PROJECT
    )
    assert any(problem in found for found in problems), problems


def test_markdown_inside_the_package_is_refused_even_when_the_source_has_it(
    tmp_path: Path,
) -> None:
    members = PACKAGE | {"sp/NOTES.md"}
    problems = verify_wheel(_wheel(tmp_path / "w.whl", members), members, PROJECT)
    assert problems == ["wheel ships Markdown inside the package: sp/NOTES.md"]


def test_an_sdist_holds_the_package_and_its_root_files_only(tmp_path: Path) -> None:
    good = {f"src/{name}" for name in PACKAGE} | {"README.md", "pyproject.toml"}
    assert verify_sdist(_sdist(tmp_path / "good.tar.gz", good), PACKAGE) == []
    problems = verify_sdist(
        _sdist(tmp_path / "bad.tar.gz", good | {"tests/test_x.py"}), PACKAGE
    )
    assert problems == ["sdist must not ship tests/test_x.py"]


def test_every_third_party_import_is_declared() -> None:
    def normalized(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    requirements = [
        *PROJECT["dependencies"],
        *(item for extra in PROJECT["optional-dependencies"].values() for item in extra),
    ]
    declared = {
        normalized(re.match(r"[A-Za-z0-9._-]+", item)[0]) for item in requirements
    }
    providers = packages_distributions()
    undeclared: dict[str, str] = {}
    for path in sorted((ROOT / "src" / "sp").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            for top in {name.partition(".")[0] for name in names}:
                if top in sys.stdlib_module_names or top == "sp":
                    continue
                if not {normalized(name) for name in providers.get(top, [])} & declared:
                    undeclared[top] = path.relative_to(ROOT).as_posix()
    assert undeclared == {}
