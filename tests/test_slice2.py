from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx
import pytest

from projects.handbook_demo import (
    HandbookSession as Gate,
    page_index_space,
    runbook_ingest_space,
    synthetic_2026_pdf,
)
from projects.handbook_demo.records import Upload
import sp
from scripts.handbook_demo_loop import add_index, search, upload as run_upload
from sp import (
    AuthorizationRefused,
    Conflict,
    Decision,
    Manifest,
    NotFound,
    PhoenixBridge,
    SpError,
    StaleSubject,
    UploadProposal,
    UploadReceipt,
    init_gate,
)
from sp.local import (
    InMemoryBridge,
    InProcessGate,
    InProcessGateServer,
    session_credential,
    worker_identity,
)
from tests.test_slice4 import (
    PhoenixWorld,
    World as HandbookWorld,
    memory_golden_handbook_world,
    memory_world,
    phoenix_world,
)


__all__ = ["memory_golden_handbook_world", "memory_world", "phoenix_world"]


CORPUS = Path(__file__).resolve().parents[1] / "projects/handbook_demo/corpus"
RUNBOOKS = (
    ("Default/11.2020 Onboarding Überblick.pdf", "Default"),
    ("Ops/Support Ops - incident response.pdf", "Ops"),
    ("Ops/Support Ops - SLA credits and escalation.pdf", "Ops"),
    ("Billing/Billing - invoices and refunds.pdf", "Billing"),
    ("Platform/Platform - API migration 2026.pdf", "Platform"),
)


def test_missing_targets_do_not_mint_unused_upload_or_index_resolutions(
    world: World,
) -> None:
    world.operator.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    world.operator.runnables.register(
        "page-index", space=page_index_space, scope=sp.ROOT
    )
    unused_bridge = cast(PhoenixBridge, object())
    before = world.operator.list_resolutions()

    with pytest.raises(NotFound, match="instance is not registered.*missing-kb"):
        run_upload(
            world.expert.instances.select("knowledge-base/missing-kb"),
            using="runbook-ingest",
            filename="missing.pdf",
            content=b"not reached",
            meta={"station": "Ops"},
            reason="prove mint-last upload",
            bridge=unused_bridge,
        )
    with pytest.raises(NotFound, match="instance is not registered.*missing-kb"):
        add_index(
            world.operator.instances.select("knowledge-base/missing-kb"),
            using="page-index",
            name="alternate",
            reason="prove mint-last index",
            bridge=unused_bridge,
        )

    assert world.operator.list_resolutions() == before


def test_w5_two_selections_refuse_stale_write_and_reselect_retry_succeeds(
    world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    bridge, _process = phoenix
    world.operator.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    world.operator.runnables.register(
        "page-index", space=page_index_space, scope=sp.ROOT
    )
    birth = world.operator.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="handbook-kb",
        using="runbook-ingest",
        reason="birth the runbook knowledge base",
    )
    assert isinstance(birth, Manifest)
    first = world.operator.instances.select("knowledge-base/handbook-kb")
    second = world.operator.instances.select("knowledge-base/handbook-kb")

    first_upload = run_upload(
        first,
        using="runbook-ingest",
        filename="first.pdf",
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="land the first selected write",
        bridge=bridge,
    )
    assert first_upload.status == "applied"
    assert second.current().id == first_upload.applied_version
    assert second.pin == birth.id

    with pytest.raises(
        StaleSubject,
        match=rf"stale instance write.*current {first_upload.applied_version!r}.*pinned {second.pin!r}",
    ):
        run_upload(
            second,
            using="runbook-ingest",
            filename="second.pdf",
            content=synthetic_2026_pdf(),
            meta={"station": "Platform"},
            reason="refuse the stale selected write",
            bridge=bridge,
        )
    with pytest.raises(
        StaleSubject,
        match=rf"stale instance write.*current {first_upload.applied_version!r}.*pinned {second.pin!r}",
    ):
        add_index(
            second,
            using="page-index",
            name="stale-alternate",
            reason="refuse a stale selected index write",
            bridge=bridge,
        )
    assert search(
        second,
        query="2026 Goodwill credit 75 USD/seat",
        index="default",
    )

    fresh = world.operator.instances.select("knowledge-base/handbook-kb")
    retry = run_upload(
        fresh,
        using="runbook-ingest",
        filename="second.pdf",
        content=synthetic_2026_pdf(),
        meta={"station": "Platform"},
        reason="retry from a fresh selection",
        bridge=bridge,
    )
    assert retry.status == "applied"
    assert retry.applied_version != first_upload.applied_version

    decision_handle = world.operator.instances.select("knowledge-base/handbook-kb")
    parked = run_upload(
        decision_handle,
        using="runbook-ingest",
        filename="second.pdf",
        content=synthetic_2026_pdf(),
        meta={"station": "Platform"},
        reason="park a collision against the selected version",
        bridge=bridge,
    )
    assert parked.status == "parked"
    assert parked.decision is not None
    assert [version.version for version in decision_handle.history()] == [1, 2, 3]
    with pytest.raises(
        AuthorizationRefused, match="must be applied through an InstanceHandle"
    ):
        world.operator.decide(
            parked.decision,
            option="replace",
            reason="refuse an unpinned instance decision",
        )

    moved = run_upload(
        world.operator.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="third.pdf",
        content=synthetic_2026_pdf(),
        meta={"station": "Billing"},
        reason="move the instance after parking the decision",
        bridge=bridge,
    )
    with pytest.raises(
        StaleSubject,
        match=rf"stale instance write.*current {moved.applied_version!r}.*pinned {decision_handle.pin!r}",
    ):
        decision_handle.decide(
            parked.decision,
            option="replace",
            reason="refuse a stale selected decision",
        )
    assert [version.version for version in decision_handle.history()] == [1, 2, 3, 4]

    fresh_decision_handle = world.operator.instances.select(
        "knowledge-base/handbook-kb"
    )
    fresh_parked = run_upload(
        fresh_decision_handle,
        using="runbook-ingest",
        filename="third.pdf",
        content=synthetic_2026_pdf(),
        meta={"station": "Billing"},
        reason="park against a fresh selection",
        bridge=bridge,
    )
    assert fresh_parked.decision is not None
    applied = fresh_decision_handle.decide(
        fresh_parked.decision,
        option="replace",
        reason="apply through the fresh selected handle",
    )
    assert applied.parent == fresh_decision_handle.pin
    assert [
        version.version
        for version in world.operator.instances.select(
            "knowledge-base/handbook-kb"
        ).history()
    ] == [1, 2, 3, 4, 5]


# A fixed 20s ceiling on subprocess startup flakes under machine load
# (parallel builds, `-n4` workers competing for CPU/process-spawn
# bandwidth): the child interpreter is slow to boot, not stuck. Poll-until
# -ready stays; only the ceiling grows, generously and load-independently
# (real failure, 2026-07-11: "gate did not start within 20 seconds").
_GATE_STARTUP_DEADLINE_SECONDS = 120.0


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_http(
    process: subprocess.Popen[str],
    url: str,
    timeout: float,
    log_path: Path | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            output = log_path.read_text(encoding="utf-8") if log_path else ""
            raise AssertionError(f"process exited during startup:\n{output}")
        try:
            if httpx.get(url, timeout=0.2).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.05)
    process.terminate()
    process.wait(timeout=10)
    raise AssertionError(f"process did not start within {timeout} seconds: {url}")


def _start_physical_gate(data_dir: Path, port: int) -> subprocess.Popen[str]:
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "projects.handbook_demo.gate",
            "serve",
            "--data-dir",
            str(data_dir),
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    _wait_for_http(
        process, f"http://127.0.0.1:{port}/health", _GATE_STARTUP_DEADLINE_SECONDS
    )
    return process


def _wait_for_trace(bridge: PhoenixBridge, resolution: str, trace_id: str):
    trace = bridge.wait_for_trace(trace_id=trace_id, span_count=2, timeout=10)
    assert any(
        span.attributes.get("sp.resolution") == resolution for span in trace.spans
    )
    return trace


@dataclass(frozen=True)
class World:
    data_dir: Path
    operator: Gate
    expert: Gate
    agent: Gate
    process: InProcessGate | subprocess.Popen[str]
    sp_world: sp.World


@pytest.fixture
def world(tmp_path: Path, gate_server: InProcessGateServer) -> World:
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    operator = Gate(sp_world, bootstrap.credential)
    expert_actor = operator.actors.add(
        name="dan", kind="human", role="expert", reason="slice2 expert"
    )
    agent_actor = operator.actors.add(
        name="ingest-bot", kind="agent", role="agent", reason="slice2 ingest agent"
    )
    current = World(
        data_dir=data_dir,
        operator=operator,
        expert=Gate(sp_world, expert_actor.credential),
        agent=Gate(sp_world, agent_actor.credential),
        process=process,
        sp_world=sp_world,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture
def prepared_world(memory_world: HandbookWorld) -> World:
    """Adapt the standard one-runbook golden copy to the Slice 2 test handle."""

    return World(
        data_dir=memory_world.data_dir,
        operator=memory_world.operator,
        expert=memory_world.expert,
        agent=memory_world.agent,
        process=memory_world.process,
        sp_world=memory_world.sp_world,
    )


@pytest.fixture
def phoenix(
    request: pytest.FixtureRequest,
) -> tuple[PhoenixBridge, subprocess.Popen[str]]:
    return (
        InMemoryBridge(project_name=f"memory-slice2-{request.node.name}"),
        cast(subprocess.Popen[str], object()),
    )


@pytest.fixture(scope="module")
def real_phoenix(
    phoenix_world: PhoenixWorld,
    request: pytest.FixtureRequest,
) -> tuple[PhoenixBridge, subprocess.Popen[str]]:
    project = worker_identity(
        worker=os.environ.get("PYTEST_XDIST_WORKER", "master"),
        test=request.node.nodeid,
    ).phoenix_project
    yield (
        PhoenixBridge(
            phoenix_world.url,
            project_name=project,
            api_key=phoenix_world.dan.api_key,
        ),
        phoenix_world.process,
    )


def test_k1_fresh_world_ingests_real_runbooks_and_retrieves_expected_document(
    world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    bridge, _process = phoenix
    world.operator.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    version = world.expert.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="handbook-kb",
        using="runbook-ingest",
        reason="birth the runbook knowledge base",
    )
    assert isinstance(version, Manifest)

    for relative_path, station in RUNBOOKS:
        path = CORPUS / relative_path
        outcome = run_upload(
            world.expert.instances.select("knowledge-base/handbook-kb"),
            using="runbook-ingest",
            filename=path.name,
            content=path.read_bytes(),
            meta={"station": station},
            reason=f"ingest {path.name}",
            bridge=bridge,
        )
        assert outcome.status == "applied"

    documents = world.operator.list_documents("handbook-kb")
    assert [(document.title, document.station) for document in documents] == [
        (Path(relative_path).stem, station) for relative_path, station in RUNBOOKS
    ]
    assert sum(document.page_count for document in documents) > len(documents)

    hits = search(
        world.operator.instances.select("knowledge-base/handbook-kb"),
        query="Goodwill waiver incident review",
        index="default",
        limit=2,
    )
    assert hits[0].title == "Support Ops - SLA credits and escalation"
    assert hits[0].station == "Ops"
    assert "Service credit 5 USD/seat by EOD" in hits[0].text


def test_k2_second_index_has_distinct_identity_and_fails_alone_when_corrupt(
    prepared_world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    world = prepared_world
    bridge, _process = phoenix
    world.operator.runnables.register(
        "page-index", space=page_index_space, scope=sp.ROOT
    )

    alternate = add_index(
        world.operator.instances.select("knowledge-base/handbook-kb"),
        using="page-index",
        name="alternate",
        values={"embedder": "local-b"},
        reason="prepare the second local index",
        bridge=bridge,
    )
    indexes = world.operator.list_indexes("handbook-kb")
    assert [index.name for index in indexes] == ["alternate", "default"]
    assert len({index.prepared_id for index in indexes}) == 2
    assert alternate.prepared_id != next(
        index.prepared_id for index in indexes if index.name == "default"
    )

    (world.data_dir / alternate.storage_ref).write_text("corrupt\n", encoding="utf-8")
    with pytest.raises(Conflict, match="index 'alternate'.*missing or corrupt"):
        search(
            world.operator.instances.select("knowledge-base/handbook-kb"),
            query="Goodwill waiver incident review",
            index="alternate",
        )

    default_hits = search(
        world.operator.instances.select("knowledge-base/handbook-kb"),
        query="Goodwill waiver incident review",
        index="default",
    )
    assert default_hits[0].title == "Support Ops - SLA credits and escalation"


def test_k7_add_index_does_not_reupload_or_mutate_default_vectors(
    prepared_world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    world = prepared_world
    bridge, _process = phoenix
    world.operator.runnables.register(
        "page-index", space=page_index_space, scope=sp.ROOT
    )
    uploads_before = world.operator.list_uploads("handbook-kb")
    default_before = next(
        index
        for index in world.operator.list_indexes("handbook-kb")
        if index.name == "default"
    )
    default_bytes_before = (world.data_dir / default_before.storage_ref).read_bytes()

    add_index(
        world.operator.instances.select("knowledge-base/handbook-kb"),
        using="page-index",
        name="alternate",
        values={"embedder": "local-b"},
        reason="prepare the second local index",
        bridge=bridge,
    )

    assert world.operator.list_uploads("handbook-kb") == uploads_before
    default_after = next(
        index
        for index in world.operator.list_indexes("handbook-kb")
        if index.name == "default"
    )
    assert default_after == default_before
    assert (
        world.data_dir / default_after.storage_ref
    ).read_bytes() == default_bytes_before


def test_k3_same_title_parks_without_changing_documents_or_search(
    prepared_world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    world = prepared_world
    bridge, _process = phoenix
    path = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
    documents_before = world.operator.list_documents("handbook-kb")
    search_before = search(
        world.operator.instances.select("knowledge-base/handbook-kb"),
        query="Goodwill waiver incident review",
        index="default",
    )

    parked = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="propose the 2026 SLA edition",
        bridge=bridge,
    )

    assert parked.status == "parked"
    assert parked.applied_version is None
    assert world.operator.list_documents("handbook-kb") == documents_before
    assert (
        search(
            world.operator.instances.select("knowledge-base/handbook-kb"),
            query="Goodwill waiver incident review",
            index="default",
        )
        == search_before
    )
    pending = world.expert.pending()
    assert len(pending) == 1
    assert pending[0].decision == parked.decision
    assert [option.name for option in pending[0].options] == [
        "replace",
        "keep-both",
        "archive-old",
    ]


def test_k4_replace_survives_restart_and_changes_content_not_only_version(
    prepared_world: World,
    phoenix: tuple[PhoenixBridge, subprocess.Popen[str]],
    gate_server: InProcessGateServer,
) -> None:
    world = prepared_world
    bridge, _process = phoenix
    path = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
    old_document = world.operator.list_documents("handbook-kb")[0]
    previous = world.operator.resolve(
        world.operator.instances.list()[0].current_version
    )
    assert isinstance(previous, Manifest)
    parked = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="propose the 2026 SLA edition",
        bridge=bridge,
    )
    assert parked.decision is not None

    world.process.terminate()
    world.process.wait(timeout=10)
    fresh_process = gate_server.mount(world.data_dir)
    fresh_sp = sp.connect(fresh_process.url)
    try:
        fresh_expert = Gate(fresh_sp, session_credential(world.expert))
        version = fresh_expert.instances.select("knowledge-base/handbook-kb").decide(
            parked.decision,
            option="replace",
            reason="adopt the 2026 SLA edition",
        )

        assert version.version == previous.version + 1
        assert version.parent == previous.id
        decision = next(
            item for item in fresh_expert.decisions.list() if item.id == parked.decision
        )
        assert isinstance(decision.application, UploadReceipt)
        assert decision.application.to_manifest == version.id
        changed = fresh_expert.get_document("handbook-kb", old_document.id)
        assert changed.sha256 != old_document.sha256
        assert "2026 SLA runbook" in changed.pages[0].text
        assert "Goodwill credit 75 USD/seat" in changed.pages[0].text
        hits = search(
            fresh_expert.instances.select("knowledge-base/handbook-kb"),
            query="2026 Goodwill credit 75 USD/seat",
            index="default",
        )
        assert hits[0].document_id == old_document.id
        assert "2026 SLA runbook" in hits[0].text
    finally:
        fresh_sp.close()
        fresh_process.terminate()
        fresh_process.wait(timeout=10)


@pytest.mark.parametrize("option", ["keep-both", "archive-old"])
def test_k5_keep_both_and_archive_old_change_the_served_set_as_named(
    option: str,
    prepared_world: World,
    phoenix: tuple[PhoenixBridge, subprocess.Popen[str]],
) -> None:
    world = prepared_world
    bridge, _process = phoenix
    path = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
    old_document = world.operator.list_documents("handbook-kb")[0]
    parked = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="propose the 2026 SLA edition",
        bridge=bridge,
    )
    assert parked.decision is not None
    pending_decision = next(
        item for item in world.operator.decisions.list() if item.id == parked.decision
    )
    assert set(pending_decision.option_targets) == {
        "replace",
        "keep-both",
        "archive-old",
    }
    assert all(
        world.operator.resolve(target).authorized_by == parked.decision
        for target in pending_decision.option_targets.values()
    )

    version = world.expert.instances.select("knowledge-base/handbook-kb").decide(
        parked.decision,
        option=option,  # type: ignore[arg-type]
        reason=f"resolve collision with {option}",
    )
    decision = next(
        item for item in world.expert.decisions.list() if item.id == parked.decision
    )
    assert isinstance(decision.application, UploadReceipt)
    assert decision.application.to_manifest == version.id
    assert version.authorized_by == parked.decision
    assert decision.resolution_authorization_decision is not None
    assert decision.resolution_policy_version == "1"
    documents = world.operator.list_documents("handbook-kb")
    assert len(documents) == 2
    stored_old = world.operator.get_document("handbook-kb", old_document.id)
    new_document = next(
        document for document in documents if document.id != old_document.id
    )
    assert "2026 SLA runbook" in new_document.pages[0].text

    if option == "keep-both":
        assert stored_old.active is True
        assert new_document.active is True
        old_hits = search(
            world.operator.instances.select("knowledge-base/handbook-kb"),
            query="waiver service credit 5 EOD",
            index="default",
        )
        new_hits = search(
            world.operator.instances.select("knowledge-base/handbook-kb"),
            query="2026 Goodwill credit 75 USD/seat",
            index="default",
        )
        assert old_hits[0].document_id == old_document.id
        assert new_hits[0].document_id == new_document.id
    else:
        assert stored_old.active is False
        assert new_document.active is True
        served_hits = search(
            world.operator.instances.select("knowledge-base/handbook-kb"),
            query="waiver service credit 5 EOD",
            index="default",
        )
        assert all(hit.document_id != old_document.id for hit in served_hits)


def test_k6_agent_cannot_apply_upload_decision_and_human_then_succeeds(
    prepared_world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    world = prepared_world
    bridge, _process = phoenix
    path = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
    parked = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="propose the 2026 SLA edition",
        bridge=bridge,
    )
    assert parked.decision is not None
    pending_before = world.expert.pending()

    with pytest.raises(AuthorizationRefused, match="actor .*instances.upload.*missing"):
        world.agent.instances.select("knowledge-base/handbook-kb").decide(
            parked.decision,
            option="replace",
            reason="agent attempts handbook replacement",
        )

    assert world.expert.pending() == pending_before
    assert world.operator.list_uploads("handbook-kb")[-1].status == "parked"
    applied = world.expert.instances.select("knowledge-base/handbook-kb").decide(
        parked.decision,
        option="replace",
        reason="expert accepts handbook replacement",
    )
    decision = next(
        item for item in world.expert.decisions.list() if item.id == parked.decision
    )
    assert isinstance(decision.application, UploadReceipt)
    assert decision.application.to_manifest == applied.id
    assert world.expert.pending() == []


@pytest.mark.acceptance
def test_k9_concurrent_upload_resolutions_apply_exactly_once(
    tmp_path: Path, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    data_dir = tmp_path / "physical-upload-concurrency"
    bootstrap = init_gate(data_dir, operator="maya")
    port = _free_port()
    process = _start_physical_gate(data_dir, port)
    sp_world = sp.connect(f"http://127.0.0.1:{port}")
    operator = Gate(sp_world, bootstrap.credential)
    expert_actor = operator.actors.add(
        name="dan", kind="human", role="expert", reason="slice2 expert"
    )
    agent_actor = operator.actors.add(
        name="ingest-bot", kind="agent", role="agent", reason="slice2 ingest agent"
    )
    world = World(
        data_dir=data_dir,
        operator=operator,
        expert=Gate(sp_world, expert_actor.credential),
        agent=Gate(sp_world, agent_actor.credential),
        process=process,
        sp_world=sp_world,
    )
    try:
        _assert_concurrent_upload_resolution(world, phoenix)
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


def _assert_concurrent_upload_resolution(
    world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    bridge, _process = phoenix
    world.operator.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    world.expert.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="handbook-kb",
        using="runbook-ingest",
        reason="birth the runbook knowledge base",
    )
    path = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
    run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=path.read_bytes(),
        meta={"station": "Ops"},
        reason="ingest the current SLA runbook",
        bridge=bridge,
    )
    parked = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="propose the 2026 SLA edition",
        bridge=bridge,
    )
    assert parked.decision is not None
    _assert_concurrent_resolution(world, parked.decision)


def _assert_concurrent_resolution(world: World, decision_id: str) -> None:
    selected = world.expert.instances.select("knowledge-base/handbook-kb")

    # 12 threads, 12 workers, one attempt each: force every attempt to fire
    # the instant all 12 are lined up, instead of hoping the pool happens
    # to dispatch them close enough together. Under machine load an
    # un-barriered pool can let attempts trickle out staggered enough that
    # fewer of them ever truly race the same "replace" transition.
    liftoff = threading.Barrier(12)

    def attempt(index: int) -> Manifest | SpError:
        liftoff.wait(timeout=_GATE_STARTUP_DEADLINE_SECONDS)
        try:
            return selected.decide(
                decision_id,
                option="replace",
                reason=f"concurrent attempt {index}",
            )
        except SpError as error:
            return error

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(attempt, range(12)))

    applied = [outcome for outcome in outcomes if isinstance(outcome, Manifest)]
    refused = [outcome for outcome in outcomes if isinstance(outcome, SpError)]
    assert len(applied) == 1
    assert len(refused) == 11
    stored_decision = next(
        item for item in world.operator.decisions.list() if item.id == decision_id
    )
    assert isinstance(stored_decision.application, UploadReceipt)
    assert stored_decision.application.instance_version == applied[0].id
    assert world.operator.instances.list()[0].current_version == applied[0].id
    assert (
        world.operator.list_uploads("handbook-kb")[-1].applied_version == applied[0].id
    )
    assert (
        world.operator.get_document(
            "handbook-kb", world.operator.list_documents("handbook-kb")[0].id
        ).sha256
        == world.operator.list_uploads("handbook-kb")[-1].sha256
    )


def test_k9_in_process_concurrent_upload_counterpart(
    prepared_world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    world = prepared_world
    bridge, _process = phoenix
    path = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
    parked = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="propose the 2026 SLA edition",
        bridge=bridge,
    )
    assert parked.decision is not None
    _assert_concurrent_resolution(world, parked.decision)


def test_k10_instance_version_resolves_through_decision_to_upload_and_run(
    prepared_world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    world = prepared_world
    bridge, _process = phoenix
    path = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
    parked = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=synthetic_2026_pdf(),
        meta={"station": "Ops"},
        reason="propose the 2026 SLA edition",
        bridge=bridge,
    )
    assert parked.decision is not None
    applied = world.expert.instances.select("knowledge-base/handbook-kb").decide(
        parked.decision,
        option="replace",
        reason="adopt the 2026 SLA edition",
    )

    version = world.operator.resolve(applied.id)
    assert isinstance(version, Manifest)
    decision = next(
        item for item in world.operator.decisions.list() if item.id == parked.decision
    )
    assert isinstance(decision, Decision)
    assert isinstance(decision.proposal, UploadProposal)
    upload = next(
        item
        for item in world.operator.list_uploads("handbook-kb")
        if item.id == decision.proposal.upload
    )
    assert isinstance(upload, Upload)
    assert isinstance(decision.application, UploadReceipt)
    assert decision.application.upload == upload.id
    assert decision.proposal.run.trace_id == upload.trace_id
    assert decision.proposal.run.resolution == upload.resolution


@pytest.mark.acceptance
def test_k8_ingest_trace_is_queryable_by_resolution_and_carries_content_pin(
    world: World, real_phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    bridge, _process = real_phoenix
    world.operator.runnables.register(
        "runbook-ingest", space=runbook_ingest_space, scope=sp.ROOT
    )
    values = {"embedding.dimensions": 521}
    birth = world.expert.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="handbook-kb",
        using="runbook-ingest",
        values=values,
        reason="birth the runbook knowledge base",
    )
    assert isinstance(birth, Manifest)
    path = CORPUS / "Ops/Support Ops - SLA credits and escalation.pdf"
    upload = run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename=path.name,
        content=path.read_bytes(),
        meta={"station": "Ops"},
        values=values,
        reason="ingest one traceable runbook",
        bridge=bridge,
    )

    trace = _wait_for_trace(bridge, upload.resolution, upload.trace_id)
    assert {span.name for span in trace.spans} == {
        "runbook-ingest.run",
        "runbook-ingest.result",
    }
    assert all(
        span.attributes["sp.resolution"] == upload.resolution for span in trace.spans
    )
    assert all(span.attributes["sp.content"] == [birth.id] for span in trace.spans)


def test_k8_ingest_trace_in_memory_counterpart(
    world: World, phoenix: tuple[PhoenixBridge, subprocess.Popen[str]]
) -> None:
    test_k8_ingest_trace_is_queryable_by_resolution_and_carries_content_pin(
        world, phoenix
    )
