"""Studio T2 — gate-seam falsifiers: U10 trace events, U13 tag moves.

U10: the gate serves trace events from a bridge it HOLDS (ADR 0006); two
different recorded runs serve two different event sequences, each exactly
what the bridge recorded. With no bridge configured the seam refuses loudly
— a fabricated or sample event is a defect.

U13: moving the live pointer is a session-actor write through the EXISTING
apply verb; after a move, resolve() through the moved tag returns the new
target. Hammer: two concurrent moves of one tag — exactly one wins, the
loser refuses loudly, resolve() never returns a torn state.
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
from hypergraph import SyncRunner
from hypster import HP
import pytest

from projects.handbook_demo import (
    HandbookSession,
    demo_qa_space,
    kb_retrieval_space,
    load_serving_profile,
    split_serving_profile,
    text_pdf_bytes,
)
import sp
from scripts.handbook_demo_loop import upload as run_upload
from sp.local import bearer_header, mutating_headers, session_credential
from sp.gate import init_gate, login_url
from sp.mint import instantiate_reached_parameters
from sp.records import Manifest
from sp.store import GateStore
from studio.dev.seed import (
    DevChatDoor,
    EvidenceGroundedProvider,
    attach_dev_doors,
    build_app,
)
from tests.conftest import gate_server  # noqa: F401  (session fixture)
from tests.test_slice4 import (  # noqa: F401  (fixture chain)
    World,
    _prepare_handbook_world,
    memory_golden_handbook_world,
    memory_world,
)
from sp.local import InMemoryBridge, InProcessGate, InProcessGateServer

__all__ = ["memory_golden_handbook_world", "memory_world"]

pytestmark = pytest.mark.integration


EXPLORATION_METADATA = {
    "check": "search-index",
    "nested": {"深": [1]},
}


def metadata_exploration_space(hp: HP):
    hp.text("", name="index_name", metadata=EXPLORATION_METADATA)
    hp.text("", name="plain_parameter")
    return demo_qa_space(hp)


@dataclass(frozen=True)
class T2World:
    data_dir: Path
    operator: HandbookSession
    bridge: InMemoryBridge
    process: InProcessGate


@pytest.fixture
def t2_world(
    tmp_path: Path,
    gate_server: InProcessGateServer,  # noqa: F811
) -> T2World:
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    bridge = InMemoryBridge(project_name="studio-t2")
    process = gate_server.mount(data_dir, trace_bridge=bridge)
    # The SAME bridge object serves the gate's /traces seam and rides the
    # sp world: what a configured runtime records is what the seam serves.
    sp_world = sp.connect(process.url, bridge=bridge)
    operator = HandbookSession(sp_world, bootstrap.credential)
    try:
        yield T2World(
            data_dir=data_dir, operator=operator, bridge=bridge, process=process
        )
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


def _bearer(world: T2World) -> dict[str, str]:
    return bearer_header(world.operator)


# ---------------------------------------------------------------------------
# U10 — the trace-events read seam
# ---------------------------------------------------------------------------


def test_traces_refuse_loudly_without_a_bridge(
    tmp_path: Path,
    gate_server: InProcessGateServer,  # noqa: F811
) -> None:
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)  # no bridge, no SP_PHOENIX_URL
    with sp.connect(process.url) as world:
        operator = HandbookSession(world, bootstrap.credential)
    try:
        headers = bearer_header(operator)
        listed = httpx.get(
            f"{process.url}/traces",
            params={"resolution": "sp://manifest/x"},
            headers=headers,
        )
        # 501 = NOT CONFIGURED, the honest gap (review R8); 503 is reserved
        # for a configured bridge that FAILS (an outage → visible error).
        assert listed.status_code == 501
        assert "no trace bridge is configured" in listed.json()["detail"]
        single = httpx.get(f"{process.url}/traces/{'0' * 32}", headers=headers)
        assert single.status_code == 501
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_two_recorded_runs_serve_two_distinct_event_sequences(
    t2_world: T2World,
) -> None:
    world = t2_world
    demo = world.operator.runnables.register(
        "demo-qa", space=demo_qa_space, scope=sp.ROOT
    )
    # Bracketless (T04): any runner runs the instrumented runtime; the
    # engine's own telemetry lands on the bound bridge, tagged per span.
    first = demo.configure()
    SyncRunner().run(first.runtime, {"query": "check the refund amount"})
    second = demo.configure(values={"splitter": "phrases"})
    SyncRunner().run(second.runtime, {"query": "ticket status | outage reports"})
    assert first.resolution.id != second.resolution.id

    trace_ids = {}
    for configured in (first, second):
        resolution = configured.resolution.id
        response = httpx.get(
            f"{world.process.url}/traces",
            params={"resolution": resolution},
            headers=_bearer(world),
        )
        assert response.status_code == 200
        traces = response.json()
        assert len(traces) == 1
        trace_id = traces[0]["trace_id"]
        # Served == recorded: the wire payload is exactly the bridge's trace.
        recorded = world.bridge.trace(trace_id).model_dump(mode="json")
        assert traces[0] == recorded
        single = httpx.get(
            f"{world.process.url}/traces/{trace_id}", headers=_bearer(world)
        )
        assert single.status_code == 200
        assert single.json() == recorded
        assert {span["name"] for span in traces[0]["spans"]} == {
            "demo_qa",
            "split_query",
            "rank_snippets",
        }
        assert all(
            span["attributes"]["sp.resolution"] == resolution
            for span in traces[0]["spans"]
        )
        trace_ids[resolution] = trace_id
    assert trace_ids[first.resolution.id] != trace_ids[second.resolution.id]

    missing = httpx.get(
        f"{world.process.url}/traces/{'f' * 32}", headers=_bearer(world)
    )
    assert missing.status_code == 404

    unauthenticated = httpx.get(
        f"{world.process.url}/traces", params={"resolution": first.resolution}
    )
    assert unauthenticated.status_code == 401


# ---------------------------------------------------------------------------
# U13 — tag moves and the deployment pointer
# ---------------------------------------------------------------------------


def _minted_resolution(world: T2World, *, values: dict | None) -> Manifest:
    """Mint a real resolution through the wire (the run-record verb)."""
    demo = world.operator.runnable("demo-qa", space=demo_qa_space)
    return demo.configure(values=values).resolution


def _propose_move(world: T2World, *, subject: str, target: str) -> str:
    """Park one deployments.set-live transition (the dev world's verb)."""
    store = GateStore(world.data_dir)
    maya = next(actor for actor in store.list_actors() if actor.name == "maya")
    decision = store.propose_deployment_transition(
        maya,
        subject=subject,
        to_manifest=target,
        evidence=[],
        reason=f"move {subject} to {target}",
    )
    return decision.id


def _stamp_idempotency(request: httpx.Request) -> None:
    # P14: the wire tier mints one key per logical call, like the clients do.
    if request.method != "GET" and "idempotency-key" not in request.headers:
        request.headers["Idempotency-Key"] = uuid.uuid4().hex


def _session_client(world: T2World) -> httpx.Client:
    url = login_url(world.data_dir, actor="maya", base_url=world.process.url)
    client = httpx.Client(
        base_url=world.process.url,
        timeout=10.0,
        event_hooks={"request": [_stamp_idempotency]},
    )
    redeemed = client.get(url, follow_redirects=False)
    assert redeemed.status_code == 303
    return client


def test_session_actor_moves_the_tag_and_resolve_follows(t2_world: T2World) -> None:
    world = t2_world
    world.operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    first = _minted_resolution(world, values=None)
    second = _minted_resolution(world, values={"top_k": 3})

    client = _session_client(world)
    try:
        # Flip the deployment live (first move) as the SESSION actor.
        parked = _propose_move(world, subject="t2-prod", target=first.id)
        applied = client.post(
            f"/decisions/{parked}/apply",
            json={"option": "set-live", "reason": "go live"},
        )
        assert applied.status_code == 200, applied.text
        resolved = client.get("/resolve", params={"identifier": "t2-prod"})
        assert resolved.status_code == 200
        assert resolved.json()["id"] == first.id

        # Move the tag: after the move, resolve() returns the NEW target.
        move = _propose_move(world, subject="t2-prod", target=second.id)
        moved = client.post(
            f"/decisions/{move}/apply",
            json={"option": "set-live", "reason": "advance the pointer"},
        )
        assert moved.status_code == 200, moved.text
        after = client.get("/resolve", params={"identifier": "t2-prod"})
        assert after.json()["id"] == second.id
    finally:
        client.close()


def test_concurrent_tag_moves_exactly_one_wins(t2_world: T2World) -> None:
    world = t2_world
    world.operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    base = _minted_resolution(world, values=None)
    left = _minted_resolution(world, values={"top_k": 1})
    right = _minted_resolution(world, values={"top_k": 3})

    first = _propose_move(world, subject="t2-race", target=base.id)
    world.operator.decide(first, option="set-live", reason="baseline")

    # Two pending moves both captured current=base; only one may land.
    move_left = _propose_move(world, subject="t2-race", target=left.id)
    move_right = _propose_move(world, subject="t2-race", target=right.id)

    barrier = threading.Barrier(2)
    results: dict[str, httpx.Response] = {}

    def apply(decision_id: str, label: str) -> None:
        barrier.wait()
        results[label] = httpx.post(
            f"{world.process.url}/decisions/{decision_id}/apply",
            json={"option": "set-live", "reason": f"race {label}"},
            headers=mutating_headers(world.operator),
            timeout=10.0,
        )

    threads = [
        threading.Thread(target=apply, args=(move_left, "left")),
        threading.Thread(target=apply, args=(move_right, "right")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    statuses = sorted(response.status_code for response in results.values())
    assert statuses[0] == 200, {k: v.text for k, v in results.items()}
    assert statuses[1] in (403, 409)
    loser = next(r for r in results.values() if r.status_code != 200)
    assert "stale decision" in loser.text

    # resolve() never returns a torn state: it names exactly the winner.
    winner = next(r for r in results.values() if r.status_code == 200)
    final = httpx.get(
        f"{world.process.url}/resolve",
        params={"identifier": "t2-race"},
        headers=_bearer(world),
    )
    assert final.status_code == 200
    assert final.json()["id"] == winner.json()["id"]
    assert final.json()["id"] in {left.id, right.id}


# ---------------------------------------------------------------------------
# U11 — the dev chat door
# ---------------------------------------------------------------------------


def test_chat_refuses_loudly_without_a_door(
    tmp_path: Path,
    gate_server: InProcessGateServer,  # noqa: F811
) -> None:
    """#22: the 501 gap moved WITH the route — a dev host that wires no chat
    door still answers the Studio honestly, and the core Gate below it never
    knew the word."""
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    # The dev doors attach to the mounted gate app itself — the same seam
    # build_app() uses, which is why the Studio's paths never move.
    attach_dev_doors(
        process.route.app,
        data_dir=data_dir,
        bridge=InMemoryBridge(project_name="studio-t2-no-door"),
        gate_url=process.url,
    )
    with sp.connect(process.url) as world:
        operator = HandbookSession(world, bootstrap.credential)
    try:
        headers = bearer_header(operator)
        posture = httpx.get(f"{process.url}/chat", headers=headers)
        # 501 = NOT CONFIGURED, the honest gap (review R8).
        assert posture.status_code == 501
        assert "no chat door is configured" in posture.json()["detail"]
        for retired in (
            "/evaluations",
            "/evaluations/compare?baseline=a&candidate=b&metric=correctness",
        ):
            gone = httpx.get(f"{process.url}{retired}", headers=headers)
            assert gone.status_code == 404
        # Its explore twin refuses just as honestly: a dev host holding no
        # credential for the acting actor cannot run a Host Command as them,
        # and says so instead of exploring as a service account (#22).
        explored = httpx.get(
            f"{process.url}/explore",
            params={"runnable": "demo-qa", "instance": "knowledge-base/any"},
            headers=headers,
        )
        assert explored.status_code == 403, explored.text
        assert explored.json()["context"]["missing"] == "seed-time credential"
        asked = httpx.post(
            f"{process.url}/chat",
            json={"target": "x", "question": "y"},
            headers={**headers, **mutating_headers(operator)},
        )
        assert asked.status_code == 501
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_graph_door_loopback_failure_is_an_outage_not_an_absent_gap(
    tmp_path: Path,
) -> None:
    """Review R8: when the dev graph door's loopback identity check FAILS,
    the route answers 503 (outage) — never 404/501 (absent). The studio's
    isConfirmedAbsent excludes 503, so the failure stays a visible error."""
    from fastapi.testclient import TestClient

    data_dir = tmp_path / "gate"
    init_gate(data_dir, operator="maya")
    bridge = InMemoryBridge(project_name="studio-t2-r8")
    chat_door = DevChatDoor(
        gate_url="http://127.0.0.1:9/gate",
        data_dir=data_dir,
        credentials={},
        bridge=bridge,
    )
    # The dev doors' identity check loops back to a DEAD address — the
    # dependency is configured but unreachable (an outage), not absent.
    app = build_app(data_dir, bridge, chat_door, gate_url="http://127.0.0.1:9/gate")
    with TestClient(app) as client:
        response = client.get("/gate/graphs")
        assert response.status_code == 503, response.text
        assert response.status_code not in (404, 501), (
            "a failed loopback must not read as an absent door"
        )


def test_chat_door_records_a_run_stamped_with_the_session_actor(
    memory_world: World,  # noqa: F811
    gate_server: InProcessGateServer,  # noqa: F811
) -> None:
    world = memory_world
    # A second KB with DIFFERENT content, and a profile whose only changed
    # value is the KB pin — the U11 falsifier's outcome lever.
    world.expert.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="desk-kb",
        using="runbook-ingest",
        reason="birth the desk knowledge base",
    )
    run_upload(
        world.expert.instances.select("knowledge-base/desk-kb"),
        using="runbook-ingest",
        filename="refund rounds.pdf",
        content=text_pdf_bytes(
            [
                "Refund rounds runbook. Verify customer, invoice, amount, reason, and "
                "approver before every refund round."
            ]
        ),
        meta={"station": "Desk"},
        reason="seed the desk corpus",
        bridge=world.bridge,
    )
    world.expert.instances.create(
        scope=sp.ROOT,
        kind="product-variant",
        name="desk-profile",
        using="handbook-agent",
        values=split_serving_profile(load_serving_profile())[1],
        uses={"kb": world.expert.instances.select("knowledge-base/desk-kb")},
        reason="the same profile with only the KB binding changed",
    )

    # The door's seed-time ledger: the session actor's credential, held in
    # memory exactly as the dev seeder holds its cast's receipts (T03
    # option (a) — no key files, no new server routes).
    door = DevChatDoor(
        gate_url=world.process.url,
        data_dir=world.data_dir,
        credentials={"maya": session_credential(world.operator)},
        bridge=world.bridge,
        provider_factory=EvidenceGroundedProvider,
    )
    process = gate_server.mount(world.data_dir, trace_bridge=world.bridge)
    attach_dev_doors(
        process.route.app,
        data_dir=world.data_dir,
        bridge=world.bridge,
        gate_url=process.url,
        credentials=door.credentials,
        chat_door=door,
    )
    door.gate_url = process.url  # the door speaks to the mounted gate itself
    client = None
    try:
        url = login_url(world.data_dir, actor="maya", base_url=process.url)
        client = httpx.Client(
            base_url=process.url,
            timeout=30.0,
            event_hooks={"request": [_stamp_idempotency]},
        )
        assert client.get(url, follow_redirects=False).status_code == 303

        posture = client.get("/chat")
        assert posture.status_code == 200
        assert posture.json()["runnable"] == "handbook-agent"
        assert "product-variant/desk-profile" in posture.json()["targets"]

        question = "What must be verified before every refund round?"
        first = client.post(
            "/chat",
            json={"target": "product-variant/demo-workspace", "question": question},
        )
        assert first.status_code == 200, first.text
        second = client.post(
            "/chat",
            json={"target": "product-variant/desk-profile", "question": question},
        )
        assert second.status_code == 200, second.text
        run_one, run_two = first.json(), second.json()

        # Falsifier: change the profile's KB pin -> the ANSWER changes.
        assert run_one["answer"] != run_two["answer"]
        assert "refund rounds" in run_two["answer"].lower()

        # The run is RECORDED through the gate, stamped with the session
        # actor's own identity/lineage — not a service account's.
        me = client.get("/session/me").json()
        resolution = client.get(
            "/resolve", params={"identifier": run_one["resolution"]}
        ).json()
        assert resolution["role"] == "resolution"
        assert resolution["principal"] == me["actor"]["id"]

        # The reply mirrors the recorded run's actual output, and the trace
        # feeds U10's events pane.
        trace = client.get(f"/traces/{run_one['trace_id']}").json()
        names = [span["name"] for span in trace["spans"]]
        assert "handbook-agent.run" in names
        result_span = next(
            span for span in trace["spans"] if span["name"] == "handbook-agent.result"
        )
        assert result_span["attributes"]["output.value"] == run_one["answer"]

        # An unservable target refuses honestly, never a fake reply.
        bad = client.post(
            "/chat", json={"target": "product-variant/nope", "question": question}
        )
        assert bad.status_code == 409

        # Review R2's probe, inverted: the allowlist is SERVER-enforced. A
        # prefix-mangled address naming a real profile refuses because it is
        # absent from the door's advertised posture.
        assert "knowledge-base/demo-workspace" not in posture.json()["targets"]
        mangled = client.post(
            "/chat",
            json={"target": "knowledge-base/demo-workspace", "question": question},
        )
        assert mangled.status_code == 409, mangled.text
        assert "not served by this chat door" in mangled.json()["detail"]

        # WHICH knowledge base a profile serves is a content coordinate the
        # profile BINDS, not a knob a chat caller can enter: the attempt to
        # re-pin it through values refuses loudly instead of quietly serving
        # someone else's corpus.
        repinned = client.post(
            "/chat",
            json={
                "target": "product-variant/desk-profile",
                "question": question,
                "values": {"knowledge_base": "handbook-kb"},
            },
        )
        assert repinned.status_code == 409, repinned.text

        # Review R1's probe, inverted: the user's ENTERED values still ride
        # the recorded run, and that run's resolution names the exact KB
        # VERSION its profile binds — the pin is a record, not a label.
        entered = client.post(
            "/chat",
            json={
                "target": "product-variant/desk-profile",
                "question": question,
                "values": {"retrieval_limit": 1},
            },
        )
        assert entered.status_code == 200, entered.text
        entered_run = entered.json()
        recorded = client.get(
            "/resolve", params={"identifier": entered_run["resolution"]}
        ).json()
        assert recorded["state"]["chosen"]["retrieval_limit"] == 1
        assert recorded["state"]["bindings"] == [
            {
                "name": "kb",
                "instance_version": world.expert.instances.select(
                    "knowledge-base/desk-kb"
                ).pin,
                "source": "chosen",
            }
        ]
        assert "refund rounds" in entered_run["answer"].lower()

        # A value the space refuses is refused loudly, never ignored.
        rejected = client.post(
            "/chat",
            json={
                "target": "product-variant/desk-profile",
                "question": question,
                "values": {"model": "made-up-model"},
            },
        )
        assert rejected.status_code == 409, rejected.text
    finally:
        if client is not None:
            client.close()
        process.terminate()
        process.wait(timeout=10)


# ---------------------------------------------------------------------------
# U12 — explore-with-pins (fence extension granted in fix round 1)
# ---------------------------------------------------------------------------


def test_public_explore_preserves_opaque_parameter_metadata(
    memory_world: World,  # noqa: F811
) -> None:
    world = memory_world
    world.operator.runnables.register(
        "metadata-exploration", space=metadata_exploration_space, scope=sp.ROOT
    )

    exploration = world.operator.explore(
        runnable="metadata-exploration",
        instance="knowledge-base/handbook-kb",
    )
    parameters = {parameter.path: parameter for parameter in exploration.parameters}

    assert parameters["index_name"].metadata == EXPLORATION_METADATA
    assert parameters["plain_parameter"].metadata is None


def test_explore_projects_a_space_against_the_content_its_instance_binds(
    memory_world: World,  # noqa: F811
) -> None:
    """Exploring a runnable against an instance describes the space against
    what THAT instance is bound to — so a space whose knowledge base is a
    content coordinate explores its knobs, and the coordinate itself is never
    offered as one."""
    world = memory_world
    _prepare_handbook_world(world)

    exploration = world.operator.explore(
        runnable="handbook-agent", instance="product-variant/demo-workspace"
    )

    paths = [parameter.path for parameter in exploration.parameters]
    assert paths == [
        "model",
        "system_prompt",
        "use_citations",
        "prompt_additions",
        "index",
        "retrieval_limit",
    ]
    assert "kb" not in paths and "knowledge_base" not in paths

    # Track, not freeze: the bound KB advances and the SAME exploration still
    # answers — against the version a run would use today, not the one the
    # profile was born against.
    before = world.expert.instances.select("knowledge-base/handbook-kb").pin
    run_upload(
        world.expert.instances.select("knowledge-base/handbook-kb"),
        using="runbook-ingest",
        filename="explore addendum.pdf",
        content=text_pdf_bytes(["An addendum advances the bound corpus."]),
        meta={"station": "Ops"},
        reason="advance the bound knowledge base",
        bridge=world.bridge,
    )
    after = world.expert.instances.select("knowledge-base/handbook-kb").pin

    assert after != before
    advanced = world.operator.explore(
        runnable="handbook-agent", instance="product-variant/demo-workspace"
    )
    assert [parameter.path for parameter in advanced.parameters] == paths

    # An instance that binds no such content refuses loudly — the SAME
    # TypeError configure() gives for a missing required binding, raised in
    # the Host process now that exploration is a Host Command (#22).
    with pytest.raises(TypeError, match=r"required uses binding 'kb' is missing"):
        world.operator.explore(
            runnable="handbook-agent", instance="knowledge-base/handbook-kb"
        )


def test_the_dev_host_serves_explore_at_the_bundles_path(
    memory_world: World,  # noqa: F811
) -> None:
    """#22: `/gate/explore` still answers — the dev HOST composition serves
    it now, and the payload is byte-for-byte the SDK's own exploration,
    reachable subsets included. The Studio bundle never learns the move; the
    core Gate never instantiates a space."""
    world = memory_world
    world.operator.runnables.ensure(
        "kb-retrieval", space=kb_retrieval_space, scope=sp.ROOT
    )
    attach_dev_doors(
        world.process.route.app,
        data_dir=world.data_dir,
        bridge=world.bridge,
        gate_url=world.process.url,
        credentials={"maya": session_credential(world.operator)},
    )
    headers = bearer_header(world.operator)
    address = "knowledge-base/handbook-kb"

    served = httpx.get(
        f"{world.process.url}/explore",
        params={"runnable": "kb-retrieval", "instance": address},
        headers=headers,
    )
    assert served.status_code == 200, served.text
    expected = world.operator.explore(runnable="kb-retrieval", instance=address)
    assert served.json() == expected.model_dump(mode="json")

    # The reachable subset is the HOST's live knowledge, passed in — one
    # index, so hybrid renders disabled rather than missing.
    strategy = next(p for p in served.json()["parameters"] if p["path"] == "strategy")
    assert strategy["options"] == ["single", "hybrid"]
    assert strategy["reachable"] == ["single"]

    # The Gate route's postures moved with it, unchanged.
    missing = httpx.get(
        f"{world.process.url}/explore",
        params={"runnable": "kb-retrieval", "instance": "knowledge-base/nope"},
        headers=headers,
    )
    assert missing.status_code == 404, missing.text
    malformed = httpx.get(
        f"{world.process.url}/explore",
        params={"runnable": "kb-retrieval", "instance": address, "values": "["},
        headers=headers,
    )
    assert malformed.status_code == 422, malformed.text
    refused = httpx.get(
        f"{world.process.url}/explore",
        params={
            "runnable": "kb-retrieval",
            "instance": address,
            "values": json.dumps({"strategy": "made-up"}),
        },
        headers=headers,
    )
    assert refused.status_code == 404, refused.text
    assert "not in allowed options" in refused.json()["detail"]


def test_branch_flip_derives_exactly_explores_other_set(
    memory_world: World,  # noqa: F811
) -> None:
    """The contract's U12 falsifier: flip the branch value and the dependent
    parameter set becomes exactly explore()'s other set."""
    world = memory_world
    registered = {item.name for item in world.operator.runnables.list()}
    if "demo-qa" not in registered:
        world.operator.runnables.register("demo-qa", space=demo_qa_space, scope=sp.ROOT)
    instance = "knowledge-base/handbook-kb"

    words = world.operator.explore(runnable="demo-qa", instance=instance)
    assert [p.path for p in words.parameters] == [
        "splitter",
        "top_k",
        "word_minimum_score",
    ]
    top_k_words = next(p for p in words.parameters if p.path == "top_k")
    assert (top_k_words.minimum, top_k_words.maximum) == (1, 3)

    phrases = world.operator.explore(
        runnable="demo-qa", instance=instance, values={"splitter": "phrases"}
    )
    # ... the OTHER set, matching a host-side explore of the space exactly.
    expected = instantiate_reached_parameters(
        demo_qa_space, values={"splitter": "phrases"}
    )
    assert [p.path for p in phrases.parameters] == [
        str(event["path"]) for event in expected
    ]
    for parameter, event in zip(phrases.parameters, expected, strict=True):
        assert parameter.kind == str(event["kind"])
        assert parameter.default == event.get("default_value")
        assert parameter.minimum == event.get("minimum")
        assert parameter.maximum == event.get("maximum")
    assert [p.path for p in phrases.parameters] == [
        "splitter",
        "top_k",
        "phrase_minimum_score",
    ]
    top_k_phrases = next(p for p in phrases.parameters if p.path == "top_k")
    assert (top_k_phrases.minimum, top_k_phrases.maximum) == (1, 1)

    # A pinned value outside the declared vocabulary refuses loudly — the
    # space's own refusal, reaching the caller unwrapped (#22).
    with pytest.raises(ValueError) as refused:
        world.operator.explore(
            runnable="demo-qa", instance=instance, values={"splitter": "nope"}
        )
    assert "not in allowed options" in str(refused.value)
