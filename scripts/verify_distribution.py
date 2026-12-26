"""Check what a built wheel and sdist hold before anyone installs them.

python scripts/verify_distribution.py dist/*.whl dist/*.tar.gz
"""

from __future__ import annotations

import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
SDIST_ROOT_FILES = {".gitignore", "LICENSE", "PKG-INFO", "README.md", "pyproject.toml"}


def package_files(root: Path = ROOT) -> set[str]:
    source = root / "src"
    return {
        path.relative_to(source).as_posix()
        for path in (source / "sp").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


def _compare(kind: str, found: set[str], expected: set[str]) -> list[str]:
    problems = [f"{kind} is missing {name}" for name in sorted(expected - found)]
    problems += [f"{kind} must not ship {name}" for name in sorted(found - expected)]
    problems += [
        f"{kind} ships Markdown inside the package: {name}"
        for name in sorted(found)
        if name.endswith(".md")
    ]
    return problems


def verify_wheel(wheel: Path, expected: set[str], project: dict) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        members = set(archive.namelist())
        metadata_name = next(
            name for name in members if name.endswith(".dist-info/METADATA")
        )
        metadata = BytesParser().parsebytes(archive.read(metadata_name))
    dist_info = PurePosixPath(metadata_name).parts[0]
    package = {name for name in members if PurePosixPath(name).parts[0] != dist_info}
    problems = _compare("wheel", package, expected)
    for field in ("name", "version"):
        if metadata[field] != project[field]:
            problems.append(f"wheel {field} is {metadata[field]}, not {project[field]}")
    problems += [
        f"wheel requires a direct URL, which PyPI refuses: {requirement}"
        for requirement in metadata.get_all("Requires-Dist", [])
        if " @ " in requirement
    ]
    return problems


def verify_sdist(sdist: Path, expected: set[str]) -> list[str]:
    with tarfile.open(sdist, "r:gz") as archive:
        members = {
            PurePosixPath(*PurePosixPath(member.name).parts[1:]).as_posix()
            for member in archive.getmembers()
            if member.isfile()
        }
    package = {
        name.removeprefix("src/") for name in members if name not in SDIST_ROOT_FILES
    }
    return _compare("sdist", package, expected)


def main() -> int:
    wheel, sdist = (Path(argument) for argument in sys.argv[1:3])
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    expected = package_files()
    problems = verify_wheel(wheel, expected, project) + verify_sdist(sdist, expected)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print(f"{wheel.name} and {sdist.name}: {len(expected)} package files, nothing else")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
