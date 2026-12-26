"""T14 contract witnesses: content pins and revision attestations."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any, ClassVar

import anyio
import pytest
from hypergraph import AsyncRunner, Graph, SyncRunner, interrupt, node
from hypster import HP

import sp
from sp.local import InMemoryBridge, InProcessGateServer
from sp.mint import engine_adapter


def qa_space(hp: HP, kb: sp.InstanceVersion) -> Graph:
    del hp, kb
    return Graph([], name="content-qa")


def seed_space(hp: HP) -> Graph:
    del hp
    return Graph([], name="seed")


def optional_qa_space(
    hp: HP, kb: sp.InstanceVersion | None = None
) -> Graph:
    del hp, kb
    return Graph([], name="optional-content-qa")


@node(output_name="answer")
def answer_from_version(question: str, kb_version: str) -> str:
    return f"{question} via {kb_version}"


def stamped_qa_space(hp: HP, kb: sp.InstanceVersion) -> Graph:
    del hp
    return Graph([answer_from_version], name="stamped-content-qa").bind(
        kb_version=kb.id
    )


_RUN_ENTERED = Event()
_ALLOW_RUN_TO_FINISH = Event()


@node(output_name="answer")
def blocked_answer(question: str, kb_version: str) -> str:
    _RUN_ENTERED.set()
    if not _ALLOW_RUN_TO_FINISH.wait(timeout=5):
        raise TimeoutError("T14 mid-run witness was not released")
    return f"{question} via {kb_version}"


def blocked_qa_space(hp: HP, kb: sp.InstanceVersion) -> Graph:
    del hp
    return Graph([blocked_answer], name="blocked-content-qa").bind(
        kb_version=kb.id
    )


@node(output_name="draft")
def draft_ingest(document: str) -> dict[str, str]:
    return {"document": document, "duplicate": "sla-policy-2024.pdf"}


@dataclass(frozen=True)
class CurationQuestion:
    prompt: str
    options: tuple[str, ...] = ("replace", "keep-both", "archive-old")
    evidence: tuple = ()
    answer_type: ClassVar[Any] = str


@interrupt(answer_name="curation_answer")
def curate_ingest(draft: dict[str, str]) -> CurationQuestion:
    return CurationQuestion(
        prompt=f"How should the duplicate {draft['duplicate']} land?"
    )


def curation_ingest_space(hp: HP) -> Graph:
    del hp
    return Graph([draft_ingest, curate_ingest], name="curation-ingest")


@dataclass(frozen=True)
class T14Harness:
    data_dir: Path
    session: sp.Session
    bridge: InMemoryBridge


@pytest.fixture
def t14_harness(
    tmp_path: Path, gate_server: InProcessGateServer
) -> Iterator[T14Harness]:
    bootstrap = sp.init_gate(tmp_path, operator="maya")
    process = gate_server.mount(tmp_path)
    bridge = InMemoryBridge(project_name=f"t14-{tmp_path.name}")
    world = sp.connect(process.url, bridge=bridge)
    try:
        yield T14Harness(
            data_dir=tmp_path,
            session=world.login(bootstrap.credential),
            bridge=bridge,
        )
    finally:
        world.close()
        process.terminate()
        process.wait(timeout=10)


def test_required_binding_refuses_missing_and_raw_object(
    t14_harness: T14Harness,
) -> None:
    maya = t14_harness.session
    qa = maya.runnables.register("content-qa", space=qa_space)

    with pytest.raises(TypeError, match=r"required uses binding 'kb'.*missing"):
        qa.configure()
    with pytest.raises(TypeError, match=r"uses\['kb'\].*got object"):
        qa.configure(uses={"kb": object()})
    with pytest.raises(TypeError, match=r"uses\['kb'\].*got str"):
        qa.configure(uses={"kb": "sp://knowledge-base/raw-address"})  # type: ignore[dict-item]


def test_optional_absent_and_explicit_none_share_defaulted_identity(
    t14_harness: T14Harness,
) -> None:
    maya = t14_harness.session
    qa = maya.runnables.register("optional-content-qa", space=optional_qa_space)

    absent = qa.configure()
    explicit_none = qa.configure(uses={"kb": None})

    assert absent.resolution.id == explicit_none.resolution.id
    assert absent.resolution.uses == {"kb": None}
    [binding] = absent.resolution.bindings
    assert binding.name == "kb"
    assert binding.instance_version is None
    assert binding.source == "defaulted"


def test_birth_binds_its_content_coordinate_or_refuses(
    t14_harness: T14Harness,
) -> None:
    """Birth is a configure of the kind's space (ADR 0013), so it carries the
    SAME content coordinate: a config-backed instance born from a space with a
    required binding names the exact version it was born against, and born
    without one it refuses instead of being born blind."""
    maya = t14_harness.session
    maya.runnables.register("content-source", space=seed_space)
    maya.runnables.register("content-qa", space=qa_space)
    kb = maya.layers.create(
        scope=sp.ROOT,
        name="birth-coordinate",
        space="content-source",
        overrides={"generation": 1},
        reason="the content the profile is born against",
    )

    born = maya.instances.create(
        scope=sp.ROOT,
        kind="product-variant",
        name="born-bound",
        using="content-qa",
        uses={"kb": kb},
        reason="birth binds the content coordinate",
    )
    birth = maya.resolve(born.birth_resolution).as_resolution()

    assert birth.uses == {"kb": kb.id}
    [binding] = birth.bindings
    assert (binding.name, binding.instance_version, binding.source) == (
        "kb",
        kb.id,
        "chosen",
    )

    # Born blind is not a birth: the required binding refuses exactly as it
    # does at configure(), and nothing is registered under that name.
    with pytest.raises(TypeError, match=r"required uses binding 'kb'.*missing"):
        maya.instances.create(
            scope=sp.ROOT,
            kind="product-variant",
            name="born-blind",
            using="content-qa",
            reason="birth without the required binding",
        )
    assert "born-blind" not in {item.name for item in maya.instances.list()}

    # A content birth has no space to bind against, so it refuses uses=
    # exactly as it already refuses values=.
    with pytest.raises(TypeError, match="uses= is only valid with using="):
        maya.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="content-born",
            content={"pages": []},
            uses={"kb": kb},
            reason="content birth cannot bind",
        )


def test_version_pin_is_named_in_the_resolution_and_changes_the_fingerprint(
    t14_harness: T14Harness,
) -> None:
    maya = t14_harness.session
    maya.runnables.register("content-source", space=seed_space)
    qa = maya.runnables.register("content-qa", space=qa_space)
    first_kb = maya.layers.create(
        scope=sp.ROOT,
        name="kb-coordinate",
        space="content-source",
        overrides={"generation": 1},
        reason="the content coordinate starts at v1",
    )
    second_kb = maya.layers.set(
        scope=sp.ROOT,
        space="content-source",
        overrides={"generation": 2},
        reason="the same content coordinate advances to v2",
    )

    first = qa.configure(uses={"kb": first_kb})
    second = qa.configure(uses={"kb": second_kb})

    assert first_kb.instance == second_kb.instance
    assert (first_kb.version, second_kb.version) == (1, 2)
    assert first.resolution.uses == {"kb": first_kb.id}
    assert second.resolution.uses == {"kb": second_kb.id}
    assert (
        first.resolution.effective_fingerprint
        != second.resolution.effective_fingerprint
    )


def test_revision_attestation_appends_typed_history_without_bumping_version(
    t14_harness: T14Harness,
) -> None:
    maya = t14_harness.session
    data_dir = t14_harness.data_dir
    maya.runnables.register("seed", space=seed_space)
    kb = maya.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="revision-kb",
        using="seed",
        reason="birth version stays pinned",
    )
    with sqlite3.connect(data_dir / "gate.db") as connection:
        tables_before = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    blobs_before = sorted((data_dir / "blobs").iterdir())

    first = maya.instances.revise(
        kb,
        digest="a" * 64,
        reason="the first content receipt",
    )
    second = maya.instances.revise(
        maya.instances.select(kb),
        digest="b" * 64,
        reason="the second content receipt",
    )

    assert isinstance(first, sp.ContentRevision)
    assert first.parent is None
    assert first.instance_version == kb.id
    assert first.content_digest == "a" * 64
    assert second.parent == first.id
    assert second.instance_version == kb.id
    assert second.content_digest == "b" * 64
    assert maya.instances.select(kb).version.id == kb.id
    history = maya.instances.select(kb).history()
    assert [type(item) for item in history] == [
        sp.InstanceVersion,
        sp.ContentRevision,
        sp.ContentRevision,
    ]
    assert "v1 · rev 2" in repr(second)

    with sqlite3.connect(data_dir / "gate.db") as connection:
        tables_after = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        rows = connection.execute(
            "SELECT role, body FROM manifests WHERE role='content-revision' "
            "ORDER BY rowid"
        ).fetchall()
    assert tables_after == tables_before
    assert len(rows) == 2
    assert all(role == "content-revision" for role, _body in rows)
    stored_states = [json.loads(body)["state"] for _role, body in rows]
    assert all(
        set(state)
        == {
            "parent",
            "instance_version",
            "content_digest",
            "revision",
            "version",
            "reason",
        }
        for state in stored_states
    )
    assert sorted((data_dir / "blobs").iterdir()) == blobs_before


def test_concurrent_revision_attestations_serialize_on_one_parent_chain(
    t14_harness: T14Harness,
) -> None:
    maya = t14_harness.session
    maya.runnables.register("seed", space=seed_space)
    kb = maya.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="concurrent-kb",
        using="seed",
        reason="concurrency witness",
    )

    def attest(index: int) -> sp.ContentRevision:
        return maya.instances.revise(
            kb,
            digest=f"{index:064x}",
            reason=f"concurrent receipt {index}",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        revisions = list(pool.map(attest, range(1, 9)))

    ordered = sorted(revisions, key=lambda item: item.revision)
    assert [item.revision for item in ordered] == list(range(1, 9))
    assert [item.parent for item in ordered] == [
        None,
        *[item.id for item in ordered[:-1]],
    ]
    assert len({item.id for item in ordered}) == 8
    assert maya.instances.select(kb).version.id == kb.id


def test_same_resolution_stamps_the_revision_acquired_at_each_run_entry(
    t14_harness: T14Harness,
) -> None:
    maya = t14_harness.session
    maya.runnables.register("seed", space=seed_space)
    qa = maya.runnables.register("stamped-content-qa", space=stamped_qa_space)
    kb = maya.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="stamped-kb",
        using="seed",
        reason="run-entry revision witness",
    )
    first_revision = maya.instances.revise(
        kb,
        digest="c" * 64,
        reason="content before the first run",
    )
    configured = qa.configure(uses={"kb": kb})

    SyncRunner().run(configured.runtime, {"question": "before"})
    second_revision = maya.instances.revise(
        kb,
        digest="d" * 64,
        reason="content before the second run",
    )
    reconfigured = qa.configure(uses={"kb": kb})
    SyncRunner().run(configured.runtime, {"question": "after"})

    traces = t14_harness.bridge.traces(configured.resolution.id)
    assert len(traces) == 2
    revision_stamps = {
        tuple(next(span for span in trace.spans if span.parent_id is None).attributes["sp.revision"])
        for trace in traces
    }
    assert revision_stamps == {
        (first_revision.id,),
        (second_revision.id,),
    }
    assert all(
        span.attributes["sp.content"] == [kb.id]
        and span.attributes["sp.revision"]
        in ([first_revision.id], [second_revision.id])
        for trace in traces
        for span in trace.spans
    )
    assert configured.resolution.uses == {"kb": kb.id}
    assert (
        reconfigured.resolution.effective_fingerprint
        == configured.resolution.effective_fingerprint
    )
    assert maya.instances.select(kb).version.id == kb.id


def test_mid_run_attestation_cannot_change_the_frozen_revision_stamp(
    t14_harness: T14Harness,
) -> None:
    _RUN_ENTERED.clear()
    _ALLOW_RUN_TO_FINISH.clear()
    maya = t14_harness.session
    try:
        maya.runnables.register("seed", space=seed_space)
        qa = maya.runnables.register("blocked-content-qa", space=blocked_qa_space)
        kb = maya.instances.create(
            scope=sp.ROOT,
            kind="knowledge-base",
            name="mid-run-kb",
            using="seed",
            reason="mid-run snapshot witness",
        )
        acquired = maya.instances.revise(
            kb,
            digest="e" * 64,
            reason="head acquired by the blocked run",
        )
        configured = qa.configure(uses={"kb": kb})

        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(
                SyncRunner().run,
                configured.runtime,
                {"question": "which revision?"},
            )
            assert _RUN_ENTERED.wait(timeout=5)
            appended_mid_run = maya.instances.revise(
                kb,
                digest="f" * 64,
                reason="appended while the node was blocked",
            )
            _ALLOW_RUN_TO_FINISH.set()
            running.result(timeout=5)

        [trace] = t14_harness.bridge.traces(configured.resolution.id)
        assert all(
            span.attributes["sp.revision"] == [acquired.id]
            for span in trace.spans
        )
        assert acquired.id != appended_mid_run.id
    finally:
        _ALLOW_RUN_TO_FINISH.set()


def test_silent_capture_stamps_content_and_revision_acquired_at_bracket_entry(
    t14_harness: T14Harness,
) -> None:
    maya = t14_harness.session
    maya.runnables.register("seed", space=seed_space)
    qa = maya.runnables.register("content-qa", space=qa_space)
    kb = maya.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="capture-kb",
        using="seed",
        reason="capture snapshot witness",
    )
    revision = maya.instances.revise(
        kb,
        digest="1" * 64,
        reason="content before capture",
    )
    configured = qa.configure(uses={"kb": kb})

    with configured.capture(inputs={"question": "q"}, reason="silent") as run:
        run.complete({"answer": "a"})

    [trace] = t14_harness.bridge.traces(configured.resolution.id)
    assert all(span.attributes["sp.content"] == [kb.id] for span in trace.spans)
    assert all(
        span.attributes["sp.revision"] == [revision.id] for span in trace.spans
    )


def test_paused_ingest_composes_park_decide_and_resumable_verbatim(
    t14_harness: T14Harness,
) -> None:
    maya = t14_harness.session
    ingest = maya.runnables.register(
        "curation-ingest", space=curation_ingest_space
    )
    configured = ingest.configure()
    result = anyio.run(
        AsyncRunner().run,
        configured.runtime,
        {"document": "sla-policy-2026.pdf"},
    )
    pause = engine_adapter().pause_of(result)
    assert pause is not None
    resume_recipe = {
        "target": "sp://runnable/curation-ingest",
        "values": {},
        "inputs": {"document": "sla-policy-2026.pdf"},
        "seeds": {},
        "response_key": pause.response_key,
    }

    parked = maya.interrupts.park(
        kind="curation",
        prompt=pause.payload.prompt,
        options=list(pause.payload.options),
        payload={"node": pause.node, "prompt": pause.payload.prompt},
        response_key=pause.response_key,
        source=sp.InterruptSource(
            resolution=configured.resolution.id,
            node=pause.node,
        ),
        resume=resume_recipe,
        scope=sp.ROOT,
        reason="the ingestion graph paused for curation",
    )
    maya.decide(
        parked,
        option="replace",
        reason="the new runbook supersedes the duplicate",
        answer={"selected": "replace"},
    )
    resumed = next(
        item
        for item in maya.interrupts.resumable(scope=sp.ROOT)
        if item.id == parked.id
    )

    assert isinstance(resumed.proposal, sp.InterruptProposal)
    assert resumed.proposal.resume == resume_recipe
