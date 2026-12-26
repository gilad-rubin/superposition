"""P14 transport honesty — idempotency falsifiers (T15).

Every mutating request carries an actor-scoped Idempotency-Key bound to the
request's canonical hash. These are the contract's hard falsifiers:

- an ambiguous timeout (response lost AFTER commit) retried with the same
  key mints exactly ONE record and re-delivers byte-identical bytes;
- the same key with a different payload refuses, naming the mismatch;
- a replayed secret-minting act returns its receipt WITHOUT the secret;
- two concurrent twins of the same keyed request never double-mint;
- a mutating request without a key is refused loudly (raw-wire callers are
  told what is missing); unauthenticated requests keep their honest 401.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

import sp
from sp import CredentialDeliveredOnce, init_gate
from sp.store import GateStore

from tests.conftest import gate_server  # noqa: F401  (session fixture)
from sp.local import (
    InProcessGateServer,
    bearer_header,
    mutating_headers,
)

pytestmark = pytest.mark.integration


class _DropResponseOnce(httpx.BaseTransport):
    """Deliver the request, let the server commit, then LOSE the response.

    The ambiguous-timeout simulation: exactly one matching response is
    dropped on the wire after the gate fully processed it; the caller sees
    a timeout it cannot interpret.
    """

    def __init__(self, *, method: str, path_suffix: str) -> None:
        self._inner = httpx.HTTPTransport()
        self._method = method
        self._path_suffix = path_suffix
        self.dropped = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self._inner.handle_request(request)
        if (
            self.dropped == 0
            and request.method == self._method
            and request.url.path.endswith(self._path_suffix)
        ):
            self.dropped += 1
            response.close()
            raise httpx.ReadTimeout(
                "simulated ambiguous timeout: response lost after commit",
                request=request,
            )
        return response

    def close(self) -> None:
        self._inner.close()


@pytest.fixture()
def world(tmp_path: Path, gate_server: InProcessGateServer):  # noqa: F811
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    connected = sp.connect(process.url)
    operator = connected.login(bootstrap.credential)
    try:
        yield process, connected, operator, data_dir
    finally:
        connected.close()
        process.terminate()


def _scope_count(operator: sp.Session, path: str) -> int:
    return sum(
        1 for scope in operator.scopes.list() if scope.display_path == f"/{path}"
    )


# ---------------------------------------------------------------------------
# HARD falsifier: timeout-and-retry mints ONE record, replays exact bytes.
# ---------------------------------------------------------------------------


def test_client_timeout_retry_mints_one_record(world) -> None:
    process, connected, operator, _data_dir = world
    transport = _DropResponseOnce(method="POST", path_suffix="/scopes")
    # The World's pooled client, rebuilt on a response-dropping transport.
    connected._client.close()
    connected._client = httpx.Client(transport=transport, timeout=10.0)

    scope = operator.scopes.create(
        parent=sp.ROOT, path="desk-a", reason="timeout-retry witness"
    )

    # The drop actually happened — the first response was lost on the wire.
    assert transport.dropped == 1
    # Exactly one record: a RE-EXECUTION would have refused (path exists,
    # 409) and the verb would have raised — success here PROVES the retry
    # was served from the replay ledger, not executed a second time.
    assert scope.display_path == "/desk-a"
    assert _scope_count(operator, "desk-a") == 1


def test_wire_replay_is_byte_identical_and_marked(world) -> None:
    process, _connected, operator, _data_dir = world
    headers = {**mutating_headers(operator), "Content-Type": "application/json"}
    body = json.dumps(
        {"parent": sp.ROOT, "path": "desk-b", "reason": "byte witness"}
    ).encode("utf-8")
    first = httpx.post(f"{process.url}/scopes", content=body, headers=headers)
    second = httpx.post(f"{process.url}/scopes", content=body, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.content == first.content  # byte-identical re-delivery
    assert second.headers.get("idempotency-replayed") == "true"
    assert "idempotency-replayed" not in first.headers
    assert _scope_count(operator, "desk-b") == 1


# ---------------------------------------------------------------------------
# HARD falsifier: same key, different payload refuses loudly.
# ---------------------------------------------------------------------------


def test_same_key_different_payload_refuses_naming_the_mismatch(world) -> None:
    process, _connected, operator, _data_dir = world
    headers = {**mutating_headers(operator), "Content-Type": "application/json"}
    original = json.dumps(
        {"parent": sp.ROOT, "path": "desk-c", "reason": "original"}
    ).encode("utf-8")
    tampered = json.dumps(
        {"parent": sp.ROOT, "path": "desk-d", "reason": "tampered"}
    ).encode("utf-8")
    assert (
        httpx.post(
            f"{process.url}/scopes", content=original, headers=headers
        ).status_code
        == 200
    )
    refused = httpx.post(f"{process.url}/scopes", content=tampered, headers=headers)
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert "DIFFERENT request" in detail
    assert "hash mismatch" in detail
    # The tampered act did NOT execute.
    assert _scope_count(operator, "desk-d") == 0


# ---------------------------------------------------------------------------
# Secret-non-replay: a replayed actors.add returns a secretless receipt.
# ---------------------------------------------------------------------------


def test_replayed_actor_add_returns_receipt_without_the_secret(world) -> None:
    process, _connected, operator, data_dir = world
    headers = {**mutating_headers(operator), "Content-Type": "application/json"}
    body = json.dumps(
        {"name": "dan", "kind": "human", "role": "expert", "reason": "witness"}
    ).encode("utf-8")
    first = httpx.post(f"{process.url}/actors", content=body, headers=headers)
    replay = httpx.post(f"{process.url}/actors", content=body, headers=headers)
    assert first.status_code == 200
    assert replay.status_code == 200
    secret = first.json()["key"]
    assert secret  # the original delivery carried the credential
    replayed = replay.json()
    assert replayed["key"] is None
    assert "renew its key" in replayed["secret_delivery"]
    assert replayed["actor"]["id"] == first.json()["actor"]["id"]
    # Not re-derivable: the secret appears NOWHERE in the store — the ledger
    # stored the receipt with the credential already redacted.
    assert secret.encode("utf-8") not in (data_dir / "gate.db").read_bytes()


def test_client_surfaces_a_secretless_replay_as_a_typed_outcome(world) -> None:
    process, connected, operator, _data_dir = world
    transport = _DropResponseOnce(method="POST", path_suffix="/actors")
    connected._client.close()
    connected._client = httpx.Client(transport=transport, timeout=10.0)

    with pytest.raises(CredentialDeliveredOnce) as caught:
        operator.actors.add(
            name="noa", kind="human", role="expert", reason="lost delivery"
        )
    assert transport.dropped == 1
    # The actor EXISTS (the act committed once); only the secret is gone.
    assert caught.value.actor.name == "noa"
    assert "renew its key" in str(caught.value)
    renewed = operator.actors.renew_key(caught.value.actor.id, reason="the lost delivery")
    assert connected.login(renewed.credential).me.actor == caught.value.actor


def test_a_renewal_sent_again_makes_no_other_key_and_never_shows_the_first(world) -> None:
    _process, connected, operator, data_dir = world
    noa = operator.actors.add(name="noa", kind="human", grants=[], reason="a member")
    with sp.command("renew-noa"):
        renewed = operator.actors.renew_key(noa.actor.id, reason="noa lost it")
    with sp.command("renew-noa"), pytest.raises(CredentialDeliveredOnce) as again:
        operator.actors.renew_key(noa.actor.id, reason="noa lost it")

    assert again.value.actor == noa.actor
    assert connected.login(renewed.credential).me.actor == noa.actor
    kept = b"".join(path.read_bytes() for path in data_dir.rglob("*") if path.is_file())
    assert renewed.reveal_credential().encode("utf-8") not in kept


# ---------------------------------------------------------------------------
# Concurrency hammer: two twins, one key — exactly one execution.
# ---------------------------------------------------------------------------


def test_concurrent_same_key_twins_never_double_mint(world) -> None:
    process, _connected, operator, _data_dir = world
    rounds = 5
    for index in range(rounds):
        path = f"race-{index}"
        headers = {
            **mutating_headers(operator),
            "Content-Type": "application/json",
        }
        body = json.dumps(
            {"parent": sp.ROOT, "path": path, "reason": "hammer"}
        ).encode("utf-8")
        barrier = threading.Barrier(2)
        results: dict[str, httpx.Response] = {}

        def fire(label: str) -> None:
            barrier.wait()
            results[label] = httpx.post(
                f"{process.url}/scopes", content=body, headers=headers, timeout=35.0
            )

        threads = [
            threading.Thread(target=fire, args=(label,))
            for label in ("left", "right")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=40.0)
        assert not any(thread.is_alive() for thread in threads)

        left, right = results["left"], results["right"]
        # Both callers get VALID responses (no 500, no double-mint): one
        # executed, the other replayed or blocked-then-replayed.
        assert left.status_code == 200, left.text
        assert right.status_code == 200, right.text
        assert left.content == right.content
        replay_marks = [
            response.headers.get("idempotency-replayed") == "true"
            for response in (left, right)
        ]
        assert sorted(replay_marks) == [False, True]
        assert _scope_count(operator, path) == 1


# ---------------------------------------------------------------------------
# Key scoping: two actors sharing a key value never collide.
# ---------------------------------------------------------------------------


def test_two_actors_reusing_the_same_key_do_not_collide(world) -> None:
    process, _connected, operator, _data_dir = world
    second = operator.actors.add(
        name="noa-op", kind="human", role="operator", reason="scoping witness"
    )
    shared_key = uuid.uuid4().hex
    for actor_headers, path in (
        (bearer_header(operator), "maya-scope"),
        ({"Authorization": f"Bearer {second.credential._key}"}, "noa-scope"),
    ):
        headers = {
            **actor_headers,
            "Idempotency-Key": shared_key,
            "Content-Type": "application/json",
        }
        body = json.dumps(
            {"parent": sp.ROOT, "path": path, "reason": "scoping"}
        ).encode("utf-8")
        response = httpx.post(f"{process.url}/scopes", content=body, headers=headers)
        # No cross-actor mismatch: each actor's key row is its own.
        assert response.status_code == 200, response.text
    assert _scope_count(operator, "maya-scope") == 1
    assert _scope_count(operator, "noa-scope") == 1


# ---------------------------------------------------------------------------
# The transport contract is loud, and authentication refuses first.
# ---------------------------------------------------------------------------


def test_missing_key_on_a_mutating_post_is_refused_loudly(world) -> None:
    process, _connected, operator, _data_dir = world
    response = httpx.post(
        f"{process.url}/scopes",
        headers=bearer_header(operator),
        json={"parent": sp.ROOT, "path": "keyless", "reason": "refused"},
    )
    assert response.status_code == 400
    assert "Idempotency-Key" in response.json()["detail"]
    assert _scope_count(operator, "keyless") == 0


def test_unauthenticated_mutating_post_keeps_its_honest_401(world) -> None:
    process, _connected, _operator, _data_dir = world
    response = httpx.post(
        f"{process.url}/scopes",
        json={"parent": sp.ROOT, "path": "anon", "reason": "no credential"},
    )
    # No key AND no credential: authentication refuses first — the
    # middleware never demands a key from a caller it cannot even name.
    assert response.status_code == 401


def test_read_only_posts_stay_exempt(world) -> None:
    process, _connected, operator, _data_dir = world
    response = httpx.post(
        f"{process.url}/query",
        headers=bearer_header(operator),
        json={},
    )
    assert response.status_code == 200  # no key demanded on the read seam


# ---------------------------------------------------------------------------
# The ledger itself: claim arbitration and bounded retention.
# ---------------------------------------------------------------------------


def test_replay_ledger_claims_and_retention(tmp_path: Path) -> None:
    data_dir = tmp_path / "gate"
    init_gate(data_dir, operator="maya")
    store = GateStore(data_dir)
    actor_id = store.list_actors()[0].id

    claim = store.begin_replay(actor_id=actor_id, key="k", request_hash="h1")
    assert claim.outcome == "execute"
    # The reservation is visible and incomplete: a twin sees in-flight.
    assert (
        store.begin_replay(actor_id=actor_id, key="k", request_hash="h1").outcome
        == "in-flight"
    )
    # A different payload under the same key is a mismatch even mid-flight.
    assert (
        store.begin_replay(actor_id=actor_id, key="k", request_hash="h2").outcome
        == "mismatch"
    )
    store.complete_replay(
        actor_id=actor_id,
        key="k",
        status_code=200,
        media_type="application/json",
        body=b'{"ok": true}',
    )
    replay = store.begin_replay(actor_id=actor_id, key="k", request_hash="h1")
    assert replay.outcome == "replay"
    assert replay.stored.body == b'{"ok": true}'
    assert replay.stored.status_code == 200

    # Retention: completed rows older than the window are swept at claim
    # time (bounded storage, documented in the deviations log).
    stale = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    with sqlite3.connect(data_dir / "gate.db") as connection:
        connection.execute(
            "UPDATE idempotency_replays SET created_at = ? WHERE key = 'k'",
            (stale,),
        )
        connection.commit()
    fresh = store.begin_replay(actor_id=actor_id, key="k2", request_hash="h3")
    assert fresh.outcome == "execute"
    with sqlite3.connect(data_dir / "gate.db") as connection:
        remaining = connection.execute(
            "SELECT key FROM idempotency_replays"
        ).fetchall()
    assert remaining == [("k2",)]
