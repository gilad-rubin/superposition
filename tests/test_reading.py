"""A reading (ADR 0017): a second deployment reads what the first decided where its records are kept, with no key, and
writes nothing there. A production host moves only to the release its pre-prod's experts made live, and runs no gate."""

from __future__ import annotations

import gc
import hashlib
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import boto3
import pytest
from hypergraph import Graph
from hypster import HP
from moto import mock_aws

import sp
from sp.store import _s3

BUCKET = "workspace"
PREFIX = "preprod/superposition"
NAME = "Beacon-Runbooks"


@pytest.fixture
def client() -> Iterator[object]:
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        yield s3


def _objects(client: object) -> dict[str, str]:
    """Every object under the world's prefix, by key, with its ETag: what a reading must leave as it found."""
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=PREFIX)  # type: ignore[attr-defined]
    return {item["Key"]: item["ETag"] for page in pages for item in page.get("Contents", [])}


def _approve(where: object, words: str, number: int) -> tuple[sp.World, sp.Credential, sp.Session]:
    """A world where an expert of prompts seals release `number` (one text, `words`) and makes it live."""
    created = sp.init_gate(where, operator="avery")
    world = sp.open(where)
    operator = world.login(created.credential)
    prompts = operator.scopes.create(parent=sp.ROOT, path="prompts", reason="the texts the agent reads")
    operator.register_kind(sp.KindManifest(kind="instructions", family="document-payload"))
    expert = operator.actors.add(
        name="lee-editor",
        kind="human",
        grants=[
            sp.Grant(act="instances.publish", scope_id=prompts.id, effect="perform"),
            sp.Grant(act="releases.seal", scope_id=prompts.id, effect="perform"),
            *[sp.Grant(act=act, scope_id=sp.ROOT, effect="perform") for act in ("deployments.propose-live", "deployments.set-live")],
        ],
        reason="approves releases for members",
    )
    editor = world.login(expert.credential)
    _make_live(operator, editor, prompts, words, number)
    return world, created.credential, editor


def _make_live(operator: sp.Session, editor: sp.Session, prompts: object, words: str, number: int) -> None:
    try:
        handle = editor.instances.select(f"instructions/{NAME}")
        version = handle.publish(content={"text": words}, reason=f"the words of release {number}")
    except sp.NotFound:
        version = operator.instances.create(
            kind="instructions", name=NAME, content={"text": words}, scope=prompts, reason="the agent's instructions"
        )
    seal = editor.releases.seal(
        f"{NAME}#{number}", {"instructions": version}, evidence={"release": number}, reason=f"release {number}",
        scope=prompts,
    )
    try:
        current = editor.live(NAME).release
    except sp.NotFound:
        current = None
    proposal = editor.propose_live(
        name=NAME, release=seal.id, evidence=[], reason=f"release {number} checked",
        expected_current=current.id if current is not None else sp.NOTHING_LIVE,
    )
    editor.decide(proposal, option="set-live", reason=f"release {number} checked")


def _reads(reading: sp.Reading) -> dict[str, object]:
    """What the follower asks: the release live, its words, and who made it live, when and why."""
    live = reading.live(NAME)
    assert live.release is not None
    decision = reading.decision(live.decision)
    names = {actor.id: actor.name for actor in reading.list_actors()}
    return {
        "subject": live.release.subject,
        "words": reading.content(live.release.state["materials"]["instructions"])["text"],
        "by": names[decision.resolved_by or ""],
        "why": decision.resolved_reason,
        "made": [each.to_manifest for each in reading.decisions.list(act="deployments.set-live", status="resolved", subject=NAME)],
        "sealed": sorted(seal.subject for seal in reading.releases.list()),
    }


def test_a_follower_reads_the_release_made_live_with_no_key_and_writes_nothing(
    client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=client)
    world, _, _ = _approve(records, "Credit outages by the hour.", 7)
    world.close()
    # Every write is due a fold into a snapshot now: a writer's open would put one; a reading never does.
    monkeypatch.setattr(_s3, "CHECKPOINT_EVERY", 1)
    before = _objects(client)

    with sp.read(sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=client)) as reading:
        read = _reads(reading)
        with pytest.raises(sp.NotFound):
            reading.live("Another-Name")

    assert read["subject"] == f"{NAME}#7" and read["words"] == "Credit outages by the hour."
    assert read["by"] == "lee-editor" and read["why"] == "release 7 checked"
    assert len(read["made"]) == 1 and read["sealed"] == [f"{NAME}#7"]
    assert _objects(client) == before


def test_a_reading_is_the_records_as_they_stood_when_it_opened(client: object) -> None:
    records = sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=client)
    world, operator_key, editor = _approve(records, "Credit outages by the hour.", 7)
    held = sp.read(records)
    prompts = next(scope for scope in editor.scopes.list() if scope.display_path.strip("/") == "prompts")
    _make_live(world.login(operator_key), editor, prompts, "Credit outages by the hour; check the status page hourly.", 8)

    assert _reads(held)["subject"] == f"{NAME}#7"
    held.close()
    with sp.read(records) as fresh:
        now = _reads(fresh)
    assert now["subject"] == f"{NAME}#8" and now["words"] == "Credit outages by the hour; check the status page hourly."
    assert len(now["made"]) == 2 and now["sealed"] == [f"{NAME}#7", f"{NAME}#8"]
    world.close()


def test_a_reading_puts_nothing_in_the_bucket(client: object) -> None:
    reading = sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=client).reading()
    with pytest.raises(PermissionError, match="never writes"):
        reading.put_blob("00" * 32, b"{}")
    assert _objects(client) == {}


def test_a_folder_world_reads_the_same_and_its_files_stay_as_they_were(tmp_path: Path) -> None:
    world, _, _ = _approve(tmp_path, "Credit outages by the hour.", 7)
    world.close()
    files = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(tmp_path.rglob("*")) if path.is_file()}

    reading = sp.read(tmp_path)
    read = _reads(reading)
    reading.close()

    assert read["subject"] == f"{NAME}#7" and read["words"] == "Credit outages by the hour." and read["by"] == "lee-editor"
    after = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(tmp_path.rglob("*")) if path.is_file()}
    assert after == files


def answers_space(hp: HP) -> Graph:
    del hp
    return Graph([], name="answers")


def answers_space_in_its_new_home(hp: HP) -> Graph:
    del hp
    return Graph([], name="answers")


def test_a_reading_opens_a_runnable_by_its_logical_name_or_an_earlier_address(tmp_path: Path) -> None:
    """The follower's code may keep the space elsewhere than the code that registered it, and it has no key to say so."""
    recorded = f"{answers_space.__module__}:{answers_space.__qualname__}"
    created = sp.init_gate(tmp_path, operator="avery")
    with sp.open(tmp_path) as world:
        session = world.login(created.credential)
        session.runnables.ensure("by-address", space=answers_space)
        session.runnables.ensure("by-name", space=answers_space, ref="by-name")

    moved = answers_space_in_its_new_home
    with sp.read(tmp_path) as reading:
        for name in ("by-address", "by-name"):
            opened = reading.runnable(name, space=moved, ref=name, aliases=(recorded,))
            assert opened.space is moved
        with pytest.raises(sp.Conflict, match="different space"):
            reading.runnable("by-address", space=moved, ref="by-address")
        with pytest.raises(sp.Conflict, match="different space"):
            reading.runnable("by-name", space=moved, aliases=(recorded,))


def _newer_schema(folder: Path) -> None:
    with closing(sqlite3.connect(folder / "gate.db")) as connection:
        connection.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        connection.commit()


def _no_database(folder: Path) -> None:
    for beside in ("gate.db-wal", "gate.db-shm"):
        (folder / beside).unlink(missing_ok=True)
    (folder / "gate.db").write_bytes(b"not a database" * 400)


@pytest.mark.parametrize("kept_in", ["folder", "bucket"])
def test_a_reading_closed_or_dropped_leaves_no_folder(client: object, tmp_path: Path, temp: Path, kept_in: str) -> None:
    """Class: a reading's own copy outlives it whenever ``close()`` is never reached: dropped, or failed on opening."""
    where = tmp_path / "gate" if kept_in == "folder" else sp.S3Records(bucket=BUCKET, prefix=PREFIX, client=client)
    sp.init_gate(where, operator="avery")
    before = set(temp.iterdir())
    with sp.read(where) as closed:
        closed.refresh()
        assert len(set(temp.iterdir()) - before) == 1
    assert set(temp.iterdir()) == before

    dropped = sp.read(where)
    assert [actor.name for actor in dropped.list_actors()] == ["avery"]
    assert len(set(temp.iterdir()) - before) == 1
    del dropped
    gc.collect()
    assert set(temp.iterdir()) == before


@pytest.mark.parametrize("breaks", [_newer_schema, _no_database])
def test_a_reading_that_cannot_open_leaves_no_folder(
    tmp_path: Path, temp: Path, breaks: Callable[[Path], None]
) -> None:
    """A reading already open keeps answering as it last stood when its refresh cannot open the new copy."""
    folder = tmp_path / "gate"
    sp.init_gate(folder, operator="avery")
    reading = sp.read(folder)
    breaks(folder)
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        sp.read(folder)
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        reading.refresh()
    assert [actor.name for actor in reading.list_actors()] == ["avery"]
    assert len(list(temp.iterdir())) == 1
    reading.close()
    assert list(temp.iterdir()) == []
