"""T03 — the client identity: World / Session / Credential (P1 + P2).

Every test speaks the public SDK against the in-process gate (the one seam);
the only exceptions are the contract's physical witnesses: raw sqlite rows
for hash-at-rest, raw cookies for the any-channel self-read, and a source
scan for the dead module-level transport.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

import sp
from sp.gate import mint_login_link
from sp.records import Grant
from sp.local import InProcessGate, InProcessGateServer, raw_api_key


@dataclass(frozen=True)
class IdentityWorld:
    data_dir: Path
    bootstrap: sp.ActorCreated
    world: sp.World
    operator: sp.Session
    mount: InProcessGate


@pytest.fixture
def identity_world(
    tmp_path: Path, gate_server: InProcessGateServer
) -> IdentityWorld:
    data_dir = tmp_path / "gate"
    bootstrap = sp.init_gate(data_dir, operator="maya")
    mount = gate_server.mount(data_dir)
    world = sp.connect(mount.url)
    current = IdentityWorld(
        data_dir=data_dir,
        bootstrap=bootstrap,
        world=world,
        operator=world.login(bootstrap.credential),
        mount=mount,
    )
    try:
        yield current
    finally:
        world.close()
        mount.terminate()
        mount.wait(timeout=10)


def test_env_form_connect_and_login_read_the_environment(
    identity_world: IdentityWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SP_GATE_URL", identity_world.mount.url)
    monkeypatch.setenv(
        "SP_API_KEY", raw_api_key(identity_world.bootstrap.credential)
    )
    with sp.connect() as world:
        gate = world.login()
        assert (gate.me.name, gate.me.channel) == ("maya", "bearer")


def test_connect_and_login_refuse_loudly_when_the_environment_is_empty(
    monkeypatch: pytest.MonkeyPatch, identity_world: IdentityWorld
) -> None:
    monkeypatch.delenv("SP_GATE_URL", raising=False)
    monkeypatch.delenv("SP_API_KEY", raising=False)
    with pytest.raises(ValueError, match="SP_GATE_URL"):
        sp.connect()
    with pytest.raises(sp.AuthenticationError, match="SP_API_KEY"):
        identity_world.world.login()


def test_explicit_arguments_always_beat_the_environment(
    identity_world: IdentityWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Garbage environment + valid explicit -> works.
    monkeypatch.setenv("SP_GATE_URL", "http://127.0.0.1:1/nowhere")
    monkeypatch.setenv("SP_API_KEY", "sp_ak_garbage")
    with sp.connect(identity_world.mount.url) as world:
        maya = world.login(identity_world.bootstrap.credential)
        assert maya.me.name == "maya"
    # Valid environment + garbage explicit -> fails.
    monkeypatch.setenv("SP_GATE_URL", identity_world.mount.url)
    monkeypatch.setenv(
        "SP_API_KEY", raw_api_key(identity_world.bootstrap.credential)
    )
    with sp.connect() as world:
        with pytest.raises(sp.AuthenticationError):
            world.login(sp.Credential("sp_ak_garbage"))


def test_a_wrong_or_revoked_key_fails_at_login_never_on_the_tenth_call(
    identity_world: IdentityWorld,
) -> None:
    with pytest.raises(sp.AuthenticationError, match="401"):
        identity_world.world.login(sp.Credential("sp_ak_not-a-key"))
    dan = identity_world.operator.actors.add(
        name="dan", kind="human", role="expert", reason="revocation witness"
    )
    identity_world.world.login(dan.credential)  # valid before revocation
    identity_world.operator.revoke_actor(dan.actor.id, reason="witness revocation")
    with pytest.raises(sp.AuthenticationError):
        identity_world.world.login(dan.credential)


def test_two_sessions_share_the_one_pooled_client(
    identity_world: IdentityWorld,
) -> None:
    dan = identity_world.operator.actors.add(
        name="dan", kind="human", role="expert", reason="pool witness"
    )
    dan_session = identity_world.world.login(dan.credential)
    assert dan_session._world._client is identity_world.operator._world._client
    assert isinstance(identity_world.world._client, httpx.Client)


def test_src_sp_has_zero_module_level_httpx_request_calls() -> None:
    root = Path(sp.__file__).parent
    offenders = [
        path.name
        for path in sorted(root.rglob("*.py"))
        if "httpx.request(" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_sessions_are_frozen_and_expose_no_key(
    identity_world: IdentityWorld,
) -> None:
    maya = identity_world.operator
    with pytest.raises(AttributeError, match="frozen"):
        maya.key = "sp_ak_other"  # type: ignore[attr-defined]
    with pytest.raises(AttributeError, match="frozen"):
        maya.me = None  # type: ignore[misc]
    with pytest.raises(AttributeError, match="frozen"):
        del maya.me
    assert not hasattr(maya, "key")
    assert not hasattr(type(maya), "from_key_file")


def test_session_close_is_logical_and_the_pool_survives(
    identity_world: IdentityWorld,
) -> None:
    dan = identity_world.operator.actors.add(
        name="dan", kind="human", role="expert", reason="close witness"
    )
    dan_session = identity_world.world.login(dan.credential)
    dan_session.close()
    with pytest.raises(RuntimeError, match="closed"):
        dan_session.my_grants()
    # The shared pool is untouched: maya keeps working on the same World.
    assert identity_world.operator.me.name == "maya"
    assert len(identity_world.operator.list_actors()) == 2


def test_world_close_closes_the_pool_for_every_session(
    tmp_path: Path, gate_server: InProcessGateServer
) -> None:
    data_dir = tmp_path / "gate"
    bootstrap = sp.init_gate(data_dir, operator="maya")
    mount = gate_server.mount(data_dir)
    try:
        with sp.connect(mount.url) as world:
            maya = world.login(bootstrap.credential)
            assert maya.me.name == "maya"
        with pytest.raises(RuntimeError):
            maya.list_actors()  # the pool is gone, loudly
    finally:
        mount.terminate()
        mount.wait(timeout=10)


def test_me_and_my_grants_need_no_admin_authority(
    identity_world: IdentityWorld,
) -> None:
    narrow = identity_world.operator.actors.add(
        name="bot",
        kind="agent",
        grants=[
            Grant(
                act="resolutions.mint",
                scope_id="sp://scope/root",
                effect="perform",
            )
        ],
        reason="self-read witness",
    )
    bot = identity_world.world.login(narrow.credential)
    assert bot.me.name == "bot"
    assert bot.me.channel == "bearer"
    assert bot.me.actor.kind == "agent"
    assert [
        (grant.act, grant.effect) for grant in bot.my_grants()
    ] == [("resolutions.mint", "perform")]


def test_session_grants_answers_the_browser_channel_too(
    identity_world: IdentityWorld,
) -> None:
    dan = identity_world.operator.actors.add(
        name="dan", kind="human", role="expert", reason="channel witness"
    )
    nonce = mint_login_link(identity_world.data_dir, actor_id=dan.actor.id)
    with httpx.Client(base_url=identity_world.mount.url, timeout=10.0) as client:
        redirect = client.get(
            "/session/login", params={"token": nonce}, follow_redirects=False
        )
        assert redirect.status_code == 303
        response = client.get("/session/grants")
        assert response.status_code == 200
        assert {row["act"] for row in response.json()} == {
            grant.act
            for grant in identity_world.operator.permissions(dan.actor.id)
        }


def test_actors_add_takes_exactly_one_authority_shape(
    identity_world: IdentityWorld,
) -> None:
    maya = identity_world.operator
    grant = Grant(
        act="resolutions.mint", scope_id="sp://scope/root", effect="perform"
    )
    with pytest.raises(ValueError, match="exactly one authority shape"):
        maya.actors.add(name="x", kind="human", reason="no shape")
    with pytest.raises(ValueError, match="exactly one authority shape"):
        maya.actors.add(
            name="x", kind="human", role="expert", grants=[grant], reason="both"
        )
    with pytest.raises(ValueError, match="expires_at"):
        maya.actors.add(
            name="x",
            kind="human",
            role="expert",
            expires_at="2027-01-01T00:00:00+00:00",
            reason="expiry on a bundle",
        )


def test_remote_actor_add_then_login_needs_no_shared_disk(
    identity_world: IdentityWorld,
) -> None:
    # The server runs on its own data_dir; the client only ever speaks HTTP.
    # The receipt alone is enough to become dan and act.
    dan = identity_world.operator.actors.add(
        name="dan", kind="human", role="expert", reason="ADR 0006 witness"
    )
    dan_session = identity_world.world.login(dan.credential)
    assert dan_session.me.name == "dan"
    assert dan_session.my_grants()  # an authenticated act as the new actor
    # And nothing under the server's directory is a key file to share.
    assert not (identity_world.data_dir / "keys").exists()


def test_the_store_keeps_only_the_hash_and_writes_no_key_file(
    identity_world: IdentityWorld,
) -> None:
    dan = identity_world.operator.actors.add(
        name="dan", kind="human", role="expert", reason="hash witness"
    )
    for token in (
        raw_api_key(dan.credential),
        raw_api_key(identity_world.bootstrap.credential),
    ):
        assert token.startswith("sp_ak_")
        with sqlite3.connect(identity_world.data_dir / "gate.db") as connection:
            tables = [
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
            assert tables
            for table in tables:
                for row in connection.execute(f"SELECT * FROM {table}").fetchall():
                    for cell in row:
                        assert not (
                            isinstance(cell, str) and token in cell
                        ), f"plaintext key in {table}"
        on_disk = [
            path
            for path in identity_world.data_dir.rglob("*")
            if path.is_file()
            and token in path.read_bytes().decode("utf-8", "ignore")
        ]
        assert on_disk == []
    assert not (identity_world.data_dir / "keys").exists()


def test_no_repr_or_dump_path_can_leak_the_credential(
    identity_world: IdentityWorld,
) -> None:
    dan = identity_world.operator.actors.add(
        name="dan", kind="human", role="expert", reason="leak witness"
    )
    token = raw_api_key(dan.credential)
    dan_session = identity_world.world.login(dan.credential)
    for exposed in (
        dan,
        dan.credential,
        dan_session,
        identity_world.world,
        identity_world.bootstrap,
    ):
        assert token not in repr(exposed)
        assert token not in str(exposed)
    assert not hasattr(dan, "model_dump")
    assert not hasattr(dan.credential, "model_dump")
    assert not hasattr(dan, "key_path")
    assert not hasattr(identity_world.bootstrap, "key_path")
    # The server-internal receipt is the one other type that ever holds the
    # raw key — its repr must stay redacted too (field(repr=False)).
    from sp.store import IssuedActor

    issued = IssuedActor(actor=dan_session.me.actor, key=token)
    assert token not in repr(issued)
    assert token not in str(issued)


def test_credential_from_file_is_the_operator_side_convenience(
    identity_world: IdentityWorld, tmp_path: Path
) -> None:
    # The OPERATOR chose to keep a key on their own disk; the server wrote
    # nothing. from_file is a client-side read of the operator's file.
    key_file = tmp_path / "maya.token"
    key_file.write_text(
        raw_api_key(identity_world.bootstrap.credential) + "\n", encoding="utf-8"
    )
    maya = identity_world.world.login(sp.Credential.from_file(key_file))
    assert maya.me.name == "maya"


def test_the_old_identity_surface_is_gone() -> None:
    import sp.records as records

    for dead in ("Gate", "ActorRegistration", "Bootstrap"):
        assert not hasattr(sp, dead)
        assert dead not in sp.__all__
    assert not hasattr(records, "ActorRegistration")
    assert not hasattr(records, "Bootstrap")
    assert not hasattr(sp.Session, "from_key_file")
    for alive in ("connect", "World", "Session", "Credential", "ActorCreated"):
        assert alive in sp.__all__
