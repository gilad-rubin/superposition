"""U5 — browser sessions: one-time login link, signed cookie, governance fence.

The session layer references existing actors only (no second identity store),
raw actor keys never enter the browser, and a session attempting `actors.*`
renders the AARP refusal envelope on the wire.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from joserfc import jwt as joserfc_jwt

from sp.gate import (
    SESSION_COOKIE,
    _consume_login_link,
    _session_key,
    login_url,
    mint_login_link,
)
from sp.records import Grant
from sp.store import GateRefusal

from tests.test_slice4 import (
    World,
    memory_golden_handbook_world,
    memory_world,
    phoenix_world,
)

__all__ = ["memory_golden_handbook_world", "memory_world", "phoenix_world"]

pytestmark = pytest.mark.integration


def _login(world: World, actor: str) -> httpx.Client:
    """Redeem a fresh one-time link into a cookie-authenticated client."""
    url = login_url(world.data_dir, actor=actor, base_url=world.process.url)
    client = httpx.Client(base_url=world.process.url, timeout=10.0)
    response = client.get(url, follow_redirects=False)
    assert response.status_code == 303, response.text
    assert SESSION_COOKIE in response.cookies
    set_cookie = response.headers["set-cookie"]
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie
    return client


def test_login_link_grants_a_session_and_reads_ride_it(memory_world: World) -> None:
    client = _login(memory_world, "dan")
    try:
        me = client.get("/session/me")
        assert me.status_code == 200
        body = me.json()
        assert body["actor"]["name"] == "dan"
        assert body["channel"] == "session"
        # Sliding TTL: every session-authenticated response re-issues the cookie.
        assert SESSION_COOKIE in me.cookies

        # The four data seams answer to the session actor, no bearer anywhere.
        query = client.post("/query", json={"record": "instance"})
        assert query.status_code == 200
        assert query.json()["count"] >= 1
        assert client.get("/pending").status_code == 200
        assert client.get("/kinds").status_code == 200
        version = client.get(
            "/resolve", params={"identifier": "knowledge-base/handbook-kb"}
        )
        assert version.status_code == 200
        assert version.json()["role"] == "instance-version"
        # The Studio speaks only query/pending/kinds/resolve — enforced against
        # gate.ts by test_gate_client_speaks_only_the_sanctioned_seams. The
        # gate itself also serves /instances/select (session-gated like every
        # read) for the SDK's historical tag resolution — select(addr, at=…),
        # a fold resolve() cannot express — added by the scopes wave (0013).
        assert client.get(
            "/instances/select", params={"address": "knowledge-base/handbook-kb"}
        ).status_code == 200
    finally:
        client.close()


def test_login_link_is_single_use_and_expires(memory_world: World) -> None:
    world = memory_world
    url = login_url(world.data_dir, actor="dan", base_url=world.process.url)
    with httpx.Client(base_url=world.process.url, timeout=10.0) as client:
        assert client.get(url, follow_redirects=False).status_code == 303
        second = client.get(url, follow_redirects=False)
        assert second.status_code == 403
        body = second.json()
        assert body["decision"] is False
        assert "already used" in body["context"]["reason"]

        # An expired (but unused) link refuses and is consumed.
        nonce = mint_login_link(world.data_dir, actor_id="stale-target")
        link = world.data_dir / "login_links" / nonce
        payload = json.loads(link.read_text())
        payload["expires_at"] = time.time() - 1
        link.write_text(json.dumps(payload))
        expired = client.get(
            "/session/login", params={"token": nonce}, follow_redirects=False
        )
        assert expired.status_code == 403
        assert "expired" in expired.json()["context"]["reason"]
        assert not link.exists()


def test_login_link_is_single_use_under_concurrent_redemption(
    memory_world: World,
) -> None:
    nonce = mint_login_link(memory_world.data_dir, actor_id="sp://actor/race")
    start = threading.Barrier(3)
    outcomes: list[tuple[str, str]] = []

    def redeem() -> None:
        start.wait(timeout=2)
        try:
            outcomes.append(
                ("ok", _consume_login_link(memory_world.data_dir, nonce))
            )
        except GateRefusal as error:
            outcomes.append(("refused", str(error)))

    threads = [threading.Thread(target=redeem) for _ in range(2)]
    for thread in threads:
        thread.start()
    start.wait(timeout=2)
    for thread in threads:
        thread.join(timeout=2)

    assert [outcome for outcome, _detail in outcomes].count("ok") == 1
    assert [outcome for outcome, _detail in outcomes].count("refused") == 1


def test_forged_and_expired_session_cookies_are_rejected(memory_world: World) -> None:
    client = _login(memory_world, "dan")
    try:
        actor_id = client.get("/session/me").json()["actor"]["id"]
        cookie = client.cookies[SESSION_COOKIE]
        header, payload, signature = cookie.split(".")
        changed = "B" if signature[0] == "A" else "A"
        forged = f"{header}.{payload}.{changed}{signature[1:]}"
        client.cookies.set(SESSION_COOKIE, forged)
        assert client.get("/session/me").status_code == 401

        expired = joserfc_jwt.encode(
            {"alg": "HS256"},
            {"sub": actor_id, "exp": int(time.time()) - 1},
            _session_key(memory_world.data_dir),
        )
        client.cookies.set(SESSION_COOKIE, expired)
        assert client.get("/session/me").status_code == 401
    finally:
        client.close()


def test_session_rechecks_actor_expiry_and_sponsor_chain(memory_world: World) -> None:
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    expiring = memory_world.operator.actors.add(reason="test: delegated grants", 
        name="short-session",
        kind="agent",
        grants=[],
        expires_at=expires_at,
    )
    expiring_client = _login(memory_world, expiring.actor.name)
    try:
        time.sleep(1.1)
        expired = expiring_client.get("/session/me")
        assert expired.status_code == 403
        assert "expired" in expired.json()["context"]["reason"]
    finally:
        expiring_client.close()

    parent = memory_world.operator.actors.add(reason="test: delegated grants", 
        name="session-parent",
        kind="human",
        grants=[
            Grant(
                act="actors.mint",
                scope_id="sp://scope/root",
                effect="perform",
            )
        ],
    )
    parent_gate = memory_world.sp_world.login(parent.credential)
    child = parent_gate.actors.add(reason="test: delegated grants", 
        name="session-child",
        kind="agent",
        grants=[],
    )
    child_client = _login(memory_world, child.actor.name)
    try:
        memory_world.operator.revoke_actor(parent.actor.id, reason="offboard the sponsor")
        revoked = child_client.get("/session/me")
        assert revoked.status_code == 403
        assert "revoked ancestor" in revoked.json()["context"]["reason"]
    finally:
        child_client.close()


@pytest.mark.parametrize(
    "destination",
    ["//evil.example", "/\\evil.example", "/%2fevil.example", "/ bad"],
)
def test_login_redirect_stays_same_origin(
    memory_world: World, destination: str
) -> None:
    nonce = mint_login_link(
        memory_world.data_dir,
        actor_id=next(
            actor.id for actor in memory_world.operator.list_actors() if actor.name == "dan"
        ),
    )
    with httpx.Client(base_url=memory_world.process.url, timeout=10.0) as client:
        response = client.get(
            "/session/login",
            params={"token": nonce, "next": destination},
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_session_attempting_actors_star_renders_the_refusal_envelope(
    memory_world: World,
) -> None:
    client = _login(memory_world, "maya")
    try:
        # maya is the operator — over BEARER she may govern actors; the same
        # actor over a SESSION may not: the fence is the channel, not the actor.
        actor_id = client.get("/session/me").json()["actor"]["id"]
        actor_routes = [
            (
                "POST",
                "/actors",
                {"name": "smuggled", "kind": "human", "role": "expert"},
                "actors.register",
            ),
            ("GET", "/actors", None, "actors.list"),
            (
                "POST",
                "/actors/mint",
                {"name": "smuggled", "kind": "human", "grants": []},
                "actors.mint",
            ),
            ("POST", f"/actors/{actor_id}/revoke", None, "actors.revoke"),
            (
                "GET",
                f"/actors/{actor_id}/permissions",
                None,
                "actors.permissions",
            ),
            (
                "POST",
                f"/actors/{actor_id}/grants",
                {
                    "act": "instances.create",
                    "scope_id": "sp://scope/root",
                    "effect": "perform",
                },
                "actors.grant",
            ),
            (
                "PUT",
                f"/actors/{actor_id}/aliases/test",
                {"alias": "smuggled"},
                "actors.alias",
            ),
        ]
        for method, path, payload, expected_act in actor_routes:
            headers = (
                {"Idempotency-Key": uuid.uuid4().hex} if method != "GET" else None
            )
            response = client.request(method, path, json=payload, headers=headers)
            assert response.status_code == 403, (method, path, response.text)
            body = response.json()
            assert set(body) == {"decision", "context"}, body
            assert body["decision"] is False
            context = body["context"]
            assert context["act"] == expected_act
            assert context["channel"] == "session"
            assert context["missing"] == "bearer credential"
            assert context["actor"].startswith("sp://actor/")

        # The non-governance surface still answers the same session.
        assert client.get("/session/me").status_code == 200
    finally:
        client.close()

    # The same operator over bearer still governs — the fence is the channel.
    registration = memory_world.operator.actors.add(reason="test: role-bundle actor", 
        name="post-fence-check", kind="human", role="expert"
    )
    assert registration.actor.name == "post-fence-check"


def test_login_url_refuses_unknown_actor(memory_world: World) -> None:
    with pytest.raises(ValueError, match="actor not found"):
        login_url(memory_world.data_dir, actor="nobody")


def test_raw_keys_never_enter_the_browser(memory_world: World) -> None:
    world = memory_world
    url = login_url(world.data_dir, actor="dan", base_url=world.process.url)
    # The link itself carries only the nonce, never a bearer token.
    assert "keys" not in url
    with httpx.Client(base_url=world.process.url, timeout=10.0) as client:
        response = client.get(url, follow_redirects=False)
        cookie = response.cookies[SESSION_COOKIE]
    key_dir = world.data_dir / "keys"
    for key_file in key_dir.glob("*.token"):
        token = key_file.read_text().strip()
        assert token not in url
        assert token not in cookie
