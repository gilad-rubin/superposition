"""`sp edit` — changing one sentence of a governed text document.

Same harness as `tests/test_cli.py`: the CLI entry function driven with argv
and captured stdio against a real in-process Gate. Nothing about sp is mocked;
the one monkeypatch here races a concurrent SDK publish into the window
between the edit's read and its publish, because that window is exactly what
the rerun-after-stale property is about.
"""

from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import sp
from projects.handbook_demo import demo_qa_space
from sp import KindManifest
from sp._cli.main import main
from sp.local import raw_api_key

if TYPE_CHECKING:  # the shared CLI world lives in tests/conftest.py
    from conftest import CliWorld

HOUSE_STYLE = (
    "Answer in French.\nCite the page number.\nNever guess a price.\n"
)


@dataclass(frozen=True)
class Invocation:
    """One `sp` run: what the operator saw and what the shell got back."""

    exit_code: int
    stdout: str
    stderr: str

    @property
    def envelope(self) -> dict[str, Any]:
        return json.loads(self.stdout)


def run_cli(
    argv: Sequence[str],
    *,
    env: dict[str, str],
    tty: bool = False,
    stdin: str = "",
) -> Invocation:
    out, err = io.StringIO(), io.StringIO()
    code = main(
        list(argv),
        stdout=out,
        stderr=err,
        stdin=io.StringIO(stdin),
        env=env,
        tty=tty,
    )
    return Invocation(exit_code=code, stdout=out.getvalue(), stderr=err.getvalue())


@pytest.fixture(scope="module")
def operator(cli_world: CliWorld) -> sp.Session:
    session = cli_world.login()
    session.register_kind(
        KindManifest(
            kind="instruction", family="document-payload", lifecycle=["active"]
        )
    )
    session.register_kind(
        KindManifest(kind="retrieval-profile", family="config-backed")
    )
    session.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    return session


@pytest.fixture(scope="module")
def env(cli_world: CliWorld, operator: sp.Session) -> dict[str, str]:
    return {"SP_GATE_URL": cli_world.url, "SP_API_KEY": raw_api_key(operator)}


@pytest.fixture(scope="module")
def agent_env(cli_world: CliWorld, operator: sp.Session) -> dict[str, str]:
    agent = operator.actors.add(
        name="drafting-agent",
        kind="agent",
        role="agent",
        reason="draft instruction edits from the CLI",
    )
    return {"SP_GATE_URL": cli_world.url, "SP_API_KEY": raw_api_key(agent.credential)}


def make_instruction(
    operator: sp.Session, name: str, text: str = HOUSE_STYLE
) -> str:
    operator.instances.create(
        kind="instruction",
        name=name,
        content={"text": text},
        reason=f"birth {name}",
        scope=sp.ROOT,
    )
    return f"sp://instruction/{name}"


def fake_editor(directory: Path, script: str, *, name: str = "editor.sh") -> str:
    """A stand-in `$EDITOR`: a real external process handed a real file."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


# --------------------------------------------------------------------------
# The falsifier: one sentence changes, and only that sentence


def test_find_and_with_replace_exactly_one_sentence(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "one-sentence")
    before = run_cli(["get", address, "--text"], env=env).stdout
    history_before = run_cli(["history", address], env=env).envelope["data"]["history"]

    edited = run_cli(
        [
            "edit",
            address,
            "--find",
            "Cite the page number.",
            "--with",
            "Cite the page number and the section.",
            "--reason",
            "cite the section too",
            "--yes",
        ],
        env=env,
    )
    assert edited.exit_code == 0
    assert edited.stderr == ""
    data = edited.envelope["data"]
    assert data["published"] == f"{address}@v2"
    assert data["version"] == 2
    assert data["replacements"] == 1
    assert data["mode"] == "find"
    assert data["reason"] == "cite the section too"

    handle = operator.instances.select(address)
    assert data["pin"] == handle.pin
    assert data["parent"] == handle.version.parent

    after = run_cli(["get", address, "--text"], env=env).stdout
    assert after == before.replace(
        "Cite the page number.", "Cite the page number and the section.", 1
    )

    history = run_cli(["history", address], env=env).envelope["data"]["history"]
    assert len(history) == len(history_before) + 1
    assert history[-1]["role"] == "instance-version"
    assert history[-1]["version"] == 2
    assert history[-1]["reason"] == "cite the section too"


def test_with_stdin_carries_a_multiline_replacement(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "heredoc")
    replacement = "Cite the page number.\nCite the section.\nCite the date."

    # A heredoc always ends in a newline; `--find` never names the newline
    # after a sentence, so exactly one trailing newline is dropped — the same
    # bargain `$(…)` makes, and the same replacement `--with` would carry.
    edited = run_cli(
        [
            "edit",
            address,
            "--find",
            "Cite the page number.",
            "--with-stdin",
            "--reason",
            "a fuller citation rule",
            "--yes",
        ],
        env=env,
        stdin=replacement + "\n",
    )
    assert edited.exit_code == 0
    assert edited.envelope["data"]["replacements"] == 1
    assert operator.instances.select(address).content() == {
        "text": HOUSE_STYLE.replace("Cite the page number.", replacement, 1)
    }


def test_with_stdin_and_with_carry_the_same_replacement(
    env: dict[str, str], operator: sp.Session
) -> None:
    """The two spellings of one argument may not disagree by a newline."""
    piped = make_instruction(operator, "same-two-ways-stdin")
    named = make_instruction(operator, "same-two-ways-with")
    replacement = "Cite the page number.\nCite the section."

    def change(address: str, flags: list[str], stdin: str = "") -> None:
        done = run_cli(
            [
                "edit",
                address,
                "--find",
                "Cite the page number.",
                *flags,
                "--reason",
                "two spellings, one meaning",
                "--yes",
            ],
            env=env,
            stdin=stdin,
        )
        assert done.exit_code == 0, done.stdout

    change(piped, ["--with-stdin"], stdin=replacement + "\n")
    change(named, ["--with", replacement])
    assert (
        operator.instances.select(piped).content()
        == operator.instances.select(named).content()
    )


def test_with_stdin_on_a_tty_without_yes_names_the_correction(
    env: dict[str, str], operator: sp.Session
) -> None:
    """stdin was the replacement, so the prompt has nobody to ask — say so."""
    address = make_instruction(operator, "heredoc-unconfirmed")
    refused = run_cli(
        [
            "edit",
            address,
            "--find",
            "Never guess a price.",
            "--with-stdin",
            "--reason",
            "no confirmation left",
        ],
        env=env,
        tty=True,
        stdin="Never guess a price; ask the supervisor.",
    )
    assert refused.exit_code == 2
    assert "ConfirmationRequired" in refused.stderr
    assert "--with-stdin" in refused.stderr
    assert refused.stdout.count("+Never guess a price; ask the supervisor.") == 1
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}


# --------------------------------------------------------------------------
# Match conflicts: zero and many


def test_two_matches_refuse_with_the_count_and_write_nothing(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(
        operator, "twice", "Be brief.\nCite the source.\nBe brief.\n"
    )
    argv = [
        "edit",
        address,
        "--find",
        "Be brief.",
        "--with",
        "Be very brief.",
        "--reason",
        "tighten it",
        "--yes",
    ]

    piped = run_cli(argv, env=env)
    assert piped.exit_code == 8
    assert piped.stderr == ""
    error = piped.envelope["error"]
    assert error["type"] == "EditMatchConflict"
    assert error["matches"] == 2
    assert error["find"] == "Be brief."
    assert error["resolved"] == f"{address}@v1"
    assert piped.envelope["next"][0]["argv"] == ["sp", "get", address, "--text"]

    human = run_cli(argv, env=env, tty=True)
    assert human.exit_code == 8
    assert human.stdout == ""
    assert "EditMatchConflict" in human.stderr
    assert "matches: 2" in human.stderr
    assert "Traceback" not in human.stderr

    # Nothing moved: same content, same version.
    assert run_cli(["get", address, "--text"], env=env).stdout == (
        "Be brief.\nCite the source.\nBe brief.\n"
    )
    assert run_cli(["show", address], env=env).envelope["data"]["version"] == 1


def test_zero_matches_refuse_with_the_count(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "never-said-that")
    refused = run_cli(
        [
            "edit",
            address,
            "--find",
            "Answer in Aramaic.",
            "--with",
            "Answer in French.",
            "--reason",
            "a sentence that is not there",
            "--yes",
        ],
        env=env,
    )
    assert refused.exit_code == 8
    assert refused.envelope["error"]["matches"] == 0
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}


# --------------------------------------------------------------------------
# The shape gate


def test_edit_refuses_content_that_is_not_a_text_document(
    env: dict[str, str], operator: sp.Session
) -> None:
    operator.instances.create(
        kind="instruction",
        name="richer-shape",
        content={"text": "Answer in French.", "lang": "fr"},
        reason="birth richer-shape",
        scope=sp.ROOT,
    )
    address = "sp://instruction/richer-shape"
    refused = run_cli(
        [
            "edit",
            address,
            "--find",
            "French",
            "--with",
            "Arabic",
            "--reason",
            "wrong shape",
            "--yes",
        ],
        env=env,
    )
    assert refused.exit_code == 2
    error = refused.envelope["error"]
    assert error["type"] == "Usage"
    assert "lang" in error["message"]
    assert "sp get" in refused.envelope["hint"]
    assert "sp publish --content" in refused.envelope["hint"]
    assert refused.envelope["next"][0]["argv"] == ["sp", "get", address]
    assert operator.instances.select(address).content() == {
        "text": "Answer in French.",
        "lang": "fr",
    }


def test_edit_lets_the_gate_refuse_a_kind_that_carries_no_document(
    env: dict[str, str], operator: sp.Session
) -> None:
    """Reading precedes shaping: a config-backed Kind is the Gate's refusal,
    exactly as it is for `sp get`."""
    operator.instances.create(
        kind="retrieval-profile",
        name="uneditable",
        using="demo-qa",
        reason="birth a config-backed instance",
        scope=sp.ROOT,
    )
    refused = run_cli(
        [
            "edit",
            "sp://retrieval-profile/uneditable",
            "--find",
            "a",
            "--with",
            "b",
            "--reason",
            "wrong family",
            "--yes",
        ],
        env=env,
    )
    assert refused.exit_code == 5
    assert refused.envelope["error"]["type"] == "AuthorizationRefused"
    assert "document-payload" in refused.envelope["error"]["message"]


# --------------------------------------------------------------------------
# Flag discipline


@pytest.mark.parametrize(
    ("case", "flags", "expected"),
    [
        ("find-alone", ["--find", "Answer in French."], "--find needs --with"),
        (
            "with-alone",
            ["--with", "Answer in Arabic."],
            "--with/--with-stdin needs --find",
        ),
        ("stdin-alone", ["--with-stdin"], "--with/--with-stdin needs --find"),
        ("empty-find", ["--find", "", "--with", "x"], "--find needs the exact text"),
    ],
)
def test_half_a_replacement_is_a_usage_refusal(
    env: dict[str, str],
    operator: sp.Session,
    case: str,
    flags: list[str],
    expected: str,
) -> None:
    address = make_instruction(operator, f"half-{case}")
    refused = run_cli(
        ["edit", address, *flags, "--reason", "half an ask", "--yes"], env=env
    )
    assert refused.exit_code == 2
    assert refused.envelope["error"]["type"] == "Usage"
    assert expected in refused.envelope["error"]["message"]
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}


def test_with_and_with_stdin_are_mutually_exclusive(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "both-withs")
    refused = run_cli(
        [
            "edit",
            address,
            "--find",
            "x",
            "--with",
            "y",
            "--with-stdin",
            "--reason",
            "both",
            "--yes",
        ],
        env=env,
    )
    assert refused.exit_code == 2
    assert refused.envelope["error"]["type"] == "Usage"


def test_edit_requires_a_reason(env: dict[str, str], operator: sp.Session) -> None:
    address = make_instruction(operator, "reasonless")
    refused = run_cli(
        ["edit", address, "--find", "a", "--with", "b", "--yes"], env=env
    )
    assert refused.exit_code == 2
    assert "--reason" in refused.envelope["error"]["message"]


# --------------------------------------------------------------------------
# Confirmation, dry run, and the propose-only credential


def test_edit_on_a_tty_shows_a_diff_and_confirms(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "confirmable-edit")
    argv = [
        "edit",
        address,
        "--find",
        "Never guess a price.",
        "--with",
        "Never guess a price; ask the supervisor.",
        "--reason",
        "point at the supervisor",
    ]

    declined = run_cli(argv, env=env, tty=True, stdin="n\n")
    assert declined.exit_code == 2
    assert "-Never guess a price." in declined.stdout
    assert "+Never guess a price; ask the supervisor." in declined.stdout
    assert "Aborted" in declined.stderr
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}

    confirmed = run_cli(argv, env=env, tty=True, stdin="y\n")
    assert confirmed.exit_code == 0
    assert "+Never guess a price; ask the supervisor." in confirmed.stdout
    assert "(1 occurrence replaced)" in confirmed.stdout
    assert operator.instances.select(address).content() == {
        "text": HOUSE_STYLE.replace(
            "Never guess a price.", "Never guess a price; ask the supervisor.", 1
        )
    }


def test_edit_without_yes_off_a_tty_exits_2_with_the_runnable_fix(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "unconfirmed-edit")
    refused = run_cli(
        [
            "edit",
            address,
            "--find",
            "Answer in French.",
            "--with",
            "Answer in French, briefly.",
            "--reason",
            "no confirmation off a tty",
        ],
        env=env,
    )
    assert refused.exit_code == 2
    assert refused.stderr == ""
    envelope = refused.envelope
    assert envelope["error"]["type"] == "ConfirmationRequired"
    assert any(line.startswith("+") for line in envelope["error"]["diff"])
    assert envelope["next"][0]["argv"][-1] == "--yes"
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}


def test_dry_run_diffs_without_writing(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "dry-run-edit")
    dry = run_cli(
        [
            "edit",
            address,
            "--find",
            "Answer in French.",
            "--with",
            "Answer in French, briefly.",
            "--reason",
            "see it first",
            "--dry-run",
        ],
        env=env,
    )
    assert dry.exit_code == 0
    data = dry.envelope["data"]
    assert data["dry_run"] is True
    assert data["replacements"] == 1
    assert data["changed"] is True
    assert "+Answer in French, briefly." in data["diff"]
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}


def test_a_propose_only_credential_parks_the_edit_and_exits_6(
    env: dict[str, str], agent_env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "governed-edit")
    refused = run_cli(
        [
            "edit",
            address,
            "--find",
            "Never guess a price.",
            "--with",
            "Never guess a price without a source.",
            "--reason",
            "agent edit",
            "--yes",
        ],
        env=agent_env,
    )
    assert refused.exit_code == 6
    error = refused.envelope["error"]
    assert error["type"] == "ApprovalRequired"
    assert error["decision"]["act"] == "instances.publish"
    decision = operator.decisions.get(error["decision"]["id"])
    assert decision.status == "pending"
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}


# --------------------------------------------------------------------------
# The $EDITOR path


def test_the_editor_flow_publishes_a_changed_buffer(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "editable")
    editor = fake_editor(
        tmp_path, "printf 'Answer in French.\\nAlways cite.\\n' > \"$1\""
    )
    argv = ["edit", address, "--reason", "rewrote it by hand"]

    declined = run_cli(
        argv, env={**env, "EDITOR": editor}, tty=True, stdin="n\n"
    )
    assert declined.exit_code == 2
    assert "-Never guess a price." in declined.stdout
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}

    confirmed = run_cli(
        argv, env={**env, "EDITOR": editor}, tty=True, stdin="y\n"
    )
    assert confirmed.exit_code == 0
    assert "+Always cite." in confirmed.stdout
    assert "occurrence replaced" not in confirmed.stdout
    assert operator.instances.select(address).content() == {
        "text": "Answer in French.\nAlways cite.\n"
    }


def test_visual_wins_over_editor_and_carries_its_own_flags(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "visual-first")
    # `--wait` lands in $1, so the buffer this editor rewrites is $2.
    visual = fake_editor(tmp_path / "visual", 'printf \'visual %s\\n\' "$1" > "$2"')
    loud = fake_editor(tmp_path / "loud", "printf 'EDITOR ran\\n' > \"$1\"")

    edited = run_cli(
        ["edit", address, "--reason", "the editor with flags", "--yes"],
        env={**env, "VISUAL": f"{shlex.quote(visual)} --wait", "EDITOR": loud},
        tty=True,
    )
    assert edited.exit_code == 0
    assert operator.instances.select(address).content() == {"text": "visual --wait\n"}


def test_an_unchanged_buffer_writes_nothing_and_exits_zero(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "untouched")
    editor = fake_editor(tmp_path, ":")

    quiet = run_cli(
        ["edit", address, "--reason", "changed my mind"],
        env={**env, "EDITOR": editor},
        tty=True,
    )
    assert quiet.exit_code == 0
    assert "unchanged" in quiet.stdout
    assert run_cli(["show", address], env=env).envelope["data"]["version"] == 1


def test_the_editor_flow_needs_an_editor(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "editorless")
    refused = run_cli(
        ["edit", address, "--reason", "no editor here"], env=env, tty=True
    )
    assert refused.exit_code == 2
    assert "$VISUAL" in refused.stderr
    assert "$EDITOR" in refused.stderr


def test_a_failing_editor_writes_nothing(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "editor-crash")
    editor = fake_editor(tmp_path, "exit 3")
    refused = run_cli(
        ["edit", address, "--reason", "the editor died"],
        env={**env, "EDITOR": editor},
        tty=True,
    )
    assert refused.exit_code == 2
    assert "exited 3" in refused.stderr
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}


def test_the_editor_flow_is_tty_only(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "no-terminal")
    editor = fake_editor(tmp_path, "printf 'rewritten\\n' > \"$1\"")

    piped = run_cli(["edit", address, "--reason", "piped"], env={**env, "EDITOR": editor})
    assert piped.exit_code == 2
    assert "terminal" in piped.envelope["error"]["message"]

    forced = run_cli(
        ["edit", address, "--json", "--reason", "json on a tty"],
        env={**env, "EDITOR": editor},
        tty=True,
    )
    assert forced.exit_code == 2
    assert "terminal" in forced.envelope["error"]["message"]
    assert operator.instances.select(address).content() == {"text": HOUSE_STYLE}


def test_edit_leaves_no_file_behind(
    env: dict[str, str], operator: sp.Session, tmp_path: Path, monkeypatch
) -> None:
    address = make_instruction(operator, "tidy")
    editor = fake_editor(tmp_path, "printf 'rewritten\\n' > \"$1\"")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    assert (
        run_cli(
            [
                "edit",
                address,
                "--find",
                "Answer in French.",
                "--with",
                "Answer in French, briefly.",
                "--reason",
                "no files",
                "--yes",
            ],
            env=env,
        ).exit_code
        == 0
    )
    assert (
        run_cli(
            ["edit", address, "--reason", "still no files", "--yes"],
            env={**env, "EDITOR": editor},
            tty=True,
        ).exit_code
        == 0
    )
    assert list(workspace.iterdir()) == []


# --------------------------------------------------------------------------
# Rerun after stale: the property that makes `--find` safe to repeat


def race_a_publish(monkeypatch, operator: sp.Session, *, text: str) -> None:
    """Land a concurrent SDK publish inside the edit's read→publish window.

    The window is real and unmockable from outside, so the test opens it: the
    first publish this process attempts triggers somebody else's publish first,
    then proceeds against the pin it already holds.
    """
    original = sp.InstanceHandle.publish
    raced: list[bool] = []

    def racing(self, *, content, reason):  # type: ignore[no-untyped-def]
        if not raced:
            raced.append(True)
            operator.instances.select(self.address).publish(
                content={"text": text}, reason="a concurrent edit"
            )
        return original(self, content=content, reason=reason)

    monkeypatch.setattr(sp.InstanceHandle, "publish", racing)


def test_rerunning_after_a_stale_refusal_applies_cleanly(
    env: dict[str, str], operator: sp.Session, monkeypatch
) -> None:
    address = make_instruction(operator, "raced-elsewhere")
    concurrent = HOUSE_STYLE.replace(
        "Answer in French.", "Answer in French, and only in French.", 1
    )
    argv = [
        "edit",
        address,
        "--find",
        "Never guess a price.",
        "--with",
        "Never guess a price; ask the supervisor.",
        "--reason",
        "point at the supervisor",
        "--yes",
    ]

    race_a_publish(monkeypatch, operator, text=concurrent)
    lost = run_cli(argv, env=env)
    assert lost.exit_code == 7
    error = lost.envelope["error"]
    assert error["type"] == "StaleSubject"
    assert error["pinned"] != error["current"]
    # The refusal's own second step is this same command, verbatim.
    assert lost.envelope["next"][1]["argv"] == ["sp", *argv]
    assert operator.instances.select(address).content() == {"text": concurrent}
    monkeypatch.undo()

    rerun = run_cli(argv, env=env)
    assert rerun.exit_code == 0
    assert rerun.envelope["data"]["replacements"] == 1
    # The concurrent sentence survived; only the named one moved.
    assert operator.instances.select(address).content() == {
        "text": concurrent.replace(
            "Never guess a price.", "Never guess a price; ask the supervisor.", 1
        )
    }


def test_rerunning_after_the_target_sentence_moved_refuses_on_zero_matches(
    env: dict[str, str], operator: sp.Session, monkeypatch
) -> None:
    address = make_instruction(operator, "raced-on-target")
    concurrent = HOUSE_STYLE.replace(
        "Never guess a price.", "Never state a price without a source.", 1
    )
    argv = [
        "edit",
        address,
        "--find",
        "Never guess a price.",
        "--with",
        "Never guess a price; ask the supervisor.",
        "--reason",
        "point at the supervisor",
        "--yes",
    ]

    race_a_publish(monkeypatch, operator, text=concurrent)
    lost = run_cli(argv, env=env)
    assert lost.exit_code == 7
    monkeypatch.undo()

    rerun = run_cli(argv, env=env)
    assert rerun.exit_code == 8
    assert rerun.envelope["error"]["type"] == "EditMatchConflict"
    assert rerun.envelope["error"]["matches"] == 0
    # Never a silent overwrite: the concurrent edit is still what is stored.
    assert operator.instances.select(address).content() == {"text": concurrent}


# --------------------------------------------------------------------------
# The console script knows the verb


@pytest.mark.acceptance
def test_the_installed_script_advertises_edit() -> None:
    script = Path(sys.executable).parent / "sp"
    assert script.exists(), f"console script not installed at {script}"
    finished = subprocess.run(
        [str(script), "edit", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    for flag in ("--find", "--with", "--with-stdin", "--reason", "--dry-run"):
        assert flag in finished.stdout
