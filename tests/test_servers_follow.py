"""Servers that share one world's records in S3 see each other's saves (a dev box, pre-prod and prod).

A reading follows the log: one refresh takes in what another process wrote, as one batch, reading only the entries
after its position. Two writers from one position: the conditional create picks one, the other is moved and loses
nothing. A put whose answer was lost is read back, never written twice. A command id makes a retry, even from a
restarted process or another server, answer what the first try did and act once. A Save from an old form on a server
that was behind gets the conflict against the version the person edited. A gate follows by itself too: who is calling
is read from records at most ``max_staleness`` seconds old.
"""

from __future__ import annotations

import asyncio
import math
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
import httpx
import pytest
from botocore.exceptions import EndpointConnectionError, ReadTimeoutError
from moto import mock_aws
from test_reading import NAME, _approve, _make_live, _reads

import sp
from sp.gate import create_app, login_url
from sp.records import RecordFilter
from sp.store import GateRefusal, GateStore, _s3

BUCKET = "workspace"
PREFIX = "preprod/superposition"


class _Counted:
    """A boto3 client that counts the calls made on it by name."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.calls: Counter[str] = Counter()

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._client, name)
        if not callable(attribute):
            return attribute

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls[name] += 1
            return attribute(*args, **kwargs)

        return counted


class _LosesAnswers(_Counted):
    """The next ``lose`` log puts land in S3, then fail as their answer is lost: a read timeout, or the client's own
    retry meeting its first try (412)."""

    def __init__(self, client: Any, *, how: str) -> None:
        super().__init__(client)
        self.how = how
        self.lose = 0

    def put_object(self, **kwargs: Any) -> Any:
        self.calls["put_object"] += 1
        answer = self._client.put_object(**kwargs)
        if self.lose and "/log/" in kwargs["Key"]:
            self.lose -= 1
            if self.how == "timeout":
                raise ReadTimeoutError(endpoint_url=f"https://s3/{kwargs['Key']}")
            return self._client.put_object(**kwargs)  # the retry: 412, its first try is there
        return answer


@pytest.fixture
def client() -> Iterator[Any]:
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        yield s3


def _records(client: Any, *, max_staleness: float = math.inf) -> sp.S3Records:
    """One server's view of the bucket: nothing local, everything read from S3. It follows only when told, unless
    ``max_staleness`` says otherwise."""
    return sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=client, max_staleness=max_staleness)


def _scope_paths(world: sp.World, key: sp.Credential) -> list[str]:
    return sorted(scope.display_path for scope in world.login(key).scopes.list())


def _segments(reading: sp.Reading) -> set[str]:
    """The scope names in a reading's own index: what its verbs answer from."""
    with closing(sqlite3.connect(reading._store.database)) as connection:
        return {row[0] for row in connection.execute("SELECT segment FROM scopes")}


def _logged(client: Any) -> int:
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"{PREFIX}/log/")
    return sum(len(page.get("Contents", [])) for page in pages)


# -- a reader follows the log ---------------------------------------------------------------------------------------


def test_a_reading_sees_another_servers_release_after_one_refresh_with_no_reopen(client: Any) -> None:
    preprod, operator_key, editor = _approve(_records(client), "Credit outages by the hour.", 7)
    prod = sp.read(_records(client))
    opened_at = prod.position
    assert _reads(prod)["subject"] == f"{NAME}#7"

    prompts = next(scope for scope in editor.scopes.list() if scope.display_path.strip("/") == "prompts")
    _make_live(preprod.login(operator_key), editor, prompts, "Credit outages by the hour; check the status page hourly.", 8)
    assert _reads(prod)["subject"] == f"{NAME}#7"  # nothing moves under a reader until it refreshes

    reached = prod.refresh()
    now = _reads(prod)
    assert reached == prod.position == _logged(client) > opened_at
    assert now["subject"] == f"{NAME}#8" and now["words"] == "Credit outages by the hour; check the status page hourly."
    assert len(now["made"]) == 2 and now["sealed"] == [f"{NAME}#7", f"{NAME}#8"]
    assert prod.refresh() == reached  # nothing new: the same position
    prod.close()
    preprod.close()


def test_a_writing_server_follows_the_other_servers_saves_too(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    dev = sp.open(_records(client))
    preprod = sp.open(_records(client))
    dev.login(created.credential).scopes.create(parent=sp.ROOT, path="from-dev", reason="the dev box saves")
    assert "/from-dev" not in _scope_paths(preprod, created.credential)
    assert preprod.refresh() == _logged(client)
    assert "/from-dev" in _scope_paths(preprod, created.credential)
    dev.close()
    preprod.close()


def test_a_key_renewed_on_one_server_ends_the_old_one_on_the_other_at_its_refresh(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    dev, preprod = sp.open(_records(client)), sp.open(_records(client))
    operator = dev.login(created.credential)
    noa = operator.actors.add(name="noa", kind="human", grants=[], reason="a member")
    preprod.refresh()
    signed_in = preprod.login(noa.credential)

    renewed = operator.actors.renew_key(noa.actor.id, reason="noa lost it")
    preprod.refresh()

    with pytest.raises(sp.AuthenticationError):
        signed_in.my_grants()
    assert preprod.login(renewed.credential).me.actor == noa.actor
    dev.close()
    preprod.close()


def test_a_refresh_takes_its_batch_in_at_once_never_part_of_it(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    writer = sp.open(_records(client))
    reading = sp.read(_records(client))
    start = reading.position
    operator = writer.login(created.credential)
    for index in range(3):
        operator.scopes.create(parent=sp.ROOT, path=f"batch-{index}", reason="one entry each")

    seen: list[tuple[int, int]] = []
    apply = _s3._apply

    def watched(connection: sqlite3.Connection, statements: Any) -> None:
        apply(connection, statements)
        # What any other query of the index sees while the batch goes in.
        with closing(sqlite3.connect(reading._store.database)) as other:
            position = int(other.execute("SELECT value FROM meta WHERE key = 's3_seq'").fetchone()[0])
            batch = other.execute("SELECT COUNT(*) FROM scopes WHERE segment LIKE 'batch-%'").fetchone()[0]
        seen.append((position, batch))

    monkeypatch.setattr(_s3, "_apply", watched)
    end = reading.refresh()
    assert end > start + 2 and len(seen) == end - start
    assert set(seen) == {(start, 0)}, f"a query saw the index between two positions: {sorted(set(seen))}"
    monkeypatch.undo()
    assert {"batch-0", "batch-1", "batch-2"} <= _segments(reading)
    reading.close()
    writer.close()


def test_a_writing_servers_query_answers_from_one_position_while_it_follows(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    dev, preprod = sp.open(_records(client)), sp.open(_records(client))
    operator = dev.login(created.credential)
    operator.register_kind(sp.KindManifest(kind="instructions", family="document-payload"))
    operator.instances.create(kind="instructions", name="first", content={"text": "1"}, scope=sp.ROOT, reason="one")
    preprod.refresh()
    store = GateStore(preprod._records)  # the pre-prod server's own index, as its gate queries it
    operator.instances.create(kind="instructions", name="second", content={"text": "2"}, scope=sp.ROOT, reason="two")
    count = GateStore._plane_count
    following: list[threading.Thread] = []

    def count_then_follow(self: GateStore, *args: Any, **kwargs: Any) -> int:
        counted = count(self, *args, **kwargs)
        if not following:
            # The server's every-few-seconds refresh, between this query's count and its rows.
            following.append(threading.Thread(target=preprod.refresh))
            following[0].start()
            following[0].join(timeout=1.0)
        return counted

    monkeypatch.setattr(GateStore, "_plane_count", count_then_follow)
    answer = store.query(RecordFilter(record="instance"), include_records=True)
    following[0].join()
    monkeypatch.undo()
    assert answer.count == len(answer.records) == 1, (
        f"one query answered from two positions: count {answer.count}, rows {len(answer.records)}"
    )
    assert store.query(RecordFilter(record="instance")).count == 2  # the refresh went in once the query was done
    store.close()
    dev.close()
    preprod.close()


def test_a_refresh_inside_a_store_verb_is_refused(client: Any) -> None:
    sp.init_gate(_records(client), operator="avery")
    with sp.open(_records(client)) as world, GateStore(world._records) as store, store.borrow():
        with pytest.raises(RuntimeError, match="two positions"):
            world.refresh()


def test_a_refresh_reads_only_the_entries_after_its_position(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    for index in range(5):
        with sp.open(_records(client)) as earlier:
            earlier.login(created.credential).scopes.create(parent=sp.ROOT, path=f"old-{index}", reason="history")
    counted = _Counted(client)
    reading = sp.read(_records(counted))  # type: ignore[arg-type]
    with sp.open(_records(client)) as writer:
        operator = writer.login(created.credential)
        for index in range(3):
            operator.scopes.create(parent=sp.ROOT, path=f"new-{index}", reason="three new entries")

    new_entries = _logged(client) - reading.position
    assert new_entries >= 3
    counted.calls.clear()
    reading.refresh()
    # One GET per new entry and one for the number not yet written; never a listing of the log.
    assert counted.calls == Counter({"get_object": new_entries + 1}), counted.calls
    counted.calls.clear()
    reading.refresh()
    assert counted.calls == Counter({"get_object": 1}), counted.calls
    reading.close()


def test_a_folder_reading_refreshes_by_copying_the_world_again(tmp_path: Any) -> None:
    created = sp.init_gate(tmp_path, operator="avery")
    reading = sp.read(tmp_path)
    with sp.open(tmp_path) as world:
        world.login(created.credential).scopes.create(parent=sp.ROOT, path="later", reason="after the reading opened")
    before = _segments(reading)
    assert reading.refresh() is None and reading.position is None
    assert "later" not in before and "later" in _segments(reading)
    reading.close()


# -- a gate follows by itself -----------------------------------------------------------------------------------------


def test_a_key_revoked_on_one_server_is_refused_on_another_within_the_default_bound(client: Any) -> None:
    """Class: a gate answers by authority another server took back whenever nothing on its own path reads the log
    before it decides who is calling."""
    created = sp.init_gate(_records(client), operator="avery")
    dev = sp.open(_records(client))
    operator = dev.login(created.credential)
    noa = operator.actors.add(name="noa", kind="human", grants=[], reason="a member")
    preprod = sp.open(sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=client))
    signed_in = preprod.login(noa.credential)
    operator.revoke_actor(noa.actor.id, reason="noa left")
    time.sleep(1.1)
    with pytest.raises(sp.AuthenticationError):
        signed_in.scopes.list()
    with pytest.raises(sp.AuthenticationError):
        preprod.login(noa.credential)
    dev.close()
    preprod.close()


def test_what_one_server_gives_or_takes_back_another_answers_by_on_every_channel(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    dev, preprod = sp.open(_records(client)), sp.open(_records(client, max_staleness=0))
    operator = dev.login(created.credential)
    desk = operator.scopes.create(parent=sp.ROOT, path="desk", reason="a desk")
    grant = sp.Grant(act="scopes.create", scope_id=desk.id, effect="perform")
    noa = operator.actors.add(name="noa", kind="human", grants=[grant], reason="a member")

    signed_in = preprod.login(noa.credential)
    assert signed_in.may("scopes.create", scope=desk) == "perform"
    operator.revoke_grant(noa.actor.id, grant, reason="noa moved desks")
    assert signed_in.may("scopes.create", scope=desk) is None

    renewed = operator.actors.renew_key(noa.actor.id, reason="noa lost it")
    with pytest.raises(sp.AuthenticationError):
        signed_in.my_grants()
    again = preprod.login(renewed.credential)

    link = parse_qs(urlsplit(login_url(preprod._records, actor="noa")).query)["token"][0]
    browser = preprod._client
    assert browser.get("/session/login", params={"token": link}).status_code == 303
    assert browser.get("/session/me").json()["channel"] == "session"

    operator.revoke_actor(noa.actor.id, reason="noa left")
    assert browser.get("/session/me").status_code == 403
    with pytest.raises(sp.AuthenticationError):
        again.scopes.create(parent=desk, path="late", reason="a write meets the same door")
    dev.close()
    preprod.close()


def test_a_gate_reads_the_log_once_a_bound_and_never_more(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    for bound, asked, reads in ((60.0, 20, 0), (0.0, 5, 5)):
        counted = _Counted(client)
        with sp.open(_records(counted, max_staleness=bound)) as world:
            session = world.login(created.credential)
            counted.calls.clear()
            for _ in range(asked):
                session.scopes.list()
            assert counted.calls == Counter({"get_object": reads} if reads else {}), (bound, counted.calls)


class _Unreachable(_Counted):
    """S3, until it is ``down``."""

    down = False

    def get_object(self, **kwargs: Any) -> Any:
        if self.down:
            raise EndpointConnectionError(endpoint_url="https://s3")
        return self._client.get_object(**kwargs)


def test_a_gate_that_cannot_read_the_log_refuses_rather_than_trust_an_old_key(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    bucket = _Unreachable(client)
    with sp.open(_records(bucket, max_staleness=0)) as world:
        session = world.login(created.credential)
        bucket.down = True
        with pytest.raises(sp.SpError, match="500"):
            session.scopes.list()
        bucket.down = False
        assert session.scopes.list()


class _SlowToFail(_Unreachable):
    """S3 that takes a while to fail each read, until it is back."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.failed: list[str] = []

    def get_object(self, **kwargs: Any) -> Any:
        if self.down:
            self.failed.append(kwargs["Key"])
            time.sleep(0.3)
        return super().get_object(**kwargs)


def test_an_s3_outage_refuses_every_caller_on_a_few_reads_and_never_slows_health(client: Any) -> None:
    """Class: a request waits for other callers' failing S3 reads whenever it needs a worker thread, or a refresh of
    its own, that they hold one after another."""
    created = sp.init_gate(_records(client), operator="avery")
    bucket, callers = _SlowToFail(client), 60
    records = _records(bucket, max_staleness=0)

    async def serve(app: Any, dev: sp.World) -> None:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gate", timeout=None) as browser:
            link = parse_qs(urlsplit(login_url(records, actor="avery")).query)["token"][0]
            assert (await browser.get("/session/login", params={"token": link})).status_code == 303
            operator = {"Authorization": f"Bearer {created.reveal_credential()}"}
            asks = (
                lambda index: browser.get("/scopes", headers=operator),
                lambda index: browser.get("/session/me"),
                lambda index: browser.post("/scopes", headers={**operator, "Idempotency-Key": f"ask-{index}"}, json={}),
            )
            bucket.down = True
            waiting = [asyncio.create_task(asks[index % len(asks)](index)) for index in range(callers)]
            while not bucket.failed:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)  # every caller is in, and those with no thread queue for one

            started = time.monotonic()
            health = await browser.get("/health")
            signed_out = await browser.post("/session/logout")
            took = time.monotonic() - started
            refused = Counter(answer.status_code for answer in await asyncio.gather(*waiting))
            await asyncio.to_thread(dev.login(created.credential).revoke_actor, noa.actor.id, reason="noa left")
            bucket.down = False

            assert refused == Counter({500: callers})
            assert (health.status_code, signed_out.status_code) == (200, 200)
            assert took < 1.0 and len(bucket.failed) <= callers // 10, (took, len(bucket.failed))
            left = await browser.get("/scopes", headers={"Authorization": f"Bearer {noa.reveal_credential()}"})
            assert left.status_code == 403  # the first read after the outage takes in what it hid
            assert (await browser.get("/scopes", headers=operator)).status_code == 200

    with sp.open(_records(client)) as dev:
        noa = dev.login(created.credential).actors.add(name="noa", kind="human", grants=[], reason="a member")
        with GateStore(records) as store:
            asyncio.run(serve(create_app(records, gate_store=store), dev))


class _HoldsAnAnswer(_Counted):
    """S3 that, while ``holding``, keeps its next answer back until ``release``."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.holding = False
        self.answered, self.release = threading.Event(), threading.Event()

    def get_object(self, **kwargs: Any) -> Any:
        try:
            return self._client.get_object(**kwargs)
        finally:
            if self.holding:
                self.holding = False
                self.answered.set()
                self.release.wait(10)


def test_a_caller_never_goes_by_a_read_that_began_before_it_asked(client: Any) -> None:
    """The control of the outage's class: a caller may share a read that fails, and one that succeeds only when it is
    recent enough for that caller."""
    created = sp.init_gate(_records(client), operator="avery")
    bucket = _HoldsAnAnswer(client)
    with (
        sp.open(_records(client)) as dev,
        GateStore(_records(bucket, max_staleness=0)) as store,
        ThreadPoolExecutor() as pool,
    ):
        operator = dev.login(created.credential)
        noa = operator.actors.add(name="noa", kind="human", grants=[], reason="a member")
        assert store.actor_for_token(noa.reveal_credential()) is not None
        bucket.holding = True
        pool.submit(store.actor_for_token, noa.reveal_credential())
        assert bucket.answered.wait(10)
        operator.revoke_actor(noa.actor.id, reason="noa left while that read was in flight")
        later = pool.submit(store.actor_for_token, noa.reveal_credential())
        time.sleep(0.2)
        bucket.release.set()
        with pytest.raises(GateRefusal):
            later.result(10)


def test_looking_up_who_is_calling_never_holds_the_event_loop(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lookup may read S3 now, and on the loop it would stop every other request while it does."""
    created = sp.init_gate(_records(client), operator="avery")
    on_the_loop: list[bool] = []
    lookup = GateStore.actor_for_token

    def watched(self: GateStore, token: str) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_the_loop.append(False)
        else:
            on_the_loop.append(True)
        return lookup(self, token)

    monkeypatch.setattr(GateStore, "actor_for_token", watched)
    with sp.open(_records(client)) as world:
        world.login(created.credential).scopes.create(parent=sp.ROOT, path="desk", reason="a read, then a write")
    assert len(on_the_loop) >= 3 and not any(on_the_loop)


def test_a_lookup_inside_a_store_verb_keeps_that_verbs_position(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    with GateStore(_records(client, max_staleness=0)) as store, sp.open(_records(client)) as dev:
        opened_at = store.records.position  # type: ignore[union-attr]
        dev.login(created.credential).scopes.create(parent=sp.ROOT, path="later", reason="another server writes")
        with store.borrow():
            assert store.actor_for_id(created.actor.id) is not None
            assert store.records.position == opened_at  # type: ignore[union-attr]
        assert store.actor_for_id(created.actor.id) is not None
        assert store.records.position == _logged(client) > opened_at  # type: ignore[union-attr]


# -- writers --------------------------------------------------------------------------------------------------------


def test_two_writers_from_one_position_one_wins_and_the_other_is_moved_losing_nothing(client: Any) -> None:
    sp.init_gate(_records(client), operator="avery")
    with sp.read(_records(client)) as reading:
        actor = reading.list_actors()[0].id
    first, second = GateStore(_records(client)), GateStore(_records(client))
    assert first.records.position == second.records.position  # type: ignore[union-attr]

    first.begin_replay(actor_id=actor, key="first", request_hash="a")
    with pytest.raises(sp.StoreMoved, match="another process wrote gate record"):
        second.begin_replay(actor_id=actor, key="second", request_hash="b")
    assert second.replay_row(actor_id=actor, key="second") is None  # rolled back: nothing half-written
    assert second.replay_row(actor_id=actor, key="first") is None

    second.refresh()
    second.begin_replay(actor_id=actor, key="second", request_hash="b")
    assert second.replay_row(actor_id=actor, key="first") is not None
    first.close()
    second.close()
    fresh = GateStore(_records(client))
    assert {key: fresh.replay_row(actor_id=actor, key=key) is not None for key in ("first", "second")} == {
        "first": True,
        "second": True,
    }
    fresh.close()


@pytest.mark.parametrize("how", ["timeout", "retry-meets-first-try"])
def test_a_write_whose_answer_was_lost_counts_once(client: Any, how: str) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    flaky = _LosesAnswers(client, how=how)
    records = _records(flaky)
    with sp.open(records) as world:
        operator = world.login(created.credential)
        before = records.position
        operator.scopes.create(parent=sp.ROOT, path="sized", reason="how many entries one write logs")
        per_write = records.position - before  # its claim, its act and its stored answer
        flaky.lose = per_write  # every entry of the next write lands with its answer lost
        operator.scopes.create(parent=sp.ROOT, path="answer-lost", reason="S3 kept it; its answer was lost")
        assert flaky.lose == 0 and records.position == before + 2 * per_write == _logged(client)
        operator.scopes.create(parent=sp.ROOT, path="next", reason="the next write takes the next numbers")
        assert records.position == before + 3 * per_write == _logged(client)
    with sp.open(_records(client)) as fresh:
        assert _scope_paths(fresh, created.credential).count("/answer-lost") == 1


# -- command ids ----------------------------------------------------------------------------------------------------


def _park(session: sp.Session, scope: sp.Scope) -> sp.Decision:
    return session.interrupts.park(
        kind="member_flag",
        prompt="item 20261108-0067",
        options=["add", "dismiss"],
        payload={"item": "20261108-0067"},
        response_key="20261108-0067",
        scope=scope,
        reason="a member flagged an answer",
    )


def test_the_same_command_id_applies_once_and_answers_the_same_across_a_restart(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    with sp.open(_records(client)) as world:
        operator = world.login(created.credential)
        inbox = operator.scopes.create(parent=sp.ROOT, path="inbox", reason="members' flags")
        with sp.command("flag-20261108-0067"):
            first = _park(operator, inbox)
    with sp.open(_records(client)) as restarted:  # a new process: nothing local, the ledger read back from S3
        operator = restarted.login(created.credential)
        with sp.command("flag-20261108-0067"):
            again = _park(operator, inbox)
        pending = operator.decisions.list(status="pending")
    assert again.id == first.id and again == first
    assert [decision.id for decision in pending] == [first.id]


def test_a_retry_on_a_server_that_was_behind_answers_what_the_first_server_did(client: Any) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    dev, preprod = sp.open(_records(client)), sp.open(_records(client))
    on_dev = dev.login(created.credential)
    inbox = on_dev.scopes.create(parent=sp.ROOT, path="inbox", reason="members' flags")
    on_preprod = preprod.login(created.credential)  # opened before dev's writes: behind
    with sp.command("flag-two-servers"):
        first = _park(on_dev, inbox)
        second = on_dev.scopes.create(parent=inbox, path="refunds", reason="a second write in the same command")
    with sp.command("flag-two-servers"):
        again = _park(on_preprod, inbox)
        second_again = on_preprod.scopes.create(parent=inbox, path="refunds", reason="a second write in the same command")
    assert (again.id, second_again.id) == (first.id, second.id)
    assert [decision.id for decision in on_preprod.decisions.list(status="pending")] == [first.id]
    dev.close()
    preprod.close()


def test_a_write_moved_between_its_claim_and_its_act_is_refused_and_its_retry_acts_once(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    dev, preprod = sp.open(_records(client)), sp.open(_records(client))
    late = preprod._records
    claim = GateStore.begin_replay
    racing = {"armed": True}

    def claim_then_dev_writes(self: GateStore, **kwargs: Any) -> Any:
        claimed = claim(self, **kwargs)
        if self.records is late and racing.pop("armed", False):
            dev.login(created.credential).scopes.create(parent=sp.ROOT, path="dev-meanwhile", reason="a race")
        return claimed

    monkeypatch.setattr(GateStore, "begin_replay", claim_then_dev_writes)
    on_preprod = preprod.login(created.credential)
    with sp.command("save-raced"), pytest.raises(sp.StoreMoved, match="another process wrote") as moved:
        on_preprod.scopes.create(parent=sp.ROOT, path="raced", reason="pre-prod saves")
    assert isinstance(moved.value, sp.Conflict)  # the gate's 409, raised again as its type: a caller matches no words
    with sp.command("save-raced"):
        saved = on_preprod.scopes.create(parent=sp.ROOT, path="raced", reason="pre-prod saves")
    paths = _scope_paths(preprod, created.credential)
    assert saved.display_path == "/raced" and paths.count("/raced") == 1 and "/dev-meanwhile" in paths
    dev.close()
    preprod.close()


def test_a_save_from_an_old_form_on_a_server_that_was_behind_gets_the_conflict_against_the_version_edited(
    client: Any,
) -> None:
    created = sp.init_gate(_records(client), operator="avery")
    dev = sp.open(_records(client))
    operator = dev.login(created.credential)
    operator.register_kind(sp.KindManifest(kind="instructions", family="document-payload"))
    edited = operator.instances.create(
        kind="instructions", name=NAME, content={"text": "v1"}, scope=sp.ROOT, reason="the first words"
    )
    preprod = sp.open(_records(client))
    form = preprod.login(created.credential).instances.select(f"instructions/{NAME}")  # a form opened at v1
    newer = operator.instances.select(f"instructions/{NAME}").publish(content={"text": "v2"}, reason="dev saves")

    with pytest.raises(sp.StaleSubject) as refused:
        form.publish(content={"text": "v2 from an old form"}, reason="pre-prod saves its old form")
    assert refused.value.pinned == edited.id and refused.value.current == newer.id
    preprod.refresh()
    assert preprod.login(created.credential).instances.select(f"instructions/{NAME}").content() == {"text": "v2"}
    dev.close()
    preprod.close()
