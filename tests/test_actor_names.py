"""An actor's name is a person's name in their own script: any letters, combining marks, and the marks some scripts
write inside a name (U+05F3 and U+05F4) sign in like a Latin name, and a name refused (a symbol, a bidi control, a
repeat) is a 409 that says why, never the gate's 500."""

from __future__ import annotations

from pathlib import Path

import pytest

import sp
from sp import init_gate
from sp.records import Grant

ROOT = "sp://scope/root"


@pytest.fixture
def operator(tmp_path: Path):
    bootstrap = init_gate(tmp_path / "names", operator="maya")
    world = sp.open(tmp_path / "names")
    try:
        yield world, world.login(bootstrap.credential)
    finally:
        world.close()


@pytest.mark.parametrize(
    "name",
    ["Zoe\u05f3", "J\u05f4r Lee", "Zoë Müller", "नेहा", "Ζωή", "佐藤 花子", "noa-1_b"],
)
def test_a_name_in_any_script_is_added_and_signs_in(operator, name: str) -> None:
    world, maya = operator
    added = maya.actors.add(
        reason="names", name=name, kind="human", grants=[Grant(act="runs.interrupt", scope_id=ROOT, effect="perform")]
    )
    assert added.actor.name == name
    assert world.login(added.credential).me.actor.name == name


@pytest.mark.parametrize("name", ["noa<script>", "noa\u202e", "a/b", "   ", "a.b"])
def test_a_refused_name_is_a_409_that_says_why(operator, name: str) -> None:
    _, maya = operator
    with pytest.raises(sp.SpError, match="actor name may contain only") as refused:
        maya.actors.add(reason="names", name=name, kind="human", grants=[])
    assert "500" not in str(refused.value)


def test_a_repeated_name_is_a_409_not_a_500(operator) -> None:
    _, maya = operator
    maya.actors.add(reason="names", name="Ζωή", kind="human", grants=[])
    with pytest.raises(sp.SpError, match="already registered") as refused:
        maya.actors.add(reason="names", name="Ζωή", kind="human", grants=[])
    assert "500" not in str(refused.value)
