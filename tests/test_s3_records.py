"""Records in S3: a world written to a bucket reads back whole in a fresh process, and a second writer loses nothing."""

from __future__ import annotations

import asyncio
import gc
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
import httpx
import pytest
from moto import mock_aws

import sp
import sp.gate
from sp.records import RecordFilter
from sp.store import GateStore, _s3

BUCKET = "workspace"
PREFIX = "preprod/superposition"
URL = f"s3://{BUCKET}/{PREFIX}"


@pytest.fixture
def client() -> Iterator[object]:
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        yield s3


@pytest.fixture
def by_url(client: object, monkeypatch: pytest.MonkeyPatch) -> str:
    """The bucket's world named by its URL, in a process that has opened none."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setattr(_s3, "_OPENED", {})
    return URL


@pytest.fixture
def here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty working directory, where a URL read as a relative folder would land."""
    folder = tmp_path / "here"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


def _records(client: object) -> sp.S3Records:
    """A fresh process's view of the bucket: nothing local, everything read from S3."""
    return sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=client)


def _dump(database: Path) -> list[str]:
    with closing(sqlite3.connect(database)) as connection:
        return list(connection.iterdump())


def _expert_world(records: sp.S3Records) -> tuple[sp.World, sp.Credential, sp.Credential, sp.Credential, sp.Scope]:
    created = sp.init_gate(records, operator="avery")
    world = sp.open(records)
    operator = world.login(created.credential)
    helpdesk = operator.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk's inbox")
    refunds = operator.scopes.create(parent=helpdesk, path="refunds", reason="one label")
    expert = operator.actors.add(
        name="lee-editor",
        kind="human",
        grants=[sp.Grant(act="runs.interrupt", scope_id=refunds.id, effect="perform")],
        reason="decides refunds items",
    )
    agent = operator.actors.add(
        name="routing-agent",
        kind="agent",
        grants=[sp.Grant(act="runs.interrupt", scope_id=helpdesk.id, effect="propose")],
        reason="proposes only",
    )
    return world, created.credential, expert.credential, agent.credential, refunds


def test_a_decision_survives_a_restart_and_the_world_reads_back_whole(client: object) -> None:
    records = _records(client)
    world, _, expert_key, agent_key, refunds = _expert_world(records)
    agent = world.login(agent_key)
    parked = agent.interrupts.park(
        kind="member_flag",
        prompt="item 20261106-1a2b3c4d",
        options=["add", "dismiss"],
        payload={"item": "20261106-1a2b3c4d", "rev": "sha256:00"},
        response_key="20261106-1a2b3c4d",
        scope=refunds,
        reason="the agent proposes adding it",
    )
    assert parked.status == "pending" and parked.proposed_by_kind == "agent"
    with pytest.raises(sp.SpError):
        agent.decide(parked, option="add", reason="an agent may not decide")
    expert = world.login(expert_key)
    decided = expert.decide(parked, option="dismiss", reason="a duplicate of last week's")
    assert decided.status == "resolved"
    live = records.materialize() / "gate.db"
    written = _dump(live)
    world.close()

    reopened = _records(client)
    assert reopened.materialize() != live.parent
    assert _dump(reopened.materialize() / "gate.db") == written
    with sp.open(reopened) as again:
        record = again.login(expert_key).decision(parked.id)
    assert record.status == "resolved"
    assert record.resolution == {"option": "dismiss"}
    assert record.resolved_reason == "a duplicate of last week's"
    assert record.resolved_by_kind == "human"


def test_a_writer_behind_another_takes_its_write_in_then_writes_after_it_losing_nothing(client: object) -> None:
    """Its first write meets the conditional create, refreshes and writes after the other (the race itself, one
    winner and one ``StoreMoved``, is `test_servers_follow`)."""
    first = _records(client)
    world, key, *_ = _expert_world(first)
    with sp.open(_records(client)) as other:
        behind = other.login(key)
        world.login(key).scopes.create(parent=sp.ROOT, path="written-first", reason="the first process writes")
        behind.scopes.create(parent=sp.ROOT, path="written-second", reason="the second process is behind")
        seen_behind = {scope.display_path for scope in behind.scopes.list()}
    world.close()
    with sp.open(_records(client)) as fresh:
        paths = {scope.display_path for scope in fresh.login(key).scopes.list()}
    assert {"/written-first", "/written-second"} <= paths
    assert {"/written-first", "/written-second"} <= seen_behind


def test_the_log_folds_into_a_snapshot_an_open_starts_from(client: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_s3, "CHECKPOINT_EVERY", 3)
    records = _records(client)
    world, key, *_ = _expert_world(records)
    operator = world.login(key)
    for index in range(4):
        operator.scopes.create(parent=sp.ROOT, path=f"fold-{index}", reason="fill the log")
    written = _dump(records.materialize() / "gate.db")
    world.close()
    snapshots = records._keys("snapshot")
    assert len(snapshots) > 1
    newest = _s3._seq_of(snapshots[-1])
    reopened = _records(client)
    replayed = len(reopened._keys("log", after=_s3._seq_key(reopened.prefix, "log", newest, ".json")))
    assert replayed < 3
    assert _dump(reopened.materialize() / "gate.db") == written


class _RepeatingLister:
    """An S3 client listing two keys a page, each page after the first starting again with the key the page before it
    ended on, as some S3-compatible stores do."""

    def __init__(self, client: object) -> None:
        self._client = client
        self._ended_on: dict[str, dict] = {}

    def __getattr__(self, name: str) -> object:
        return getattr(self._client, name)

    def list_objects_v2(self, **kwargs: object) -> dict:
        again = self._ended_on.pop(str(kwargs.get("ContinuationToken", "")), None)
        page = self._client.list_objects_v2(**({"MaxKeys": 2} | kwargs))
        contents = page.get("Contents", [])
        if page.get("IsTruncated") and contents:
            self._ended_on[page["NextContinuationToken"]] = contents[-1]
        if again is not None:
            page["Contents"] = [again, *contents]
        return page

    def get_paginator(self, name: str) -> object:
        lister = self

        class Pages:
            def paginate(self, **kwargs: object) -> Iterator[dict]:
                token: dict[str, str] = {}
                while True:
                    page = lister.list_objects_v2(**kwargs, **token)
                    yield page
                    if not page.get("IsTruncated"):
                        return
                    token = {"ContinuationToken": page["NextContinuationToken"]}

        return Pages()


def test_a_world_listed_with_a_key_twice_reads_back_whole(client: object) -> None:
    """Class: records fail whenever the S3 store lists a key more than once across ``list_objects_v2`` pages: the
    log's replay read the repeated entry as a gap. `_keys` keeps one entry a key, so the log, the snapshots and
    ``initialized`` read as a store that lists each key once."""
    records = _records(client)
    world, key, *_ = _expert_world(records)
    for index in range(3):
        world.login(key).scopes.create(parent=sp.ROOT, path=f"page-{index}", reason="fill the log past a page")
    written = _dump(records.materialize() / "gate.db")
    world.close()
    repeating =sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=_RepeatingLister(client))
    pages = _RepeatingLister(client).get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"{PREFIX}/log/")
    listed = [item["Key"] for page in pages for item in page.get("Contents", [])]
    assert len(listed) > len(set(listed)), "the stand-in lists no key twice"
    assert repeating._keys("log") == records._keys("log") == sorted(set(listed))
    assert repeating.initialized()
    assert _dump(repeating.materialize() / "gate.db") == written


class _NoSerialize(sqlite3.Connection):
    """A connection as RHEL 9's SQLite 3.34.1 builds it: no ``SQLITE_ENABLE_DESERIALIZE``, so no ``serialize``."""

    @property
    def serialize(self):  # type: ignore[override]
        raise AttributeError("'sqlite3.Connection' object has no attribute 'serialize'")


@pytest.fixture
def without_serialize(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = sqlite3.connect
    monkeypatch.setattr(_s3.sqlite3, "connect", lambda *args, **kwargs: connect(*args, **{"factory": _NoSerialize, **kwargs}))


def _reopened_both_ways(image: bytes, folder: Path) -> list[tuple[str, list[str]]]:
    """``image`` written alone into fresh folders, opened read-only and read-write: its seq and its whole dump."""
    seen = []
    for name, uri in (("ro", "file:{}?mode=ro"), ("rw", "file:{}")):
        (folder / name).mkdir()
        path = folder / name / "gate.db"
        path.write_bytes(image)
        with closing(sqlite3.connect(uri.format(path), uri=True)) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            seq = connection.execute("SELECT value FROM meta WHERE key = 's3_seq'").fetchone()[0]
            seen.append((seq, list(connection.iterdump())))
    return seen


def test_an_image_holds_uncheckpointed_wal_writes_without_serialize(tmp_path: Path, without_serialize: None) -> None:
    database = tmp_path / "live" / "gate.db"
    database.parent.mkdir()
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        writer.execute("INSERT INTO meta VALUES ('s3_seq', '41')")
        writer.execute("CREATE TABLE rows (n INTEGER)")
        writer.executemany("INSERT INTO rows VALUES (?)", [(n,) for n in range(300)])
        writer.commit()
        assert database.with_name("gate.db-wal").stat().st_size > 0
        image, seq = _s3._image(database)
        expected = list(writer.iterdump())
    assert seq == 41
    assert _reopened_both_ways(image, tmp_path) == [("41", expected), ("41", expected)]


def test_a_snapshot_folds_and_reopens_without_serialize(
    client: object, monkeypatch: pytest.MonkeyPatch, without_serialize: None, tmp_path: Path
) -> None:
    monkeypatch.setattr(_s3, "CHECKPOINT_EVERY", 3)
    records = _records(client)
    world, key, *_ = _expert_world(records)
    operator = world.login(key)
    for index in range(4):
        operator.scopes.create(parent=sp.ROOT, path=f"fold-{index}", reason="fill the log")
    written = _dump(records.materialize() / "gate.db")
    newest =records._keys("snapshot")[-1]
    image = records._get(newest)
    world.close()
    assert _s3._seq_of(newest) > 0
    assert [seq for seq, _ in _reopened_both_ways(image, tmp_path)] == [str(_s3._seq_of(newest))] * 2
    assert _dump(_records(client).materialize() / "gate.db") == written


def test_instance_content_reads_back_from_the_bucket(client: object) -> None:
    records = _records(client)
    created = sp.init_gate(records, operator="avery")
    with sp.open(records) as world:
        operator = world.login(created.credential)
        operator.ensure_kind(sp.KindManifest(kind="definition", family="document-payload"))
        born = operator.instances.ensure(
            scope=sp.ROOT, kind="definition", name="welcome", content={"body": "Grüße, 世界"}, reason="one blob"
        )
    with sp.open(_records(client)) as world:
        content = world.login(created.credential).instances.select(born).content()
    assert content == {"body": "Grüße, 世界"}


def test_an_expert_with_one_label_can_act_on_its_decisions() -> None:
    """`actionable_by_viewer` asks at the decision's own scope, so a grant at one label counts there."""
    with sp.local.sandbox(operator="avery") as world:
        operator = world.login()
        helpdesk = operator.scopes.create(parent=sp.ROOT, path="helpdesk", reason="Helpdesk's inbox")
        refunds = operator.scopes.create(parent=helpdesk, path="refunds", reason="one label")
        billing = operator.scopes.create(parent=helpdesk, path="billing", reason="another label")
        expert = world.login(
            operator.actors.add(
                name="lee-editor",
                kind="human",
                grants=[sp.Grant(act="runs.interrupt", scope_id=refunds.id, effect="perform")],
                reason="decides refunds items",
            ).credential
        )
        for scope, item in ((refunds, "item-refunds"), (billing, "item-billing")):
            operator.interrupts.park(
                kind="member_flag", prompt=item, options=["add", "dismiss"], payload={"item": item},
                response_key=item, scope=scope, reason="an item waits",
            )
        mine = expert.query(RecordFilter(record="decision", status="pending", actionable_by_viewer=True))
        assert [row.subject for row in mine.records] == ["item-refunds"]
        assert mine.count == 1
        assert [item.subject for item in expert.pending()] == ["item-refunds"]


# -- an s3:// URL names the bucket, never a folder --------------------------------------------------------------------


def _gate_command(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> None:
    monkeypatch.setattr(sys, "argv", ["sp.gate", *arguments])
    sp.gate.main()


def _get(app: Any, path: str, key: str) -> httpx.Response:
    async def ask() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gate") as caller:
            return await caller.get(path, headers={"Authorization": f"Bearer {key}"})

    return asyncio.run(ask())


def test_the_gate_command_keeps_an_s3_world_in_the_bucket(
    client: object, by_url: str, here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Class: a world is kept in a local folder whenever its data directory is a URL that reaches the store as anything
    but an untouched ``s3://`` string (argparse's ``type=Path``, a caller's ``Path``, another scheme)."""
    _gate_command(monkeypatch, "init", "--data-dir", by_url, "--operator", "avery")
    printed = re.search(r"sp_ak_\S+", capsys.readouterr().out)
    assert printed is not None
    assert list(here.iterdir()) == []
    with sp.open(_records(client)) as elsewhere:
        assert elsewhere.login(sp.Credential(printed[0])).me.name == "avery"

    served: list[Any] = []
    monkeypatch.setattr(sp.gate.uvicorn, "run", lambda app, **_: served.append(app))
    _gate_command(monkeypatch, "serve", "--data-dir", by_url)
    answer = _get(served[0], "/session/me", printed[0])
    assert answer.status_code == 200 and answer.json()["actor"]["name"] == "avery"
    assert list(here.iterdir()) == []


def test_a_login_link_minted_by_the_command_signs_in_once_on_any_server(
    client: object, by_url: str, here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command and the servers share only the bucket, so the link's one use is counted there."""
    sp.init_gate(_records(client), operator="avery")
    with sp.open(_records(client)) as first, sp.open(_records(client)) as second:
        _gate_command(monkeypatch, "login", "--data-dir", by_url, "--actor", "avery")
        link = parse_qs(urlsplit(capsys.readouterr().out.strip()).query)["token"][0]
        signed_in = first._client.get("/session/login", params={"token": link})
        assert signed_in.status_code == 303 and sp.gate.SESSION_COOKIE in signed_in.cookies
        for server in (first, second):
            again = server._client.get("/session/login", params={"token": link})
            assert again.status_code == 403 and "already used" in again.text
        assert second._client.get("/session/login", params={"token": "never-minted"}).status_code == 403
    assert list(here.iterdir()) == []


@pytest.mark.parametrize("spelled", [Path(URL), str(Path(URL)), URL.replace("s3:", "S3:"), "gs://workspace/preprod"])
def test_a_url_that_names_no_records_is_refused_before_it_becomes_a_folder(here: Path, spelled: str | Path) -> None:
    for opening in (
        lambda: sp.init_gate(spelled, operator="avery"),
        lambda: sp.open(spelled),
        lambda: sp.read(spelled),
        lambda: GateStore(spelled),
        lambda: sp.local.sandbox("avery", data_dir=spelled),
        lambda: sp.gate.mint_login_link(spelled, actor_id="sp://actor/avery"),
    ):
        with pytest.raises(ValueError, match="s3://bucket/prefix"):
            opening()
    assert list(here.iterdir()) == []


@pytest.mark.parametrize("folder", ["gate", "runs:7/gate"])
def test_a_folder_stays_a_folder(here: Path, folder: str) -> None:
    created = sp.init_gate(folder, operator="avery")
    assert (here / folder / "gate.db").is_file()
    with sp.open(Path(folder)) as world:
        assert world.login(created.credential).me.name == "avery"


# -- the local index lives as long as the worlds open on it -----------------------------------------------------------


@pytest.mark.parametrize("named", ["url", "records"])
def test_a_world_closed_leaves_no_folder(client: object, by_url: str, temp: Path, named: str) -> None:
    """Class: a temporary folder outlives its use whenever the only thing that removes it is a ``close()`` that is
    never reached, or that does not know the folder."""
    where = by_url if named == "url" else _records(client)
    created = sp.init_gate(where, operator="avery")
    assert list(temp.iterdir()) == []
    with sp.open(where) as world:
        world.login(created.credential).scopes.create(parent=sp.ROOT, path="desk", reason="a write")
        assert len(list(temp.iterdir())) == 1
    assert list(temp.iterdir()) == []


def test_a_world_closed_leaves_the_others_on_its_records_open(client: object, by_url: str, temp: Path) -> None:
    """Closed twice, it still gives back only its own hold on the index they share."""
    created = sp.init_gate(_records(client), operator="avery")
    server = GateStore(by_url)
    first, second = sp.open(by_url), sp.open(by_url)
    first.close()
    second.login(created.credential).scopes.create(parent=sp.ROOT, path="kept", reason="its index is still there")
    assert "/kept" in {scope.display_path for scope in server.list_scopes()}
    second.close()
    second.close()
    assert "/kept" in {scope.display_path for scope in server.list_scopes()}
    server.close()
    assert list(temp.iterdir()) == []


def test_a_composition_that_builds_its_own_store_leaves_no_folder(client: object, temp: Path) -> None:
    def composed(where: Any) -> Any:
        return sp.gate.create_app(where, gate_store=GateStore(where))

    created = sp.init_gate(_records(client), operator="avery")
    with sp.open(_records(client), app_factory=composed) as world:
        assert world.login(created.credential).me.name == "avery"
    assert list(temp.iterdir()) == []


def _gap_in_the_log(client: Any) -> None:
    keys = _records(client)._keys("log")
    client.delete_object(Bucket=BUCKET, Key=keys[len(keys) // 2])


def _newer_schema(client: Any) -> None:
    records = _records(client)
    newest = records._keys("snapshot")[-1]
    with tempfile.TemporaryDirectory() as folder:
        database = Path(folder) / "gate.db"
        database.write_bytes(records._get(newest) or b"")
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
            connection.commit()
        client.put_object(Bucket=BUCKET, Key=newest, Body=database.read_bytes())


def _unreadable_session_secret(client: Any) -> None:
    client.put_object(Bucket=BUCKET, Key=f"{PREFIX}/session_secret", Body=b"\xff\xfe")


@pytest.mark.parametrize("breaks", [_gap_in_the_log, _newer_schema, _unreadable_session_secret])
def test_an_open_that_fails_leaves_no_folder(client: object, temp: Path, breaks: Callable[[Any], None]) -> None:
    world, *_ = _expert_world(_records(client))
    world.close()
    breaks(client)
    before = set(temp.iterdir())
    with pytest.raises((RuntimeError, ValueError)):
        sp.open(_records(client))
    assert set(temp.iterdir()) == before


def test_an_init_that_fails_leaves_no_folder(client: object, temp: Path) -> None:
    with pytest.raises(ValueError, match="actor name"):
        sp.init_gate(_records(client), operator="avery; drop")
    assert list(temp.iterdir()) == []


def test_a_store_dropped_without_close_leaves_no_folder(client: object, temp: Path) -> None:
    sp.init_gate(_records(client), operator="avery")
    before = set(temp.iterdir())
    store = GateStore(_records(client))
    assert len(set(temp.iterdir()) - before) == 1
    del store
    gc.collect()
    assert set(temp.iterdir()) == before


def test_a_world_dropped_without_close_leaves_no_folder_and_holds_up_no_one(client: object, temp: Path) -> None:
    """The collector drops it on whatever thread it runs, one that holds the records' lock included."""
    records = _records(client)
    created = sp.init_gate(records, operator="avery")

    def drop() -> None:
        session = sp.open(records).login(created.credential)
        with records._lock:
            del session
            gc.collect()

    dropper = threading.Thread(target=drop, daemon=True)
    dropper.start()
    dropper.join(timeout=30)
    assert not dropper.is_alive()
    deadline = time.monotonic() + 30
    while list(temp.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert list(temp.iterdir()) == []


_PROCESS = f"""
import os, sys, tempfile
import boto3
from moto import mock_aws
import sp, sp.gate

with mock_aws():
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="{BUCKET}")
    created = sp.init_gate("{URL}", operator="avery")
"""


def _folders(temp: Path) -> list[str]:
    return sorted(path.name for path in temp.iterdir() if path.name.startswith("sp-"))


@pytest.mark.acceptance
def test_a_process_that_exits_without_closing_leaves_no_folder(tmp_path: Path) -> None:
    temp = tmp_path / "temp"
    temp.mkdir()
    left_open = f"""
    import faulthandler
    faulthandler.dump_traceback_later(60, exit=True)
    world = sp.open("{URL}")
    assert world.login(created.credential).me.name == "avery"
    from_bucket = sp.read("{URL}")
    sp.init_gate("{tmp_path / 'gate'}", operator="avery")
    from_folder = sp.read("{tmp_path / 'gate'}")
    print(len([name for name in os.listdir(tempfile.gettempdir()) if name.startswith("sp-")]))
"""
    finished = subprocess.run(
        [sys.executable, "-c", _PROCESS + left_open],
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, "TMPDIR": str(temp), "AWS_DEFAULT_REGION": "us-east-1"},
    )
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout.strip() == "3", finished.stdout
    assert _folders(temp) == []


@pytest.mark.acceptance
def test_a_server_stopped_by_a_signal_leaves_no_folder(tmp_path: Path) -> None:
    """uvicorn ends a SIGTERM'd process by raising the signal again, past every exit hook: the app's own shutdown is
    where its index goes."""
    temp = tmp_path / "temp"
    temp.mkdir()
    port = sp.local._free_port()
    serve = f"""
    sys.argv = ["sp.gate", "serve", "--data-dir", "{URL}", "--port", "{port}"]
    sp.gate.main()
"""
    server = subprocess.Popen(
        [sys.executable, "-c", _PROCESS + serve],
        env={**os.environ, "TMPDIR": str(temp), "AWS_DEFAULT_REGION": "us-east-1"},
    )
    try:
        deadline = time.monotonic() + 120
        while True:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0).is_success:
                    break
            except httpx.HTTPError:
                assert server.poll() is None and time.monotonic() < deadline, "the gate did not start"
                time.sleep(0.05)
        assert len(_folders(temp)) == 1
        server.send_signal(signal.SIGTERM)
        server.wait(timeout=30)
    finally:
        server.kill()
        server.wait(timeout=30)
    assert _folders(temp) == []


def test_a_write_begun_before_its_world_closed_is_refused_and_misses_no_later_index(client: object) -> None:
    records = _records(client)
    created = sp.init_gate(records, operator="avery")
    closed = GateStore(records)
    with closed.borrow() as connection:
        connection.execute("INSERT INTO meta (key, value) VALUES ('late', 'x')")
        closed.close()
        with sp.open(records) as reopened:
            logged = records._keys("log")
            with pytest.raises(RuntimeError, match="closed before this write"):
                connection.commit()
            assert records._keys("log") == logged
            reopened.login(created.credential).scopes.create(parent=sp.ROOT, path="next", reason="it writes on")
            written = _dump(records.materialize() / "gate.db")
    assert _dump(_records(client).materialize() / "gate.db") == written


@pytest.mark.parametrize("named", ["url", "records"])
def test_a_world_reopened_in_one_process_reads_what_was_written_since(client: object, by_url: str, named: str) -> None:
    """Class: an open answers from old records whenever this process still holds an index an earlier open built."""
    where = by_url if named == "url" else _records(client)
    created = sp.init_gate(where, operator="avery")

    def paths(world: sp.World) -> set[str]:
        return {scope.display_path for scope in world.login(created.credential).scopes.list()}

    def written_elsewhere(path: str) -> None:
        with sp.open(_records(client)) as other:
            other.login(created.credential).scopes.create(parent=sp.ROOT, path=path, reason="another process writes")

    with sp.open(where) as world:
        assert "/a" not in paths(world)
    written_elsewhere("a")
    with sp.open(where) as reopened:
        assert "/a" in paths(reopened)
        written_elsewhere("b")
        with sp.open(where) as beside:
            assert "/b" in paths(beside) and "/b" in paths(reopened)
            beside.login(created.credential).scopes.create(parent=sp.ROOT, path="c", reason="one index, two worlds")
            assert "/c" in paths(reopened)
