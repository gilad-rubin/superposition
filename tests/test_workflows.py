"""The GitHub workflows run on a pinned machine image, and only a release publishes."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "workflow", sorted(WORKFLOWS.glob("*.y*ml")), ids=lambda path: path.name
)
def test_no_job_floats_onto_a_new_runner_image(workflow: Path) -> None:
    text = workflow.read_text(encoding="utf-8")
    jobs = yaml.safe_load(text)["jobs"]
    assert jobs
    assert "-latest" not in text, "pin the image, as in keyless-suite.yml"


def test_only_a_release_or_a_person_starts_the_release_workflow() -> None:
    release = yaml.load(
        (WORKFLOWS / "release.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )
    assert set(release["on"]) == {"release", "workflow_dispatch"}
    assert release["on"]["release"] == {"types": ["published"]}
