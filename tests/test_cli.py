"""The installed `sp` command, driven exactly as an operator or agent drives it.

Every test invokes the CLI entry function with argv and captured stdio against
a real in-process Gate — no mocking of sp internals, no network. The one
subprocess test (the console-script witness) is acceptance-marked, matching
this repo's marker taxonomy for a "subprocess witness".
"""

from __future__ import annotations

import io
import json
import os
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
from sp._cli.render import emit_refusal, translate
from sp.local import raw_api_key

if TYPE_CHECKING:  # the shared CLI world lives in tests/conftest.py
    from conftest import CliWorld


@dataclass(frozen=True)
class Invocation:
    """One `sp` run: what the operator saw and what the shell got back."""

    exit_code: int
    stdout: str
    stderr: str

    @property
    def envelope(self) -> dict[str, Any]:
        """The single JSON object machine mode promises on stdout."""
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
def agent(cli_world: CliWorld, operator: sp.Session) -> sp.ActorCreated:
    return operator.actors.add(
        name="publication-agent",
        kind="agent",
        role="agent",
        reason="propose instruction publications from the CLI",
    )


@pytest.fixture(scope="module")
def agent_env(cli_world: CliWorld, agent: sp.ActorCreated) -> dict[str, str]:
    return {"SP_GATE_URL": cli_world.url, "SP_API_KEY": raw_api_key(agent.credential)}


def make_instruction(
    operator: sp.Session, name: str, content: dict[str, Any], *, scope: str = sp.ROOT
) -> str:
    operator.instances.create(
        kind="instruction",
        name=name,
        content=content,
        reason=f"birth {name}",
        scope=scope,
    )
    return f"sp://instruction/{name}"


# --------------------------------------------------------------------------
# The console script itself


@pytest.mark.acceptance
def test_installed_console_script_wires_to_the_entry_function() -> None:
    """`sp` on PATH runs sp._cli.main:main — the packaging claim, witnessed."""
    script = Path(sys.executable).parent / "sp"
    assert script.exists(), (
        f"console script not installed at {script}; run `uv sync` after the "
        "pyproject [project.scripts] change"
    )
    finished = subprocess.run(
        [str(script), "--help"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    for verb in (
        "whoami",
        "grants",
        "actors",
        "permissions",
        "scopes",
        "actor-add",
        "actor-revoke",
        "actor-grant",
        "list",
        "show",
        "history",
        "get",
        "publish",
        "propose",
        "pending",
        "decision",
    ):
        assert verb in finished.stdout


# --------------------------------------------------------------------------
# Identity and authority


def test_whoami_reports_the_credential_in_both_modes(
    env: dict[str, str], operator: sp.Session
) -> None:
    piped = run_cli(["whoami"], env=env)
    assert piped.exit_code == 0
    assert piped.stderr == ""
    envelope = piped.envelope
    assert envelope["schema_version"] == 1
    assert envelope["status"] == "ok"
    assert envelope["data"]["actor"]["name"] == "maya"
    assert envelope["data"]["actor"]["id"] == operator.me.actor.id
    assert envelope["data"]["channel"] == operator.me.channel
    assert envelope["data"]["gate"] == env["SP_GATE_URL"]

    human = run_cli(["whoami"], env=env, tty=True)
    assert human.exit_code == 0
    assert "maya" in human.stdout
    assert not human.stdout.startswith("{")


def test_grants_lists_the_acting_actors_own_authority(
    env: dict[str, str], operator: sp.Session
) -> None:
    piped = run_cli(["grants"], env=env)
    assert piped.exit_code == 0
    acts = {row["act"]: row["effect"] for row in piped.envelope["data"]["grants"]}
    assert acts["instances.publish"] == "perform"
    assert len(acts) == len(operator.my_grants())

    human = run_cli(["grants"], env=env, tty=True)
    assert "instances.publish" in human.stdout
    assert "perform" in human.stdout


def test_operator_can_inspect_actors_permissions_and_scopes_in_both_modes(
    env: dict[str, str], operator: sp.Session
) -> None:
    project = operator.scopes.create(
        parent=sp.ROOT, path="operator-admin", reason="CLI scope listing witness"
    )
    target = operator.actors.add(
        name="inspectable-expert",
        kind="human",
        role="expert",
        reason="CLI permission inspection witness",
    )

    actors = run_cli(["actors"], env=env)
    assert actors.exit_code == 0
    assert any(
        actor["id"] == target.actor.id and actor["name"] == "inspectable-expert"
        for actor in actors.envelope["data"]["actors"]
    )
    assert target.actor.id in run_cli(["actors"], env=env, tty=True).stdout

    permissions = run_cli(["permissions", target.actor.id], env=env)
    assert permissions.exit_code == 0
    assert permissions.envelope["data"]["actor"] == target.actor.id
    assert any(
        grant["act"] == "instances.publish"
        for grant in permissions.envelope["data"]["grants"]
    )
    assert "instances.publish" in run_cli(
        ["permissions", target.actor.id], env=env, tty=True
    ).stdout

    scopes = run_cli(["scopes"], env=env)
    assert any(scope["id"] == project.id for scope in scopes.envelope["data"]["scopes"])
    assert project.id in run_cli(["scopes"], env=env, tty=True).stdout


def test_actor_administration_reads_require_the_new_operator_grants(
    agent_env: dict[str, str], operator: sp.Session
) -> None:
    actor_id = operator.me.actor.id
    for argv, act in (
        (["actors"], "actors.list"),
        (["permissions", actor_id], "actors.permissions"),
    ):
        refused = run_cli(argv, env=agent_env)
        assert refused.exit_code == 5
        assert act in refused.envelope["error"]["message"]
        assert "missing perform grant" in refused.envelope["error"]["message"]


def test_operator_can_add_grant_and_revoke_with_one_time_credential_delivery(
    env: dict[str, str], cli_world: CliWorld
) -> None:
    added = run_cli(
        [
            "actor-add",
            "cli-admin-target",
            "--kind",
            "human",
            "--role",
            "expert",
            "--reason",
            "CLI administration witness",
        ],
        env=env,
    )
    assert added.exit_code == 0
    data = added.envelope["data"]
    actor_id = data["actor"]["id"]
    credential = data["credential"]
    assert credential.startswith("sp_ak_")
    assert added.stdout.count(credential) == 1
    assert cli_world.login(sp.Credential(credential)).me.actor.id == actor_id

    granted = run_cli(
        [
            "actor-grant",
            actor_id,
            "--act",
            "actors.alias",
            "--effect",
            "perform",
            "--scope",
            sp.ROOT,
            "--reason",
            "dan aliases his own identities",
        ],
        env=env,
    )
    assert granted.exit_code == 0
    assert granted.envelope["data"]["grant"] == {
        "act": "actors.alias",
        "effect": "perform",
        "scope": sp.ROOT,
        "expires_at": None,
        "attributes": {},
    }

    with_quota = run_cli(
        [
            "actor-grant",
            actor_id,
            "--act",
            "manifests.recall",
            "--effect",
            "perform",
            "--scope",
            sp.ROOT,
            "--attributes",
            '{"quota": 10}',
            "--reason",
            "dan may recall ten manifests this quarter",
        ],
        env=env,
    )
    assert with_quota.exit_code == 0
    assert with_quota.envelope["data"]["grant"]["attributes"] == {"quota": 10}
    assert "attributes" in with_quota.stdout

    not_json = run_cli(
        [
            "actor-grant",
            actor_id,
            "--act",
            "manifests.recall",
            "--effect",
            "perform",
            "--scope",
            sp.ROOT,
            "--attributes",
            "quota=10",
            "--reason",
            "attributes are JSON, not an assignment",
        ],
        env=env,
    )
    assert not_json.exit_code != 0
    assert "--attributes is not JSON" in not_json.envelope["error"]["message"]

    revoked = run_cli(
        ["actor-revoke", actor_id, "--reason", "the CLI witness is done"], env=env
    )
    assert revoked.exit_code == 0
    assert revoked.envelope["data"]["actor"]["revoked_at"] is not None
    with pytest.raises(sp.AuthenticationError, match="revoked"):
        cli_world.login(sp.Credential(credential))


def test_actor_grant_preserves_excess_grant_refusal(
    env: dict[str, str], cli_world: CliWorld, operator: sp.Session
) -> None:
    administrator = operator.actors.add(
        name="attenuated-cli-admin",
        kind="human",
        grants=[
            sp.Grant(act="actors.grant", scope_id=sp.ROOT, effect="perform"),
            sp.Grant(act="actors.mint", scope_id=sp.ROOT, effect="perform"),
        ],
        reason="exercise excess-grant refusal through the CLI",
    )
    target = operator.actors.add(
        name="attenuated-cli-target",
        kind="agent",
        grants=[],
        reason="receive no excess authority",
    )
    administrator_env = {
        "SP_GATE_URL": cli_world.url,
        "SP_API_KEY": raw_api_key(administrator.credential),
    }
    refused = run_cli(
        [
            "actor-grant",
            target.actor.id,
            "--act",
            "instances.publish",
            "--effect",
            "perform",
            "--scope",
            sp.ROOT,
            "--reason",
            "an administrator may not widen its own reach",
        ],
        env=administrator_env,
    )
    assert refused.exit_code == 5
    assert refused.envelope["error"]["type"] == "AuthorizationRefused"
    assert "excess grant" in refused.envelope["error"]["message"]


def test_credential_delivered_once_is_actionable_and_never_leaks_a_key(
    operator: sp.Session,
) -> None:
    actor = operator.actors.add(
        name="credential-less-cli-witness",
        kind="human",
        role="expert",
        reason="shape the typed CLI recovery",
    ).actor
    refusal = translate(
        sp.CredentialDeliveredOnce(
            "credential delivered exactly once; revoke the actor and add it again",
            actor=actor,
        ),
        address=None,
        argv=["actor-add", actor.name],
    )
    machine, human = io.StringIO(), io.StringIO()
    assert emit_refusal(refusal, machine=True, stdout=machine, stderr=human) == 9
    envelope = json.loads(machine.getvalue())
    assert envelope["error"]["type"] == "CredentialDeliveredOnce"
    assert envelope["error"]["actor"]["id"] == actor.id
    assert envelope["next"][0]["argv"] == [
        "sp",
        "actor-revoke",
        actor.id,
        "--reason",
        "credential delivered once and lost; replacing the actor",
    ]
    assert "sp_ak_" not in machine.getvalue()


# --------------------------------------------------------------------------
# Reading instances


def test_list_keeps_two_project_scopes_apart(
    env: dict[str, str], operator: sp.Session
) -> None:
    alpha = operator.scopes.create(
        parent=sp.ROOT, path="alpha", reason="a first project"
    )
    beta = operator.scopes.create(
        parent=sp.ROOT, path="beta", reason="a second project"
    )
    make_instruction(operator, "alpha-brief", {"text": "alpha"}, scope=alpha.id)
    make_instruction(operator, "beta-brief", {"text": "beta"}, scope=beta.id)

    listed = run_cli(["list", "--scope", alpha.id], env=env)
    assert listed.exit_code == 0
    addresses = [row["address"] for row in listed.envelope["data"]["instances"]]
    assert addresses == ["sp://instruction/alpha-brief"]

    other = run_cli(["list", "--scope", beta.id], env=env)
    assert [row["address"] for row in other.envelope["data"]["instances"]] == [
        "sp://instruction/beta-brief"
    ]

    human = run_cli(["list", "--scope", alpha.id], env=env, tty=True)
    assert "sp://instruction/alpha-brief" in human.stdout
    assert "sp://instruction/beta-brief" not in human.stdout


def test_list_requires_a_scope(env: dict[str, str]) -> None:
    """Even argparse's own usage errors keep the envelope promise."""
    refused = run_cli(["list"], env=env)
    assert refused.exit_code == 2
    assert refused.stderr == ""
    assert refused.envelope["error"]["type"] == "Usage"
    assert "--scope" in refused.envelope["error"]["message"]

    human = run_cli(["list"], env=env, tty=True)
    assert human.exit_code == 2
    assert human.stdout == ""
    assert "--scope" in human.stderr


def test_list_narrows_by_kind_and_limit(
    env: dict[str, str], operator: sp.Session
) -> None:
    scope = operator.scopes.create(
        parent=sp.ROOT, path="mixed", reason="mixed-kind project"
    )
    make_instruction(operator, "mixed-one", {"text": "one"}, scope=scope.id)
    make_instruction(operator, "mixed-two", {"text": "two"}, scope=scope.id)
    operator.instances.create(
        kind="retrieval-profile",
        name="mixed-profile",
        using="demo-qa",
        reason="birth a config-backed instance",
        scope=scope.id,
    )

    everything = run_cli(["list", "--scope", scope.id], env=env)
    assert everything.envelope["data"]["count"] == 3

    instructions = run_cli(
        ["list", "--scope", scope.id, "--kind", "instruction"], env=env
    )
    assert {row["kind"] for row in instructions.envelope["data"]["instances"]} == {
        "instruction"
    }

    limited = run_cli(["list", "--scope", scope.id, "--limit", "1"], env=env)
    assert len(limited.envelope["data"]["instances"]) == 1
    assert limited.envelope["data"]["count"] == 1


def test_show_prints_resolved_version_pin_scope_and_content(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "show-me", {"text": "first"})
    handle = operator.instances.select(address)

    piped = run_cli(["show", address], env=env)
    assert piped.exit_code == 0
    data = piped.envelope["data"]
    assert data["address"] == address
    assert data["resolved"] == f"{address}@v1"
    assert data["pin"] == handle.pin
    assert data["scope"] == sp.ROOT
    assert data["kind"] == "instruction"
    assert data["by"] == operator.me.actor.id
    assert data["reason"] == "birth show-me"
    assert data["content"] == {"text": "first"}

    human = run_cli(["show", address], env=env, tty=True)
    assert handle.pin in human.stdout
    assert "@v1" in human.stdout
    assert "first" in human.stdout


def test_show_works_for_a_kind_with_no_document_payload(
    env: dict[str, str], operator: sp.Session
) -> None:
    operator.instances.create(
        kind="retrieval-profile",
        name="shown-profile",
        using="demo-qa",
        reason="birth a config-backed instance",
        scope=sp.ROOT,
    )
    shown = run_cli(["show", "sp://retrieval-profile/shown-profile"], env=env)
    assert shown.exit_code == 0
    data = shown.envelope["data"]
    assert data["content"] is None
    assert data["content_available"] is False
    assert data["resolved"] == "sp://retrieval-profile/shown-profile@v1"


def test_history_interleaves_versions_and_content_revisions(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "storied", {"text": "one"})
    handle = operator.instances.select(address)
    handle.publish(content={"text": "two"}, reason="second thought")
    operator.instances.revise(
        address, digest="b" * 64, reason="attest an external drift"
    )

    piped = run_cli(["history", address], env=env)
    assert piped.exit_code == 0
    rows = piped.envelope["data"]["history"]
    assert [(row["role"], row["version"]) for row in rows] == [
        ("instance-version", 1),
        ("instance-version", 2),
        ("content-revision", 2),
    ]
    assert rows[1]["reason"] == "second thought"

    human = run_cli(["history", address], env=env, tty=True)
    assert "content-revision" in human.stdout
    assert "second thought" in human.stdout


# --------------------------------------------------------------------------
# get: raw content, never an envelope


def test_get_prints_raw_content_and_never_an_envelope(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "gettable", {"threshold": 1000})

    piped = run_cli(["get", address], env=env)
    assert piped.exit_code == 0
    assert piped.stderr == ""
    assert json.loads(piped.stdout) == {"threshold": 1000}
    assert "schema_version" not in piped.stdout

    human = run_cli(["get", address], env=env, tty=True)
    assert json.loads(human.stdout) == {"threshold": 1000}


def test_get_text_unwraps_an_exact_text_document(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "prompt-doc", {"text": "Be brief.\nBe kind."})

    unwrapped = run_cli(["get", address, "--text"], env=env)
    assert unwrapped.exit_code == 0
    assert unwrapped.stdout == "Be brief.\nBe kind."


def test_get_text_refuses_a_richer_shape(
    env: dict[str, str], operator: sp.Session
) -> None:
    address = make_instruction(operator, "not-a-doc", {"text": "hi", "lang": "en"})
    refused = run_cli(["get", address, "--text"], env=env)
    assert refused.exit_code == 2
    assert refused.envelope["error"]["type"] == "Usage"
    assert "--text" in refused.envelope["error"]["message"]


def test_get_output_writes_one_named_file_and_prints_a_receipt(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "downloadable", {"text": "on disk"})
    handle = operator.instances.select(address)
    target = tmp_path / "downloadable.txt"

    receipt = run_cli(
        ["get", address, "--text", "--output", str(target)], env=env
    )
    assert receipt.exit_code == 0
    assert target.read_text(encoding="utf-8") == "on disk"
    data = receipt.envelope["data"]
    assert data["output"] == str(target)
    assert data["resolved"] == f"{address}@v1"
    assert data["pin"] == handle.pin
    assert list(tmp_path.iterdir()) == [target]


# --------------------------------------------------------------------------
# Writes


def test_publish_advances_the_version_and_prints_the_new_pin(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "publishable", {"text": "v1 text"})
    payload = tmp_path / "next.txt"
    payload.write_text("v2 text", encoding="utf-8")

    published = run_cli(
        ["publish", address, "--text", str(payload), "--reason", "raise it", "--yes"],
        env=env,
    )
    assert published.exit_code == 0
    data = published.envelope["data"]
    assert data["published"] == f"{address}@v2"
    assert data["version"] == 2

    handle = operator.instances.select(address)
    assert handle.pin == data["pin"]
    assert handle.content() == {"text": "v2 text"}

    # The falsifier: a version published through the SDK behind the CLI's
    # back is what the next `get`/`show` reports — nothing is cached.
    third = handle.publish(content={"text": "v3 text"}, reason="published elsewhere")
    assert run_cli(["get", address, "--text"], env=env).stdout == "v3 text"
    reshown = run_cli(["show", address], env=env).envelope["data"]
    assert reshown["resolved"] == f"{address}@v3"
    assert reshown["pin"] == third.id


def test_publish_on_a_tty_shows_a_diff_and_confirms(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "confirmable", {"text": "before"})
    payload = tmp_path / "after.txt"
    payload.write_text("after", encoding="utf-8")
    argv = ["publish", address, "--text", str(payload), "--reason", "change it"]

    declined = run_cli(argv, env=env, tty=True, stdin="n\n")
    assert declined.exit_code == 2
    assert "-before" in declined.stdout
    assert "+after" in declined.stdout
    assert operator.instances.select(address).content() == {"text": "before"}

    confirmed = run_cli(argv, env=env, tty=True, stdin="y\n")
    assert confirmed.exit_code == 0
    assert "-before" in confirmed.stdout
    assert "+after" in confirmed.stdout
    assert operator.instances.select(address).content() == {"text": "after"}


def test_publish_without_yes_off_a_tty_exits_2_with_the_runnable_fix(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "unconfirmed", {"text": "before"})
    payload = tmp_path / "after.txt"
    payload.write_text("after", encoding="utf-8")

    refused = run_cli(
        ["publish", address, "--text", str(payload), "--reason", "change it"], env=env
    )
    assert refused.exit_code == 2
    assert refused.stderr == ""
    envelope = refused.envelope
    assert envelope["error"]["type"] == "ConfirmationRequired"
    assert envelope["next"][0]["argv"][-1] == "--yes"
    assert operator.instances.select(address).content() == {"text": "before"}


def test_dry_run_diffs_without_writing(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "dry-run-me", {"text": "before"})
    payload = tmp_path / "after.json"
    payload.write_text(json.dumps({"text": "after"}), encoding="utf-8")

    dry = run_cli(
        [
            "publish",
            address,
            "--content",
            str(payload),
            "--reason",
            "change it",
            "--dry-run",
        ],
        env=env,
    )
    assert dry.exit_code == 0
    data = dry.envelope["data"]
    assert data["dry_run"] is True
    assert any(line.startswith("+") for line in data["diff"])
    assert operator.instances.select(address).content() == {"text": "before"}


def test_publish_content_must_be_a_json_object(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "typed-payload", {"text": "before"})
    payload = tmp_path / "broken.json"
    payload.write_text("[1, 2, 3]", encoding="utf-8")

    refused = run_cli(
        [
            "publish",
            address,
            "--content",
            str(payload),
            "--reason",
            "change it",
            "--yes",
        ],
        env=env,
    )
    assert refused.exit_code == 2
    assert refused.envelope["error"]["type"] == "Usage"


def test_propose_parks_a_decision_and_exits_zero(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    address = make_instruction(operator, "proposable", {"text": "before"})
    payload = tmp_path / "after.txt"
    payload.write_text("after", encoding="utf-8")

    parked = run_cli(
        ["propose", address, "--text", str(payload), "--reason", "ask first", "--yes"],
        env=env,
    )
    assert parked.exit_code == 0
    data = parked.envelope["data"]
    assert data["status"] == "pending"
    decision = operator.decisions.get(data["parked"])
    assert decision.act == "instances.publish"
    assert operator.instances.select(address).content() == {"text": "before"}

    listed = run_cli(["pending"], env=env)
    parked_ids = {row["decision"] for row in listed.envelope["data"]["pending"]}
    assert data["parked"] in parked_ids

    read = run_cli(["decision", data["parked"]], env=env)
    assert read.exit_code == 0
    assert read.envelope["data"]["act"] == "instances.publish"
    assert read.envelope["data"]["status"] == "pending"

    human = run_cli(["decision", data["parked"]], env=env, tty=True)
    assert "instances.publish" in human.stdout


# --------------------------------------------------------------------------
# The typed refusal matrix — both output modes


def test_approval_required_surfaces_the_parked_decision_and_exits_6(
    env: dict[str, str],
    agent_env: dict[str, str],
    operator: sp.Session,
    tmp_path: Path,
) -> None:
    address = make_instruction(operator, "governed", {"text": "before"})
    payload = tmp_path / "after.txt"
    payload.write_text("after", encoding="utf-8")
    argv = [
        "publish",
        address,
        "--text",
        str(payload),
        "--reason",
        "agent edit",
        "--yes",
    ]

    piped = run_cli(argv, env=agent_env)
    assert piped.exit_code == 6
    assert piped.stderr == ""
    error = piped.envelope["error"]
    assert error["type"] == "ApprovalRequired"
    assert error["decision"]["act"] == "instances.publish"
    assert error["decision"]["status"] == "pending"
    decision_id = error["decision"]["id"]
    assert operator.decisions.get(decision_id).status == "pending"
    assert piped.envelope["next"][0]["argv"] == ["sp", "decision", decision_id]
    assert operator.instances.select(address).content() == {"text": "before"}

    human = run_cli(argv, env=agent_env, tty=True)
    assert human.exit_code == 6
    assert human.stdout == ""
    assert "ApprovalRequired" in human.stderr
    assert "sp://decision/" in human.stderr
    assert "Traceback" not in human.stderr


def test_stale_subject_names_pinned_and_current_and_exits_7(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    """The offline-edit conflict: publishing from the @vN a get receipt printed,
    after the subject has moved on."""
    address = make_instruction(operator, "racing", {"text": "before"})
    v1 = operator.instances.select(address)
    v2 = v1.publish(content={"text": "somebody else"}, reason="a concurrent edit")
    payload = tmp_path / "after.txt"
    payload.write_text("after", encoding="utf-8")
    argv = [
        "publish",
        f"{address}@v1",
        "--text",
        str(payload),
        "--reason",
        "lose the race",
        "--yes",
    ]

    piped = run_cli(argv, env=env)
    assert piped.exit_code == 7
    assert piped.stderr == ""
    error = piped.envelope["error"]
    assert error["type"] == "StaleSubject"
    assert error["pinned"] == v1.pin
    assert error["current"] == v2.id
    # Both follow-ups speak the mutable address — re-running against the pin
    # that just went stale could only fail again.
    steps = [step["argv"] for step in piped.envelope["next"]]
    assert ["sp", "show", address] in steps
    assert steps[1] == ["sp", *argv[:1], address, *argv[2:]]
    assert f"{address}@v1" not in {token for step in steps for token in step}
    assert operator.instances.select(address).content() == {"text": "somebody else"}

    human = run_cli(argv, env=env, tty=True, stdin="y\n")
    assert human.exit_code == 7
    assert human.stdout == ""
    assert "StaleSubject" in human.stderr
    assert "pinned" in human.stderr and "current" in human.stderr
    assert v1.pin in human.stderr and v2.id in human.stderr
    assert "Traceback" not in human.stderr


def test_not_found_exits_3_in_both_modes(env: dict[str, str]) -> None:
    piped = run_cli(["get", "sp://instruction/does-not-exist"], env=env)
    assert piped.exit_code == 3
    assert piped.stderr == ""
    envelope = piped.envelope
    assert envelope["status"] == "error"
    assert envelope["error"]["type"] == "NotFound"
    assert envelope["next"]

    human = run_cli(["get", "sp://instruction/does-not-exist"], env=env, tty=True)
    assert human.exit_code == 3
    assert human.stdout == ""
    assert "NotFound" in human.stderr
    assert "Traceback" not in human.stderr


def test_authentication_error_exits_4_in_both_modes(env: dict[str, str]) -> None:
    bad = {**env, "SP_API_KEY": "sp_ak_" + "x" * 43}
    piped = run_cli(["whoami"], env=bad)
    assert piped.exit_code == 4
    assert piped.stderr == ""
    assert piped.envelope["error"]["type"] == "AuthenticationError"
    assert piped.envelope["next"][0]["argv"] == ["sp", "whoami"]

    human = run_cli(["whoami"], env=bad, tty=True)
    assert human.exit_code == 4
    assert human.stdout == ""
    assert "AuthenticationError" in human.stderr
    assert "Traceback" not in human.stderr


def test_missing_credential_exits_4(env: dict[str, str]) -> None:
    refused = run_cli(["whoami"], env={"SP_GATE_URL": env["SP_GATE_URL"]})
    assert refused.exit_code == 4
    assert "SP_API_KEY" in refused.envelope["error"]["message"]


def test_missing_gate_exits_2(env: dict[str, str]) -> None:
    refused = run_cli(["whoami"], env={"SP_API_KEY": env["SP_API_KEY"]})
    assert refused.exit_code == 2
    assert "SP_GATE_URL" in refused.envelope["error"]["message"]


def test_authorization_refused_exits_5_in_both_modes(
    env: dict[str, str], operator: sp.Session
) -> None:
    operator.instances.create(
        kind="retrieval-profile",
        name="ungettable",
        using="demo-qa",
        reason="birth a config-backed instance",
        scope=sp.ROOT,
    )
    address = "sp://retrieval-profile/ungettable"

    piped = run_cli(["get", address], env=env)
    assert piped.exit_code == 5
    assert piped.stderr == ""
    error = piped.envelope["error"]
    assert error["type"] == "AuthorizationRefused"
    assert "document-payload" in error["message"]
    assert piped.envelope["next"]

    human = run_cli(["get", address], env=env, tty=True)
    assert human.exit_code == 5
    assert human.stdout == ""
    assert "AuthorizationRefused" in human.stderr
    assert "Traceback" not in human.stderr


def test_conflict_exits_8(
    env: dict[str, str], operator: sp.Session, tmp_path: Path
) -> None:
    operator.instances.create(
        kind="retrieval-profile",
        name="unpublishable",
        using="demo-qa",
        reason="birth a config-backed instance",
        scope=sp.ROOT,
    )
    payload = tmp_path / "after.json"
    payload.write_text(json.dumps({"text": "after"}), encoding="utf-8")

    argv = [
        "publish",
        "sp://retrieval-profile/unpublishable",
        "--content",
        str(payload),
        "--reason",
        "wrong family",
        "--yes",
    ]
    refused = run_cli(argv, env=env)
    assert refused.exit_code == 8
    assert refused.stderr == ""
    assert refused.envelope["error"]["type"] == "Conflict"
    assert "document-payload" in refused.envelope["error"]["message"]

    human = run_cli(argv, env=env, tty=True)
    assert human.exit_code == 8
    assert human.stdout == ""
    assert "Conflict" in human.stderr
    assert "Traceback" not in human.stderr


def test_a_typed_refusals_fields_survive_into_both_modes() -> None:
    """The passthrough claim itself: an AuthorizationRefused carrying actor,
    act, scope and missing reaches both renderings with its fields intact."""
    refusal = translate(
        sp.AuthorizationRefused(
            "gate returned 403: missing perform grant",
            actor="sp://actor/noam",
            act="instances.publish",
            scope="sp://scope/beacon",
            missing="perform",
        ),
        address="sp://instruction/house-style",
        argv=["publish", "sp://instruction/house-style"],
    )
    assert refusal.exit_code == 5

    machine, human = io.StringIO(), io.StringIO()
    assert emit_refusal(refusal, machine=True, stdout=machine, stderr=human) == 5
    error = json.loads(machine.getvalue())["error"]
    assert error["actor"] == "sp://actor/noam"
    assert error["act"] == "instances.publish"
    assert error["scope"] == "sp://scope/beacon"
    assert error["missing"] == "perform"
    assert human.getvalue() == ""

    out, err = io.StringIO(), io.StringIO()
    assert emit_refusal(refusal, machine=False, stdout=out, stderr=err) == 5
    assert out.getvalue() == ""
    for value in ("sp://actor/noam", "instances.publish", "sp://scope/beacon"):
        assert value in err.getvalue()


# --------------------------------------------------------------------------
# Address discipline and the no-local-files law


def test_a_non_canonical_address_is_refused_with_the_corrected_form(
    env: dict[str, str], operator: sp.Session
) -> None:
    make_instruction(operator, "canonical", {"text": "hi"})
    refused = run_cli(["show", "instruction/canonical"], env=env)
    assert refused.exit_code == 2
    error = refused.envelope["error"]
    assert error["type"] == "Usage"
    assert "sp://instruction/canonical" in error["message"]
    assert refused.envelope["next"][0]["argv"] == [
        "sp",
        "show",
        "sp://instruction/canonical",
    ]


def test_only_get_output_writes_a_file(
    env: dict[str, str], operator: sp.Session, tmp_path: Path, monkeypatch
) -> None:
    address = make_instruction(operator, "no-files", {"text": "before"})
    payload = tmp_path / "inputs" / "after.txt"
    payload.parent.mkdir()
    payload.write_text("after", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    for argv in (
        ["whoami"],
        ["grants"],
        ["list", "--scope", sp.ROOT],
        ["show", address],
        ["history", address],
        ["get", address],
        ["get", address, "--text"],
        ["publish", address, "--text", str(payload), "--reason", "write", "--yes"],
        ["propose", address, "--text", str(payload), "--reason", "park", "--yes"],
        ["pending"],
    ):
        run_cli(argv, env=env)
    assert list(workspace.iterdir()) == []

    receipt = run_cli(["get", address, "--output", "content.json"], env=env)
    assert receipt.exit_code == 0
    assert [path.name for path in workspace.iterdir()] == ["content.json"]


def test_json_flag_forces_the_envelope_on_a_tty(
    env: dict[str, str], operator: sp.Session
) -> None:
    forced = run_cli(["whoami", "--json"], env=env, tty=True)
    assert forced.exit_code == 0
    assert forced.envelope["status"] == "ok"

    before_verb = run_cli(["--json", "whoami"], env=env, tty=True)
    assert before_verb.envelope["status"] == "ok"


def test_gate_flag_overrides_the_environment(
    cli_world: CliWorld, env: dict[str, str]
) -> None:
    overridden = run_cli(
        ["whoami", "--gate", cli_world.url],
        env={"SP_GATE_URL": "http://127.0.0.1:1", "SP_API_KEY": env["SP_API_KEY"]},
    )
    assert overridden.exit_code == 0
    assert overridden.envelope["data"]["gate"] == cli_world.url


def test_the_entry_function_defaults_to_the_process_environment(
    env: dict[str, str], monkeypatch
) -> None:
    monkeypatch.setenv("SP_GATE_URL", env["SP_GATE_URL"])
    monkeypatch.setenv("SP_API_KEY", env["SP_API_KEY"])
    out, err = io.StringIO(), io.StringIO()
    assert main(["whoami"], stdout=out, stderr=err) == 0
    assert json.loads(out.getvalue())["data"]["actor"]["name"] == "maya"
    assert os.environ["SP_GATE_URL"] == env["SP_GATE_URL"]
