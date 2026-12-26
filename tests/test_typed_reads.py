"""T11 contract witnesses — role views (P7), typed addresses (P8), and the
one read primitive (P10).

Everything speaks the public `sp` SDK against the in-process gate, except
the raw-wire assertions that pin the new routes and the pre-filtered
responses. Request recording rides httpx event hooks on the World's one
pooled client — observation only, nothing is mutated.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from hypergraph import Graph, node
from hypster import HP

import sp
from sp import init_gate
from sp.address import InstanceRef, VersionRef, parse_address
from sp.records import (
    KnownPending,
    PromotionProposal,
    RecordFilter,
    Resolution,
    InstanceVersion,
    Template,
    UnknownPending,
)
from sp.local import InProcessGate, InProcessGateServer, bearer_header


@node(output_name="answer")
def echo(question: str, escalation_threshold: int, flag: bool) -> str:
    return f"{question}:{escalation_threshold}:{flag}"


def falsy_space(hp: HP) -> Graph:
    threshold = hp.int(1, name="escalation_threshold", min=0)
    flag = hp.bool(True, name="flag")
    return Graph([echo], name="falsy-demo").bind(
        escalation_threshold=threshold, flag=flag
    )


@dataclass
class ReadsWorld:
    data_dir: Path
    operator: sp.Session
    process: InProcessGate
    sp_world: sp.World
    requests: list[tuple[str, str]]  # (method, path) of every SDK request
    bodies: list[dict]  # JSON bodies of the SDK's POST requests, in order


@pytest.fixture
def world(tmp_path: Path, gate_server: InProcessGateServer) -> ReadsWorld:
    data_dir = tmp_path / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    requests: list[tuple[str, str]] = []
    bodies: list[dict] = []
    prefix = httpx.URL(process.url).path

    def record(request: httpx.Request) -> None:
        requests.append(
            (request.method, request.url.path.removeprefix(prefix))
        )
        if request.method == "POST" and request.content:
            import json

            bodies.append(json.loads(request.content))

    sp_world._client.event_hooks = {"request": [record]}
    operator = sp_world.login(bootstrap.credential)
    operator.runnables.register("falsy-demo", space=falsy_space, scope=sp.ROOT)
    current = ReadsWorld(
        data_dir=data_dir,
        operator=operator,
        process=process,
        sp_world=sp_world,
        requests=requests,
        bodies=bodies,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


# ---------------------------------------------------------------------------
# P7 item 1 (HARD): the falsy-value bug is unrepresentable through .value().
# ---------------------------------------------------------------------------


def test_falsy_chosen_values_read_exactly_through_value(world: ReadsWorld) -> None:
    maya = world.operator
    runnable = maya.runnable("falsy-demo", space=falsy_space)
    configured = runnable.configure(
        values={"escalation_threshold": 0, "flag": False}
    )
    resolution = configured.resolution
    assert isinstance(resolution, Resolution)

    # chosen 0 reads 0 — never the defaulted 1 a `.get(k) or` would produce.
    assert resolution.value("escalation_threshold") == 0
    assert resolution.provenance_of("escalation_threshold") == "chosen"
    # chosen False reads False — never the defaulted True.
    assert resolution.value("flag") is False
    assert resolution.provenance_of("flag") == "chosen"

    defaulted = runnable.configure().resolution
    assert defaulted.value("escalation_threshold") == 1
    assert defaulted.provenance_of("escalation_threshold") == "defaulted"
    assert defaulted.value("flag") is True

    with pytest.raises(KeyError, match="not chosen, not defaulted, not folded"):
        resolution.value("nonexistent")


def test_folded_fields_name_their_exact_layer_version(world: ReadsWorld) -> None:
    maya = world.operator
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon", reason="t11 fold witness"
    )
    layer = maya.layers.create(
        name="beacon-config",
        space="falsy-demo",
        overrides={"escalation_threshold": 0},
        reason="fold a falsy value",
        scope=beacon,
    )
    assert isinstance(layer, InstanceVersion)
    configured = maya.runnable("falsy-demo", space=falsy_space).configure(
        scope=beacon
    )
    resolution = configured.resolution
    # The folded register names the exact layer VERSION, in the one grammar.
    assert (
        resolution.provenance_of("escalation_threshold")
        == "folded:sp://layer/beacon-config@v1"
    )
    # And the folded FALSY value reads exactly.
    assert resolution.value("escalation_threshold") == 0
    assert resolution.folded["escalation_threshold"]["layer"] == layer.address


# ---------------------------------------------------------------------------
# P7 item 2: role views direct from role verbs; off-role reads are LOUD.
# ---------------------------------------------------------------------------


def test_role_verbs_return_role_views_directly(world: ReadsWorld) -> None:
    maya = world.operator
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon", reason="t11 view witness"
    )
    template = maya.scopes.template(scope=beacon, reason="materialize")
    assert isinstance(template, Template)
    assert template.scopes == []

    resolution = maya.runnable("falsy-demo", space=falsy_space).configure().resolution
    # resolve() returns the role-discriminated union, typed by role.
    resolved = maya.resolve(resolution.id)
    assert isinstance(resolved, Resolution)
    # as_role() narrows; it never converts.
    assert resolved.as_resolution() is resolved


def test_off_role_access_raises_naming_the_actual_role(world: ReadsWorld) -> None:
    resolution = (
        world.operator.runnable("falsy-demo", space=falsy_space)
        .configure()
        .resolution
    )
    # A template field off a resolution: the error says "resolution",
    # never a bare KeyError out of the state dict.
    with pytest.raises(AttributeError, match="'resolution' manifest"):
        _ = resolution.layers
    with pytest.raises(TypeError, match="'resolution' manifest, not a scope-template"):
        resolution.as_template()
    with pytest.raises(AttributeError, match="'resolution' manifest"):
        _ = resolution.version  # an instance-version field


# ---------------------------------------------------------------------------
# P7 item 3: pending() projects KnownPending[T] | UnknownPending(raw).
# ---------------------------------------------------------------------------


def _park_promotion(world: ReadsWorld) -> tuple[sp.Session, str]:
    maya = world.operator
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon", reason="t11 pending witness"
    )
    ops = maya.scopes.create(parent=beacon, path="ops", reason="child scope")
    maya.layers.create(
        name="beacon-config",
        space="falsy-demo",
        overrides={"flag": True},
        reason="upper layer",
        scope=beacon,
    )
    maya.layers.create(
        name="ops-config",
        space="falsy-demo",
        overrides={"escalation_threshold": 0},
        reason="lower layer",
        scope=ops,
    )
    decision = maya.layers.promote(
        space="falsy-demo",
        field="escalation_threshold",
        reason="good for the whole workspace",
        scope=ops,
    )
    return maya, decision.id


def test_pending_projects_known_acts_typed(world: ReadsWorld) -> None:
    maya, decision_id = _park_promotion(world)
    items = maya.pending()
    promotion = next(item for item in items if item.decision == decision_id)
    assert isinstance(promotion, KnownPending)
    assert isinstance(promotion.payload, PromotionProposal)
    assert promotion.act == "layers.promote"
    # The typed payload carries the FALSY folded value exactly.
    assert promotion.payload.field == "escalation_threshold"
    assert promotion.payload.value == 0
    assert promotion.payload.upper.instance == "beacon-config"


def test_unknown_act_arrives_raw_never_a_crash(
    world: ReadsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    maya, decision_id = _park_promotion(world)
    # An act outside the registry (a project-authored decision kind, a
    # future act) must arrive as UnknownPending with the raw payload intact.
    import sp.records as records

    monkeypatch.delitem(records.PENDING_PAYLOADS, "layers.promote")
    items = maya.pending()
    promotion = next(item for item in items if item.decision == decision_id)
    assert isinstance(promotion, UnknownPending)
    assert promotion.act == "layers.promote"
    assert promotion.raw["field"] == "escalation_threshold"
    assert promotion.raw["value"] == 0


# ---------------------------------------------------------------------------
# P8: one grammar, .address everywhere, typed refs accepted, wrong-kind
# refusals name both kinds.
# ---------------------------------------------------------------------------


def test_every_record_speaks_the_one_grammar(world: ReadsWorld) -> None:
    maya = world.operator
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon", reason="t11 grammar witness"
    )
    assert beacon.address == beacon.id
    assert parse_address(beacon.address).kind == "scope"

    layer = maya.layers.create(
        name="base-config",
        space="falsy-demo",
        overrides={"flag": True},
        reason="layer",
        scope=beacon,
    )
    assert layer.address == "sp://layer/base-config@v1"
    assert layer.at(1) == VersionRef("layer", "base-config", "v1")
    assert layer.at_tag("prod") == VersionRef("layer", "base-config", "prod")
    assert layer.ref == InstanceRef("layer", "base-config")

    handle = maya.instances.select("sp://layer/base-config")
    assert handle.address == "sp://layer/base-config"
    assert handle.at(1).address == "sp://layer/base-config@v1"

    resolution = maya.runnable("falsy-demo", space=falsy_space).configure().resolution
    assert resolution.address == resolution.id
    assert parse_address(resolution.address).kind == "manifest"


def test_typed_refs_are_accepted_everywhere_addresses_are(
    world: ReadsWorld,
) -> None:
    maya = world.operator
    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon", reason="t11 refs witness"
    )
    # A Scope RECORD is a scope coordinate (records ARE addresses).
    ops = maya.scopes.create(parent=beacon, path="ops", reason="child")
    assert ops.parent_id == beacon.id

    layer = maya.layers.create(
        name="base-config",
        space="falsy-demo",
        overrides={"flag": True},
        reason="layer",
        scope=beacon,
    )
    # select by record, by ref, by version ref, by the one string grammar.
    assert maya.instances.select(layer.ref).pin == layer.id
    assert maya.instances.select(layer.at(1)).pin == layer.id
    assert maya.instances.select("sp://layer/base-config@v1").pin == layer.id

    # A version record rides a tag move directly.
    move = maya.tags.move(layer, "prod", reason="release v1")
    assert move.status == "resolved"
    assert maya.instances.select(layer.at_tag("prod")).pin == layer.id

    # resolve() takes refs too and returns the typed view.
    resolved = maya.resolve(layer.at(1))
    assert isinstance(resolved, InstanceVersion)
    assert resolved.id == layer.id


def test_wrong_kind_ref_refuses_naming_both_kinds(world: ReadsWorld) -> None:
    maya = world.operator
    layer_ref = VersionRef("layer", "base-config", "v1")
    with pytest.raises(TypeError) as refusal:
        maya.scopes.create(parent=layer_ref, path="oops", reason="wrong kind")
    message = str(refusal.value)
    assert "expects a scope" in message
    assert "version ref" in message
    assert "sp://layer/base-config@v1" in message

    beacon = maya.scopes.create(
        parent=sp.ROOT, path="beacon", reason="t11 refusal witness"
    )
    with pytest.raises(TypeError) as refusal:
        maya.instances.select(beacon)
    message = str(refusal.value)
    assert "expects an instance" in message
    assert "Scope" in message


def test_the_grammar_has_exactly_one_assembly_point() -> None:
    """Grep witness: no competing f-string assembly of sp:// forms in src/."""
    src = Path(__file__).resolve().parents[1] / "src"
    offenders = [
        str(path)
        for path in src.rglob("*.py")
        if path.name != "address.py" and 'f"sp://' in path.read_text(encoding="utf-8")
    ]
    assert offenders == [], f"competing address assembly: {offenders}"


# ---------------------------------------------------------------------------
# P10: one read primitive — server-side filters, stable cursor pagination,
# the phone-book route, and the death of the create-flow full scan.
# ---------------------------------------------------------------------------


def test_decisions_list_filters_ride_the_wire(world: ReadsWorld) -> None:
    maya, decision_id = _park_promotion(world)
    move = maya.tags.move(
        maya.layers.create(
            name="other-layer",
            space="falsy-demo",
            overrides={"flag": False},
            reason="unrelated decision noise",
            scope=sp.ROOT,
        ),
        "prod",
        reason="noise: a resolved tags.move decision",
    )
    assert move.status == "resolved"

    world.requests.clear()
    world.bodies.clear()
    pending = maya.decisions.list(act="layers.promote", status="pending")
    # The response is PRE-FILTERED: only the parked promotion arrives.
    assert [item.id for item in pending] == [decision_id]
    assert all(
        item.act == "layers.promote" and item.status == "pending"
        for item in pending
    )
    # The filter rode the request: one POST /query, no full-collection GET,
    # and the wire body carries the exact narrowings.
    assert world.requests == [("POST", "/query")]
    body = world.bodies[0]
    assert body["record"] == "decision"
    assert body["act"] == "layers.promote"
    assert body["status"] == "pending"
    assert body["include_records"] is True

    # Raw-wire counterpart: the same filter, pre-filtered server-side.
    response = httpx.post(
        f"{world.process.url}/query",
        headers=bearer_header(maya),
        json={"record": "decision", "act": "layers.promote", "status": "pending"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert [row["id"] for row in body["records"]] == [decision_id]


def test_scope_filter_binds_server_side_as_the_subtree(world: ReadsWorld) -> None:
    maya, decision_id = _park_promotion(world)
    beacon = next(
        item for item in maya.scopes.list() if item.display_path == "/beacon"
    )
    in_subtree = maya.decisions.list(scope=beacon, status="pending")
    assert [item.id for item in in_subtree] == [decision_id]
    elsewhere = maya.scopes.create(
        parent=sp.ROOT, path="elsewhere", reason="empty subtree"
    )
    assert maya.decisions.list(scope=elsewhere, status="pending") == []


def test_paginated_walk_is_stable_under_concurrent_appends(
    world: ReadsWorld,
) -> None:
    maya = world.operator
    maya.layers.create(
        name="walk-config",
        space="falsy-demo",
        overrides={"escalation_threshold": 0},
        reason="version 1",
        scope=sp.ROOT,
    )
    for index in range(1, 3):
        maya.layers.set(
            space="falsy-demo",
            overrides={"escalation_threshold": index},
            reason=f"version {index + 1}",
            scope=sp.ROOT,
        )
    versions = RecordFilter(record="manifest", role="instance-version")
    page_one = maya.query(versions, limit=2)
    assert len(page_one.records) == 2
    assert page_one.count == 3
    assert page_one.next_cursor is not None

    # A CONCURRENT append lands between the two page reads.
    appended = maya.layers.set(
        space="falsy-demo",
        overrides={"escalation_threshold": 99},
        reason="concurrent append",
        scope=sp.ROOT,
    )
    page_two = maya.query(versions, cursor=page_one.next_cursor, limit=10)

    walked = [row.id for row in page_one.records] + [
        row.id for row in page_two.records
    ]
    # No duplicate…
    assert len(walked) == len(set(walked))
    # …no skip of pre-existing rows…
    all_ids = {row.id for row in maya.query(versions).records}
    assert set(walked) == all_ids
    # …and the new row appears exactly once, where it belongs (after the
    # cursor — it was appended after page one was cut).
    assert appended.id in {row.id for row in page_two.records}
    assert appended.id not in {row.id for row in page_one.records}
    # The cursor is a keyset over (created_at, id) — never an offset.
    last = page_one.records[-1]
    assert all(
        (row.created_at, row.id) > (last.created_at, last.id)
        for row in page_two.records
    )


def test_runnable_lookup_is_one_route_and_create_never_scans(
    world: ReadsWorld,
) -> None:
    maya = world.operator
    # The route exists: GET /runnables/{name}.
    response = httpx.get(
        f"{world.process.url}/runnables/falsy-demo",
        headers=bearer_header(maya),
    )
    assert response.status_code == 200
    assert response.json()["name"] == "falsy-demo"
    missing = httpx.get(
        f"{world.process.url}/runnables/never-registered",
        headers=bearer_header(maya),
    )
    assert missing.status_code == 404

    # The phone-book lookup on the SDK is that one route.
    world.requests.clear()
    handle = maya.runnables["falsy-demo"]
    assert handle.runnable.name == "falsy-demo"
    assert world.requests == [("GET", "/runnables/falsy-demo")]

    # instances.create no longer lists all runnables: the create flow's
    # requests contain NO full-collection GET.
    world.requests.clear()
    created = maya.instances.create(
        kind="product-variant",
        name="walk-through",
        using="falsy-demo",
        reason="wire witness",
        scope=sp.ROOT,
    )
    assert isinstance(created, InstanceVersion)
    assert ("GET", "/runnables") not in world.requests
    assert ("GET", "/runnables/falsy-demo") in world.requests


def test_instances_list_is_query_sugar(world: ReadsWorld) -> None:
    maya = world.operator
    maya.instances.create(
        kind="product-variant",
        name="listed",
        using="falsy-demo",
        reason="list witness",
        scope=sp.ROOT,
    )
    world.requests.clear()
    listed = maya.instances.list(kind="product-variant")
    assert [item.name for item in listed] == ["listed"]
    assert world.requests == [("POST", "/query")]
    assert maya.instances.list(kind="knowledge-base") == []
