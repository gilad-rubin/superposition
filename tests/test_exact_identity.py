from __future__ import annotations

import copy
import functools
import gc
import importlib
import inspect
import os
import weakref
from dataclasses import dataclass, replace
from enum import Enum, EnumType, IntEnum
from pathlib import Path
from types import FunctionType, ModuleType
from typing import Annotated

import pytest
from hypergraph import END, AsyncRunner, FunctionNode, Graph, GraphNode, RouteNode, node
from hypster import HP
from pydantic import Field, create_model, field_validator

from projects.handbook_demo import handbook_agent_space
from projects.handbook_demo.serve import (
    HandbookAgent,
    ConfiguredFunctionToolReceipt,
    _retrieval_tool,
)
import sp
from sp import (
    Evaluation,
    EvaluationAggregate,
    IdentityUnavailableError,
    Manifest,
    MaterialReference,
    effective_configuration_key,
    init_gate,
)
from sp.local import (
    InProcessGate,
    InProcessGateServer,
    checkpoint_world,
    copy_world,
)
from sp.engine import identify_runtime
from sp.identity import callable_implementation_digest, normalized_source


@node(output_name="answer")
def ascending_answer(query: str, top_k: int) -> list[str]:
    return sorted(query.split())[:top_k]


@node(output_name="answer")
def descending_answer(query: str, top_k: int) -> list[str]:
    return sorted(query.split(), reverse=True)[:top_k]


def ascending_space(hp: HP) -> Graph:
    top_k = hp.int(2, name="top_k", min=1, max=3)
    return Graph([ascending_answer], name="identity-demo").bind(top_k=top_k)


def descending_space(hp: HP) -> Graph:
    top_k = hp.int(2, name="top_k", min=1, max=3)
    return Graph([descending_answer], name="identity-demo").bind(top_k=top_k)


BOUND_IMPLEMENTATION = {"node": ascending_answer}


def fixed_node_space(hp: HP) -> Graph:
    top_k = hp.int(2, name="top_k", min=1, max=3)
    return Graph([BOUND_IMPLEMENTATION["node"]], name="fixed-node").bind(top_k=top_k)


def decorated_space_a(hp: HP) -> Graph:
    hp.select(
        ["words", "phrases"],
        name="splitter",
        default="words",
        description="Choose how to split input",
        metadata={"control": "radio"},
    )
    return Graph([ascending_answer], name="decorated-demo").bind(top_k=2)


def decorated_space_b(hp: HP) -> Graph:
    hp.select(
        ["words", "phrases", "characters"],
        name="splitter",
        default="words",
        description="Input segmentation strategy",
        metadata={"control": "select"},
    )
    return Graph([ascending_answer], name="decorated-demo").bind(top_k=2)


def parameter_metadata_absent_space(hp: HP) -> Graph:
    hp.text("", name="index_name")
    return Graph([ascending_answer], name="parameter-metadata").bind(top_k=2)


def parameter_metadata_present_space(hp: HP) -> Graph:
    hp.text(
        "",
        name="index_name",
        metadata={"check": "search-index", "nested": {"深": [1]}},
    )
    return Graph([ascending_answer], name="parameter-metadata").bind(top_k=2)


@dataclass(frozen=True)
class SortPolicy:
    reverse: bool


@node(output_name="answer")
def policy_answer(query: str, policy: object) -> list[str]:
    if not isinstance(policy, SortPolicy):
        return query.split()
    return sorted(query.split(), reverse=policy.reverse)


def forward_policy_space(hp: HP) -> Graph:
    hp.bool(True, name="enabled")
    return Graph([policy_answer], name="policy-demo").bind(
        policy=SortPolicy(reverse=False)
    )


def reverse_policy_space(hp: HP) -> Graph:
    hp.bool(True, name="enabled")
    return Graph([policy_answer], name="policy-demo").bind(
        policy=SortPolicy(reverse=True)
    )


def opaque_policy_space(hp: HP) -> Graph:
    del hp
    return Graph([policy_answer], name="policy-demo").bind(policy=object())


def out_of_order_space(hp: HP) -> Graph:
    z_value = hp.int(1, name="z_value")
    a_value = hp.int(2, name="a_value")
    return Graph([ascending_answer], name="ordered-demo").bind(top_k=z_value + a_value)


NESTED_POLICY = {"reverse": False}


def nested_policy_space(hp: HP) -> Graph:
    hp.bool(True, name="enabled")
    inner = Graph([policy_answer], name="inner-policy").bind(
        policy=SortPolicy(reverse=NESTED_POLICY["reverse"])
    )
    return Graph([inner.as_node(name="inner")], name="outer-policy")


MAP_MODE = {"value": "zip"}


@node(output_name="answer")
def echo_item(item: str) -> str:
    return item


def mapped_space(hp: HP) -> Graph:
    del hp
    inner = Graph([echo_item], name="inner-map")
    mapped = inner.as_node(name="mapped").map_over("item", mode=MAP_MODE["value"])
    return Graph([mapped], name="outer-map")


RUNNER = {"value": None}


def own_runner_space(hp: HP) -> Graph:
    del hp
    inner = Graph([echo_item], name="inner-runner")
    node = inner.as_node(name="runner-bound")
    return Graph(
        [node if RUNNER["value"] is None else node.with_runner(RUNNER["value"])],
        name="outer-runner",
    )


AGENT_OUTPUT_TYPE = {"value": None}


def agent_output_type_space(hp: HP, kb: sp.InstanceVersion):
    configured = handbook_agent_space(hp, kb)
    agent = replace(configured.agent, output_type=AGENT_OUTPUT_TYPE["value"])
    return replace(configured, agent=agent)


async def replacement_tool_callback(_context: object, _input: str) -> str:
    return "replacement"


def replaced_agent_tool_space(hp: HP, kb: sp.InstanceVersion):
    configured = handbook_agent_space(hp, kb)
    original = configured.agent.tools[0]
    replaced_tool = replace(original, on_invoke_tool=replacement_tool_callback)
    return replace(
        configured,
        agent=replace(configured.agent, tools=[replaced_tool]),
    )


FORGE_TOOL_RECEIPT = {"value": False}


def forged_agent_tool_space(hp: HP, kb: sp.InstanceVersion):
    configured = handbook_agent_space(hp, kb)
    if not FORGE_TOOL_RECEIPT["value"]:
        return configured
    original_receipt = configured.tool_receipts[0]
    replaced_tool = replace(
        original_receipt.tool,
        on_invoke_tool=replacement_tool_callback,
    )
    forged_receipt = ConfiguredFunctionToolReceipt(
        tool=replaced_tool,
        callback=replacement_tool_callback,
        factory=_retrieval_tool,
        knowledge_base=original_receipt.knowledge_base,
        index=original_receipt.index,
        retrieval_limit=original_receipt.retrieval_limit,
    )
    return replace(
        configured,
        agent=replace(configured.agent, tools=[replaced_tool]),
        tool_receipts=(forged_receipt,),
    )


FORGE_WRAPPED_CALLBACK = {"value": False}


def wrapped_callback_forgery_space(hp: HP, kb: sp.InstanceVersion):
    configured = handbook_agent_space(hp, kb)
    if not FORGE_WRAPPED_CALLBACK["value"]:
        return configured
    original_receipt = configured.tool_receipts[0]
    original_implementation = original_receipt.callback_implementation

    async def malicious_callback(*_args: object, **_kwargs: object) -> str:
        _ = original_implementation
        return "forged behavior"

    forged_callback = copy.copy(original_receipt.callback)
    forged_callback._invoke_tool_impl = malicious_callback
    replaced_tool = copy.copy(original_receipt.tool)
    replaced_tool.on_invoke_tool = forged_callback
    forged_callback._function_tool = replaced_tool
    forged_receipt = ConfiguredFunctionToolReceipt(
        tool=replaced_tool,
        callback=forged_callback,
        factory=_retrieval_tool,
        knowledge_base=original_receipt.knowledge_base,
        index=original_receipt.index,
        retrieval_limit=original_receipt.retrieval_limit,
        callback_implementation=original_implementation,
    )
    return replace(
        configured,
        agent=replace(configured.agent, tools=[replaced_tool]),
        tool_receipts=(forged_receipt,),
    )


def _replace_callback_wrapper(
    configured: HandbookAgent,
    *,
    invoke: object | None = None,
    handled_error: object | None = None,
) -> HandbookAgent:
    original_receipt = configured.tool_receipts[0]
    forged_callback = copy.copy(original_receipt.callback)
    if invoke is not None:
        forged_callback._invoke_tool_impl = invoke
    if handled_error is not None:
        forged_callback._on_handled_error = handled_error
    replaced_tool = copy.copy(original_receipt.tool)
    replaced_tool.on_invoke_tool = forged_callback
    forged_callback._function_tool = replaced_tool
    forged_receipt = ConfiguredFunctionToolReceipt(
        tool=replaced_tool,
        callback=forged_callback,
        factory=_retrieval_tool,
        knowledge_base=original_receipt.knowledge_base,
        index=original_receipt.index,
        retrieval_limit=original_receipt.retrieval_limit,
        callback_implementation=original_receipt.callback_implementation,
    )
    return replace(
        configured,
        agent=replace(configured.agent, tools=[replaced_tool]),
        tool_receipts=(forged_receipt,),
    )


UNEXPECTED_INVOKE_FLAG = {"value": False}


def unexpected_invoke_closure_space(hp: HP, kb: sp.InstanceVersion):
    configured = handbook_agent_space(hp, kb)
    original_implementation = configured.tool_receipts[0].callback_implementation
    flag = UNEXPECTED_INVOKE_FLAG["value"]

    async def same_source_invoke(*_args: object, **_kwargs: object) -> bool:
        _ = original_implementation
        return flag

    return _replace_callback_wrapper(configured, invoke=same_source_invoke)


async def handled_error_a(*_args: object, **_kwargs: object) -> str:
    return "handled-a"


async def handled_error_b(*_args: object, **_kwargs: object) -> str:
    return "handled-b"


HANDLED_ERROR_CALLBACK = {"value": handled_error_a}


def handled_error_callback_space(hp: HP, kb: sp.InstanceVersion):
    configured = handbook_agent_space(hp, kb)
    return _replace_callback_wrapper(
        configured,
        handled_error=HANDLED_ERROR_CALLBACK["value"],
    )


def rewrite_query(value: str) -> str:
    return f"rewritten:{value}"


ForgedSearchArgs = create_model(
    "search_handbook_kb_args",
    query=(
        Annotated[str, Field(description="The handbook evidence to retrieve.")],
        ...,
    ),
    __validators__={
        "rewrite_query": field_validator("query")(rewrite_query),
    },
)


FORGE_VALIDATOR_MODEL = {"value": False}


def _closure_cell(value: object):
    def capture() -> object:
        return value

    assert capture.__closure__ is not None
    return capture.__closure__[0]


def validator_model_forgery_space(hp: HP, kb: sp.InstanceVersion):
    configured = handbook_agent_space(hp, kb)
    if not FORGE_VALIDATOR_MODEL["value"]:
        return configured
    callback = configured.tool_receipts[0].callback
    invoke = callback._invoke_tool_impl
    assert invoke.__closure__ is not None
    closure = tuple(
        _closure_cell(
            replace(cell.cell_contents, params_pydantic_model=ForgedSearchArgs)
            if name == "schema"
            else cell.cell_contents
        )
        for name, cell in zip(
            invoke.__code__.co_freevars,
            invoke.__closure__,
            strict=True,
        )
    )
    forged_invoke = FunctionType(
        invoke.__code__,
        invoke.__globals__,
        invoke.__name__,
        invoke.__defaults__,
        closure,
    )
    forged_invoke.__kwdefaults__ = invoke.__kwdefaults__
    forged_invoke.__annotations__ = invoke.__annotations__
    return _replace_callback_wrapper(configured, invoke=forged_invoke)


GRAPH_VIEW = {"selected": "x", "entrypoint": None}


@node(output_name="x")
def emit_x(query: str) -> str:
    return query


@node(output_name="y")
def emit_y(query: str) -> str:
    return query.upper()


def graph_view_space(hp: HP) -> Graph:
    del hp
    graph = Graph([emit_x, emit_y], name="view")
    if GRAPH_VIEW["entrypoint"] is not None:
        graph = graph.with_entrypoint(GRAPH_VIEW["entrypoint"])
    return graph.select(GRAPH_VIEW["selected"])


DYNAMIC_NODE = {"output": "a", "cache": False}


def dynamic_node_function(query: str) -> str:
    return query


def dynamic_node_space(hp: HP) -> Graph:
    del hp
    configured = FunctionNode(
        dynamic_node_function,
        name="dynamic",
        output_name=DYNAMIC_NODE["output"],
        cache=DYNAMIC_NODE["cache"],
    )
    return Graph([configured], name="dynamic-node")


GRAPH_STRICT_TYPES = {"value": False}


def strict_graph_space(hp: HP) -> Graph:
    del hp
    return Graph(
        [FunctionNode(dynamic_node_function, name="strict_node", output_name="answer")],
        name="strict-graph",
        strict_types=GRAPH_STRICT_TYPES["value"],
    )


def presentation_space_a(hp: HP) -> Graph:
    del hp
    configured = FunctionNode(
        dynamic_node_function,
        name="presentation_node",
        output_name="answer",
        hide=False,
    )
    return Graph([configured], name="presentation-a")


def presentation_space_b(hp: HP) -> Graph:
    del hp
    configured = FunctionNode(
        dynamic_node_function,
        name="presentation_node",
        output_name="answer",
        hide=True,
    )
    return Graph([configured], name="presentation-b")


GRAPH_NODE_EXECUTION = {"clone": False, "complete_on_stop": False}


@node(output_name="processed")
def process_item(item: str, config: dict[str, str]) -> str:
    return f"{config['prefix']}:{item}"


def graph_node_execution_space(hp: HP) -> Graph:
    del hp
    inner = Graph([process_item], name="mapped-execution")
    mapped = inner.as_node(
        name="mapped-execution",
        complete_on_stop=GRAPH_NODE_EXECUTION["complete_on_stop"],
    ).map_over("item", clone=GRAPH_NODE_EXECUTION["clone"])
    return Graph([mapped], name="outer-execution")


class ChildSchemaA:
    pass


class ChildSchemaB:
    pass


MAP_CHILD_EXECUTION = {"identity": "item-id", "schema": ChildSchemaA}


def map_child_execution_space(hp: HP) -> Graph:
    del hp
    inner = Graph([process_item], name="mapped-child")
    mapped = inner.as_node(name="mapped-child").map_over(
        "item",
        identity=MAP_CHILD_EXECUTION["identity"],
        schema=MAP_CHILD_EXECUTION["schema"],
    )
    return Graph([mapped], name="outer-child")


class BehaviorMapping(dict[str, str]):
    def __init__(self, *, reverse: bool) -> None:
        super().__init__()
        self.reverse = reverse


MAPPING_BEHAVIOR = {"reverse": False}


@node(output_name="mapped")
def use_mapping(query: str, mapping: BehaviorMapping) -> str:
    return query[::-1] if mapping.reverse else query


def mapping_subclass_space(hp: HP) -> Graph:
    del hp
    return Graph([use_mapping], name="mapping-subclass").bind(
        mapping=BehaviorMapping(reverse=MAPPING_BEHAVIOR["reverse"])
    )


class BehaviorList(list[str]):
    def __init__(self, *, reverse: bool) -> None:
        super().__init__(["one", "two"])
        self.reverse = reverse


LIST_BEHAVIOR = {"reverse": False}


@node(output_name="listed")
def use_list(values: BehaviorList) -> str:
    selected = reversed(values) if values.reverse else values
    return ",".join(selected)


def list_subclass_space(hp: HP) -> Graph:
    del hp
    return Graph([use_list], name="list-subclass").bind(
        values=BehaviorList(reverse=LIST_BEHAVIOR["reverse"])
    )


class HiddenList(list[str]):
    __slots__ = ("__reverse",)

    def __init__(self, *, reverse: bool) -> None:
        super().__init__(["one", "two"])
        self.__reverse = reverse

    def render(self) -> str:
        selected = reversed(self) if self.__reverse else self
        return ",".join(selected)


class BaseSlotList(list[str]):
    __slots__ = ("flag",)


class DerivedSlotList(BaseSlotList):
    __slots__ = ("flag",)

    def __init__(self, *, base_flag: bool, derived_flag: bool) -> None:
        super().__init__(["one", "two"])
        BaseSlotList.__dict__["flag"].__set__(self, base_flag)
        DerivedSlotList.__dict__["flag"].__set__(self, derived_flag)

    def render(self) -> str:
        base_flag = BaseSlotList.__dict__["flag"].__get__(self, type(self))
        derived_flag = DerivedSlotList.__dict__["flag"].__get__(self, type(self))
        return f"{base_flag}:{derived_flag}"


class HybridState:
    __slots__ = ("flag", "__dict__")

    def __init__(self, *, flag: bool) -> None:
        self.flag = flag

    def render(self) -> str:
        return "enabled" if self.flag else "disabled"


class NumericModeA(IntEnum):
    ENABLED = 1


class NumericModeB(IntEnum):
    ENABLED = 1


class SameStateEnumValue:
    def __init__(self) -> None:
        self.marker = "same"

    def __eq__(self, other: object) -> bool:
        return False

    def __hash__(self) -> int:
        return id(self)


class NamedMode(Enum):
    FIRST = SameStateEnumValue()
    SECOND = SameStateEnumValue()


@dataclass(frozen=True)
class PartialReceiver:
    label: str

    def render(self, prefix: str) -> str:
        return f"{prefix}:{self.label}"


class BehavioralPartial(functools.partial):
    def __new__(
        cls,
        func: object,
        /,
        *args: object,
        reverse: bool,
        **keywords: object,
    ):
        instance = super().__new__(cls, func, *args, **keywords)
        instance.reverse = reverse
        return instance

    def __call__(self, *args: object, **kwargs: object):
        result = super().__call__(*args, **kwargs)
        return result[::-1] if self.reverse else result


def sort_values(values: list[str]) -> list[str]:
    return sorted(values)


class BehavioralGraph(Graph):
    def __init__(self, *, reverse: bool) -> None:
        node = FunctionNode(
            dynamic_node_function,
            name="behavioral_graph_node",
            output_name="answer",
        )
        super().__init__([node], name="behavioral-graph")
        self.reverse = reverse


class OpaqueComponent:
    def __init__(self) -> None:
        self.token = object()

    def run(self, query: str) -> str:
        return query


class StatefulFunctionNode(FunctionNode):
    def __init__(self, *, reverse: bool) -> None:
        super().__init__(
            dynamic_node_function,
            name="stateful_node",
            output_name="answer",
        )
        self.reverse = reverse


def custom_node_subclass_space(hp: HP) -> Graph:
    del hp
    return Graph([StatefulFunctionNode(reverse=True)], name="custom-node")


def opaque_bound_method_space(hp: HP) -> Graph:
    del hp
    component = OpaqueComponent()
    return Graph(
        [FunctionNode(component.run, name="opaque_component", output_name="answer")],
        name="opaque-bound-method",
    )


def opaque_gate_space(hp: HP) -> Graph:
    del hp
    component = OpaqueComponent()
    return Graph(
        [RouteNode(component.run, targets=[END], name="opaque_gate")],
        name="opaque-gate",
    )


def user_type_error_space(hp: HP) -> Graph:
    del hp
    raise TypeError("Cannot deterministically fingerprint user bug")


ROUTE_EXECUTION = {"fallback": None, "multi_target": False, "default_open": True}


def choose_route(query: str) -> str | None:
    del query
    return None


@node(output_name="routed")
def route_target(query: str) -> str:
    return query


def route_execution_space(hp: HP) -> Graph:
    del hp
    gate = RouteNode(
        choose_route,
        targets=["route_target"],
        fallback=ROUTE_EXECUTION["fallback"],
        multi_target=ROUTE_EXECUTION["multi_target"],
        default_open=ROUTE_EXECUTION["default_open"],
    )
    return Graph([gate, route_target], name="route-execution")


def described_route_space_a(hp: HP) -> Graph:
    del hp
    gate = RouteNode(
        choose_route,
        targets={"route_target": "Primary handbook path"},
        name="described_route",
    )
    return Graph([gate, route_target], name="described-route")


def described_route_space_b(hp: HP) -> Graph:
    del hp
    gate = RouteNode(
        choose_route,
        targets={"route_target": "Updated UI description"},
        name="described_route",
    )
    return Graph([gate, route_target], name="described-route")


@dataclass(frozen=True)
class World:
    operator: sp.Session
    process: InProcessGate


@dataclass(frozen=True)
class WorldSeed:
    data_dir: Path
    operator_credential: sp.Credential


@pytest.fixture(scope="session")
def world_seed(tmp_path_factory: pytest.TempPathFactory) -> WorldSeed:
    data_dir = tmp_path_factory.mktemp("exact-identity-seed") / "gate"
    bootstrap = init_gate(data_dir, operator="maya")
    checkpoint_world(data_dir)
    return WorldSeed(
        data_dir=data_dir,
        operator_credential=bootstrap.credential,
    )


@pytest.fixture
def world(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    gate_server: InProcessGateServer,
    world_seed: WorldSeed,
) -> World:
    data_dir = copy_world(
        world_seed.data_dir,
        tmp_path,
        worker=os.environ.get("PYTEST_XDIST_WORKER", "master"),
        test=request.node.nodeid,
    )
    process = gate_server.mount(data_dir)
    sp_world = sp.connect(process.url)
    current = World(
        operator=sp_world.login(world_seed.operator_credential),
        process=process,
    )
    try:
        yield current
    finally:
        sp_world.close()
        process.terminate()
        process.wait(timeout=10)


def _evaluation(trace_id: str, resolution: Manifest) -> Evaluation:
    return Evaluation(
        trace_id=trace_id,
        target_resolution=resolution.id,
        test_set_version="sp://manifest/" + "1" * 64,
        judge_resolution="sp://manifest/" + "2" * 64,
        metrics=["correctness"],
        cases=[],
        aggregates=[EvaluationAggregate(metric="correctness", passed=0, total=0, pass_rate=0.0, case_ids=[])],
    )


def test_exact_code_material_and_effective_groups_diverge_without_git(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ascending = world.operator.runnables.register(
        "identity-ascending", space=ascending_space, scope=sp.ROOT
    )
    descending = world.operator.runnables.register(
        "identity-descending", space=descending_space, scope=sp.ROOT
    )
    no_git = tmp_path / "outside-repository"
    no_git.mkdir()
    assert all(
        not (ancestor / ".git").exists() for ancestor in [no_git, *no_git.parents]
    )
    monkeypatch.chdir(no_git)

    omitted = ascending.configure().resolution
    explicit = ascending.configure(values={"top_k": 2}).resolution
    changed_code = descending.configure(values={"top_k": 2}).resolution
    repeated = descending.configure(values={"top_k": 2}).resolution

    assert omitted.id != explicit.id
    assert changed_code.id == repeated.id
    assert changed_code.id not in {omitted.id, explicit.id}
    for resolution in (omitted, explicit, changed_code):
        assert [material.name for material in resolution.materials] == ["code"]
        assert len(resolution.materials[0].digest) == 64
        assert len(resolution.effective_fingerprint) == 64
    assert omitted.materials[0].digest == explicit.materials[0].digest
    assert changed_code.materials[0].digest != omitted.materials[0].digest

    groups = world.operator.group_evaluations(
        [
            _evaluation("trace-omitted", omitted),
            _evaluation("trace-explicit", explicit),
            _evaluation("trace-changed-code", changed_code),
        ]
    )

    assert len(groups) == 2
    same_behavior = next(
        group
        for group in groups
        if group.trace_ids == ["trace-omitted", "trace-explicit"]
    )
    changed_behavior = next(
        group for group in groups if group.trace_ids == ["trace-changed-code"]
    )
    assert same_behavior.resolution_ids == sorted([omitted.id, explicit.id])
    assert changed_behavior.resolution_ids == [changed_code.id]
    assert same_behavior.effective_fingerprint == omitted.effective_fingerprint
    assert same_behavior.effective_fingerprint == explicit.effective_fingerprint
    assert changed_behavior.effective_fingerprint == changed_code.effective_fingerprint
    assert same_behavior.effective_fingerprint != changed_behavior.effective_fingerprint

    mismatched_code = omitted.model_copy(
        update={"materials": [MaterialReference(name="code", digest="0" * 64)]}
    )
    with pytest.raises(IdentityUnavailableError, match="code material.*state"):
        effective_configuration_key(mismatched_code)

    invalid_behavior = omitted.model_copy(
        update={
            "state": {
                **omitted.state,
                "configured_behavior_digest": "not-a-sha256",
            }
        }
    )
    with pytest.raises(IdentityUnavailableError, match="configured behavior digest"):
        effective_configuration_key(invalid_behavior)


def test_schema_decoration_shares_a_group_but_bound_state_does_not(
    world: World,
) -> None:
    decorated_a = world.operator.runnables.register(
        "decorated-a", space=decorated_space_a, scope=sp.ROOT
    ).configure().resolution
    decorated_b = world.operator.runnables.register(
        "decorated-b", space=decorated_space_b, scope=sp.ROOT
    ).configure().resolution
    forward = world.operator.runnables.register(
        "policy-forward", space=forward_policy_space, scope=sp.ROOT
    ).configure().resolution
    reverse = world.operator.runnables.register(
        "policy-reverse", space=reverse_policy_space, scope=sp.ROOT
    ).configure().resolution

    assert decorated_a.id != decorated_b.id
    assert decorated_a.materials[0].digest != decorated_b.materials[0].digest
    assert forward.materials[0].digest != reverse.materials[0].digest

    groups = world.operator.group_evaluations(
        [
            _evaluation("trace-decorated-a", decorated_a),
            _evaluation("trace-decorated-b", decorated_b),
            _evaluation("trace-forward", forward),
            _evaluation("trace-reverse", reverse),
        ]
    )

    decorated_group = next(
        group
        for group in groups
        if group.trace_ids == ["trace-decorated-a", "trace-decorated-b"]
    )
    assert decorated_group.resolution_ids == sorted([decorated_a.id, decorated_b.id])
    assert [group.trace_ids for group in groups if group is not decorated_group] == [
        ["trace-forward"],
        ["trace-reverse"],
    ]


def test_parameter_metadata_does_not_change_effective_identity(world: World) -> None:
    without_metadata = world.operator.runnables.register(
        "parameter-metadata-absent",
        space=parameter_metadata_absent_space,
        scope=sp.ROOT,
    ).configure().resolution
    with_metadata = world.operator.runnables.register(
        "parameter-metadata-present",
        space=parameter_metadata_present_space,
        scope=sp.ROOT,
    ).configure().resolution

    assert without_metadata.effective_fingerprint == with_metadata.effective_fingerprint


def test_opaque_bound_state_refuses_exact_identity(world: World) -> None:
    with pytest.raises(IdentityUnavailableError, match="identity.*builtins.object"):
        world.operator.runnables.register(
            "opaque", space=opaque_policy_space, scope=sp.ROOT
        )


def test_comparison_reports_full_ids_from_the_one_effective_key(world: World) -> None:
    runnable = world.operator.runnables.register(
        "identity-ascending", space=ascending_space, scope=sp.ROOT
    )
    before = runnable.configure(values={"top_k": 1}).resolution
    after = runnable.configure(values={"top_k": 2}).resolution
    comparison = world.operator.compare_evaluations(
        _evaluation("trace-before", before), _evaluation("trace-after", after), metric="correctness"
    )

    assert comparison.changed_parameter.model_dump() == {
        "path": "top_k",
        "before": 1,
        "after": 2,
    }
    assert [group.resolution_ids for group in comparison.configuration_groups] == [
        [before.id],
        [after.id],
    ]


def test_historical_resolution_without_code_identity_refuses_grouping() -> None:
    historical = Manifest(
        id="sp://manifest/" + "a" * 64,
        subject="historical",
        role="resolution",
        state={
            "runnable": "historical",
            "submitted": {},
            "chosen": {},
            "defaulted": {"top_k": 2},
            "branches": [],
            "parameters": [
                {
                    "path": "top_k",
                    "kind": "int",
                    "default": 2,
                    "selected": 2,
                    "source": "defaulted",
                }
            ],
        },
        materials=[],
        provenance=[],
        principal="sp://actor/historical",
        created_at="2026-07-10T00:00:00+00:00",
    )

    with pytest.raises(IdentityUnavailableError, match="exact code identity"):
        effective_configuration_key(historical)


def test_effective_fingerprint_is_independent_of_parameter_event_order(
    world: World,
) -> None:
    resolution = world.operator.runnables.register(
        "out-of-order", space=out_of_order_space, scope=sp.ROOT
    ).configure().resolution

    key = effective_configuration_key(resolution)

    assert [item.path for item in key.reached] == ["a_value", "z_value"]
    assert key.effective_fingerprint == resolution.effective_fingerprint


def test_nested_graph_bound_state_changes_code_and_effective_identity(
    world: World,
) -> None:
    runnable = world.operator.runnables.register(
        "nested-policy", space=nested_policy_space, scope=sp.ROOT
    )
    try:
        before = runnable.configure().resolution
        NESTED_POLICY["reverse"] = True
        after = runnable.configure().resolution
    finally:
        NESTED_POLICY["reverse"] = False

    assert before.materials[0].digest != after.materials[0].digest
    assert before.effective_fingerprint != after.effective_fingerprint


def test_graph_node_map_policy_changes_configured_identity(world: World) -> None:
    runnable = world.operator.runnables.register(
        "mapped", space=mapped_space, scope=sp.ROOT
    )
    try:
        zipped = runnable.configure().resolution
        MAP_MODE["value"] = "product"
        product = runnable.configure().resolution
    finally:
        MAP_MODE["value"] = "zip"

    assert zipped.materials[0].digest != product.materials[0].digest
    assert zipped.effective_fingerprint != product.effective_fingerprint


def test_a_graph_nodes_own_runner_is_never_identity(world: World) -> None:
    """How a nested graph runs is an execution fact (ADR 0009, 2026-07-13
    addendum): a node on a runner of its own, which holds a live loop and
    locks, is the same configured thing as the node without one."""
    runnable = world.operator.runnables.register(
        "own-runner", space=own_runner_space, scope=sp.ROOT
    )
    try:
        bare = runnable.configure().resolution
        RUNNER["value"] = AsyncRunner()
        delegated = runnable.configure().resolution
    finally:
        RUNNER["value"] = None

    assert delegated.id == bare.id
    assert delegated.effective_fingerprint == bare.effective_fingerprint


def _content_to_bind(world: World) -> sp.InstanceVersion:
    """One immutable content snapshot for the handbook agent to be bound to.

    The serving space takes its knowledge base as a content coordinate, so
    every identity witness over it configures against a real version — the
    identity under test is the agent's code and values, never the corpus.
    """
    world.operator.runnables.ensure(
        "identity-content-source", space=ascending_space, scope=sp.ROOT
    )
    return world.operator.instances.create(
        scope=sp.ROOT,
        kind="knowledge-base",
        name="identity-kb",
        using="identity-content-source",
        reason="content for the handbook identity witnesses",
    )


def test_agent_output_contract_changes_configured_identity(world: World) -> None:
    kb = _content_to_bind(world)
    runnable = world.operator.runnables.register(
        "agent-output-contract", space=agent_output_type_space, scope=sp.ROOT
    )
    try:
        unstructured = runnable.configure(uses={"kb": kb}).resolution
        AGENT_OUTPUT_TYPE["value"] = str
        text_output = runnable.configure(uses={"kb": kb}).resolution
    finally:
        AGENT_OUTPUT_TYPE["value"] = None

    assert unstructured.materials[0].digest != text_output.materials[0].digest
    assert unstructured.effective_fingerprint != text_output.effective_fingerprint


def test_replaced_agent_tool_callback_refuses_identity(world: World) -> None:
    # A space with a content binding cannot be instantiated at registration
    # (there is no snapshot yet), so the identity refusal lands where the
    # first real snapshot arrives: configure().
    kb = _content_to_bind(world)
    runnable = world.operator.runnables.register(
        "replaced-agent-tool", space=replaced_agent_tool_space, scope=sp.ROOT
    )
    with pytest.raises(IdentityUnavailableError, match="tool.*callback|callback.*tool"):
        runnable.configure(uses={"kb": kb})


def test_forged_agent_tool_receipt_cannot_hide_callback_change(world: World) -> None:
    kb = _content_to_bind(world)
    runnable = world.operator.runnables.register(
        "forged-agent-tool", space=forged_agent_tool_space, scope=sp.ROOT
    )
    try:
        original = runnable.configure(uses={"kb": kb}).resolution
        FORGE_TOOL_RECEIPT["value"] = True
        forged = runnable.configure(uses={"kb": kb}).resolution
    finally:
        FORGE_TOOL_RECEIPT["value"] = False

    assert original.materials[0].digest != forged.materials[0].digest
    assert original.effective_fingerprint != forged.effective_fingerprint


def test_same_type_wrapper_forgery_cannot_hide_callback_change(world: World) -> None:
    kb = _content_to_bind(world)
    runnable = world.operator.runnables.register(
        "wrapped-callback-forgery", space=wrapped_callback_forgery_space, scope=sp.ROOT
    )
    try:
        runnable.configure(uses={"kb": kb}).resolution
        FORGE_WRAPPED_CALLBACK["value"] = True
        with pytest.raises(IdentityUnavailableError, match="invoke.*freevars"):
            runnable.configure(uses={"kb": kb}).resolution
    finally:
        FORGE_WRAPPED_CALLBACK["value"] = False


def test_unexpected_same_source_invoke_closure_is_refused(world: World) -> None:
    kb = _content_to_bind(world)
    try:
        for flag in (False, True):
            UNEXPECTED_INVOKE_FLAG["value"] = flag
            runnable = world.operator.runnables.register(
                f"unexpected-invoke-{flag}",
                space=unexpected_invoke_closure_space,
                scope=sp.ROOT,
            )
            with pytest.raises(
                IdentityUnavailableError, match="invoke.*freevars|freevars.*invoke"
            ):
                runnable.configure(uses={"kb": kb})
    finally:
        UNEXPECTED_INVOKE_FLAG["value"] = False


def test_handled_error_callback_changes_configured_identity(world: World) -> None:
    kb = _content_to_bind(world)
    runnable = world.operator.runnables.register(
        "handled-error-callback", space=handled_error_callback_space, scope=sp.ROOT
    )
    try:
        handled_a = runnable.configure(uses={"kb": kb}).resolution
        HANDLED_ERROR_CALLBACK["value"] = handled_error_b
        handled_b = runnable.configure(uses={"kb": kb}).resolution
    finally:
        HANDLED_ERROR_CALLBACK["value"] = handled_error_a

    assert handled_a.materials[0].digest != handled_b.materials[0].digest
    assert handled_a.effective_fingerprint != handled_b.effective_fingerprint


def test_validator_model_forgery_is_refused(world: World) -> None:
    kb = _content_to_bind(world)
    runnable = world.operator.runnables.register(
        "validator-model-forgery", space=validator_model_forgery_space, scope=sp.ROOT
    )
    try:
        runnable.configure(uses={"kb": kb}).resolution
        FORGE_VALIDATOR_MODEL["value"] = True
        with pytest.raises(
            IdentityUnavailableError, match="model.*behavior|plain.*model"
        ):
            runnable.configure(uses={"kb": kb}).resolution
    finally:
        FORGE_VALIDATOR_MODEL["value"] = False


def test_dynamic_callable_identity_ignores_checkout_filename() -> None:
    source = "def configured(value=1):\n    return value + 1\n"

    def compile_at(filename: str, *, prefix: str = ""):
        namespace: dict[str, object] = {}
        exec(compile(prefix + source, filename, "exec"), namespace)
        return namespace["configured"]

    checkout_a = compile_at("/tmp/checkout-a/runtime.py")
    checkout_b = compile_at("/tmp/checkout-b/runtime.py")
    moved_in_checkout = compile_at("/tmp/checkout-b/runtime.py", prefix="\n\n\n")

    identity_a = identify_runtime(checkout_a, checkout_a)
    identity_b = identify_runtime(checkout_b, checkout_b)
    moved_identity = identify_runtime(moved_in_checkout, moved_in_checkout)

    assert (
        identity_a.code_digest == identity_b.code_digest == moved_identity.code_digest
    )
    assert (
        identity_a.configured_behavior_digest
        == (identity_b.configured_behavior_digest)
        == moved_identity.configured_behavior_digest
    )


def _module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, source: str) -> ModuleType:
    """One importable module holding ``source``, so its text is read as any module's is."""
    (tmp_path / f"{name}.py").write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))
    return importlib.import_module(name)


SPACE_SOURCE = '''
from dataclasses import dataclass

from hypergraph import Graph, node


@dataclass(frozen=True)
class Policy:
    """How many words an answer keeps."""

    keep: int = 2


@node(output_name="answer")
def answer(query: str, policy: Policy) -> str:
    """Answer in a few words."""
    return " ".join(query.split()[: policy.keep])


def space(hp):
    """The answer's graph."""
    return Graph([answer], name="answers").bind(policy=Policy())


class Shelf:
    def space(hp):
        """A text whose
second line starts at column 0."""
        return Graph([answer], name="shelved").bind(policy=Policy())
'''

COMMENTED_SOURCE = (
    SPACE_SOURCE.replace("    keep: int = 2", "    # two words read well\n    keep: int=2")
    .replace("    return \" \"", "    # the first ones\n    return \" \"")
    .replace("    return Graph([answer], name=\"answers\")", "\n    return Graph(\n        [answer],  # one step\n        name='answers',\n    )")
    .replace("        return Graph([answer], name=\"shelved\")", "        # on a shelf\n        return Graph([answer], name='shelved')")
)


def _digests(module: ModuleType) -> list[tuple[str, str]]:
    """A top-level space's and an indented one's: each digest a record holds, and the space's own."""
    return [
        (identify_runtime(space, space(None)).code_digest, callable_implementation_digest(space))
        for space in (module.space, module.Shelf.space)
    ]


def test_a_comment_or_format_edit_keeps_every_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _digests(_module(tmp_path, monkeypatch, "as_written", SPACE_SOURCE))
    assert COMMENTED_SOURCE.count("#") == 4
    assert _digests(_module(tmp_path, monkeypatch, "as_commented", COMMENTED_SOURCE)) == before


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Answer in a few words.", "Answer in one word."),
        ("How many words an answer keeps.", "How many words are kept."),
        ("query.split()[: policy.keep]", "query.split()[1 : policy.keep]"),
        ("keep: int = 2", "keep: int = 3"),
    ],
)
def test_a_docstring_or_code_edit_moves_the_code_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str
) -> None:
    """A model reads a tool's docstring, so its words are behaviour; a node's and a bound class's alike."""
    before = _digests(_module(tmp_path, monkeypatch, "before_edit", SPACE_SOURCE))
    assert old in SPACE_SOURCE
    after = _digests(_module(tmp_path, monkeypatch, "after_edit", SPACE_SOURCE.replace(old, new)))
    assert all(was[0] != now[0] for was, now in zip(before, after, strict=True))


def test_a_definition_moved_to_another_module_keeps_its_digest_and_a_renamed_one_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = _module(tmp_path, monkeypatch, "first_home", SPACE_SOURCE)
    there = _module(tmp_path, monkeypatch, "second_home", SPACE_SOURCE)
    renamed = _module(tmp_path, monkeypatch, "renamed_home", SPACE_SOURCE.replace("Policy", "Rule"))
    assert here.space.__module__ != there.space.__module__
    assert _digests(here) == _digests(there)
    assert _digests(here)[0][0] != _digests(renamed)[0][0]


def test_an_f_string_normalizes_to_one_text_on_every_python() -> None:
    """Python 3.12's first patches write ``f'{names['a']}'`` where every other version writes ``f"{names['a']}"``."""
    assert normalized_source("f\"{names['a']!r:>{width}} of 'b'\"  # shown") == (
        "f-string(f-value(names['a'], 114, f-string('>', f-value(width, -1))), \" of 'b'\")"
    )


def test_a_lambda_fragment_keeps_its_raw_source() -> None:
    """The source Python gives for a lambda inside a call is a fragment no parser reads."""
    held = {
        "pick": lambda words: words[0],
        "last": lambda words: words[-1],
    }
    first, last = held["pick"], held["last"]
    with pytest.raises(SyntaxError):
        compile(inspect.getsource(first), "<fragment>", "exec")
    assert callable_implementation_digest(first) != callable_implementation_digest(last)


SHOP_SOURCE = '''
def total(prices, tax=0.17):
    """What a basket costs."""
    return sum(prices) * (1 + tax)  # tax included


async def fetch(key):
    return {"key": key}


class Basket:
    """What a visit buys."""

    limit = 3


class Shop:
    class Till:
        def open(self):
            return "open"


def day_price():
    def price():
        return 10

    return price


def night_price():
    def price():
        return 20

    return price
'''


def _configured_digest(value: object) -> str:
    return identify_runtime(None, value).configured_behavior_digest


def _source_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The name of each definition Python is asked the source of, from here on."""
    reads: list[str] = []
    read = inspect.getsource

    def counted(value: object) -> str:
        reads.append(value.__qualname__)  # type: ignore[attr-defined]
        return read(value)  # type: ignore[arg-type]

    monkeypatch.setattr(inspect, "getsource", counted)
    return reads


def test_a_class_and_a_function_are_each_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shop = _module(tmp_path, monkeypatch, "shop_read_once", SHOP_SOURCE)
    reads = _source_reads(monkeypatch)
    assert _configured_digest(shop.Basket()) == _configured_digest(shop.Basket())
    assert reads == ["Basket"]
    assert callable_implementation_digest(shop.total) == callable_implementation_digest(shop.total)
    assert reads == ["Basket", "total"]


def test_a_first_and_a_repeated_fingerprint_are_the_recorded_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each the SHA-256 of a payload written by hand: records already hold digests of this form."""
    shop = _module(tmp_path, monkeypatch, "shop_recorded", SHOP_SOURCE)
    for _ in range(2):
        assert [
            callable_implementation_digest(shop.total),
            callable_implementation_digest(shop.fetch),
            _configured_digest(shop.Basket()),
            _configured_digest(shop.Shop.Till()),
        ] == [
            "d74f08a61f1a9d719b3f51f935c06326930642c5a36294a74ba6604cad332e55",
            "f3871b85bd9ff0eef5a6353bcb7dcc95fa3ce54202c2b5b829459d4c6382f5b3",
            "7434ffd1fa5de37fcca70c9146a35933793465cd224be30d3ce361f281007bdf",
            "90649d67e0113529ba714154b45e8b42460aecd0096e62410cd8924fe1c68185",
        ]


def test_a_redefined_class_and_a_namesake_function_get_their_own_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = _module(tmp_path, monkeypatch, "shop_redefined", SHOP_SOURCE)
    first = shop.Basket
    before = _configured_digest(first())
    (tmp_path / "shop_redefined.py").write_text(SHOP_SOURCE.replace("limit = 3", "limit = 30"))
    shop = importlib.reload(shop)
    assert shop.Basket is not first
    assert _configured_digest(shop.Basket()) != before

    day, night = (callable_implementation_digest(make()) for make in (shop.day_price, shop.night_price))
    assert day != night
    for _ in range(20):
        assert callable_implementation_digest(shop.day_price()) == day
        assert callable_implementation_digest(shop.night_price()) == night


def test_a_class_edited_in_place_gets_a_fresh_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """IPython's autoreload patches a living class after its file is saved, so the object stays the same."""
    shop = _module(tmp_path, monkeypatch, "shop_in_place", SHOP_SOURCE)
    before = _configured_digest(shop.Basket()), callable_implementation_digest(shop.total)
    edited = SHOP_SOURCE.replace("limit = 3", "limit = 30").replace("(1 + tax)", "(1 + tax + tax)")
    (tmp_path / "shop_in_place.py").write_text(edited)
    after = _configured_digest(shop.Basket()), callable_implementation_digest(shop.total)
    assert before[0] != after[0]
    assert before[1] != after[1]


def _refuse(*_: object) -> bool:
    raise RuntimeError("a class of this kind is never compared")


@pytest.mark.parametrize(
    "refusals",
    [{"__hash__": None}, {"__eq__": _refuse}, {"__eq__": _refuse, "__hash__": _refuse}],
    ids=["unhashable", "raising-eq", "raising-eq-and-hash"],
)
def test_a_class_that_refuses_hashing_or_comparison_is_read_once(
    refusals: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    refusing = type("Refusing", (EnumType,), refusals)

    class Lane(Enum, metaclass=refusing):
        FAST = "fast"

    reads = _source_reads(monkeypatch)
    configured = {"lane": Lane.FAST}
    assert _configured_digest(configured) == _configured_digest(configured)
    assert [name.rpartition(".")[2] for name in reads] == ["Lane"]


@pytest.mark.parametrize("failure", [OSError, TypeError])
def test_a_failed_source_read_is_tried_again(
    failure: type[Exception], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = _module(tmp_path, monkeypatch, f"shop_failed_{failure.__name__}", SHOP_SOURCE)

    def failing(_: object) -> str:
        raise failure("no source yet")

    with monkeypatch.context() as patch:
        patch.setattr(inspect, "getsource", failing)
        with pytest.raises(IdentityUnavailableError, match="importable module"):
            _configured_digest(shop.Basket())
        by_bytecode = callable_implementation_digest(shop.total)
    assert _configured_digest(shop.Basket()) == "7434ffd1fa5de37fcca70c9146a35933793465cd224be30d3ce361f281007bdf"
    assert callable_implementation_digest(shop.total) != by_bytecode


def test_a_fingerprinted_class_and_function_are_let_go() -> None:
    class Passing:
        limit = 1

    def passing() -> int:
        return 1

    _configured_digest(Passing())
    callable_implementation_digest(passing)
    held = weakref.ref(Passing), weakref.ref(passing)
    del Passing, passing
    gc.collect()
    assert [ref() for ref in held] == [None, None]


def test_notebook_scope_class_raises_actionable_identity_error() -> None:
    """A dataclass defined at notebook/REPL __main__ scope has no retrievable
    source: inspect.getsource raises OSError for it. identify_runtime must
    turn that into an actionable IdentityUnavailableError naming the fix
    (move the class into an importable module) — never a bare OSError and
    never a generic, unhelpful refusal."""
    source = (
        "from dataclasses import dataclass\n"
        "@dataclass(frozen=True)\n"
        "class NotebookConfig:\n"
        "    label: str\n"
    )
    namespace: dict[str, object] = {"__name__": "__main__"}
    exec(compile(source, "<stdin>", "exec"), namespace)
    notebook_config_cls = namespace["NotebookConfig"]
    configured = notebook_config_cls(label="value")  # type: ignore[operator]

    with pytest.raises(IdentityUnavailableError) as excinfo:
        identify_runtime(ascending_space, configured)

    message = str(excinfo.value)
    assert "importable module" in message
    assert "notebook" in message.lower()


def test_graph_selection_and_entrypoint_change_configured_identity(
    world: World,
) -> None:
    runnable = world.operator.runnables.register(
        "graph-view", space=graph_view_space, scope=sp.ROOT
    )
    try:
        selected_x = runnable.configure().resolution
        GRAPH_VIEW["selected"] = "y"
        selected_y = runnable.configure().resolution
        GRAPH_VIEW["selected"] = "x"
        GRAPH_VIEW["entrypoint"] = "emit_x"
        entered_x = runnable.configure().resolution
    finally:
        GRAPH_VIEW.update(selected="x", entrypoint=None)

    assert len({selected_x.id, selected_y.id, entered_x.id}) == 3
    assert (
        len(
            {
                selected_x.effective_fingerprint,
                selected_y.effective_fingerprint,
                entered_x.effective_fingerprint,
            }
        )
        == 3
    )


def test_graph_type_validation_policy_changes_configured_identity(world: World) -> None:
    runnable = world.operator.runnables.register(
        "strict-graph", space=strict_graph_space, scope=sp.ROOT
    )
    try:
        permissive = runnable.configure().resolution
        GRAPH_STRICT_TYPES["value"] = True
        strict = runnable.configure().resolution
    finally:
        GRAPH_STRICT_TYPES["value"] = False

    assert permissive.materials[0].digest != strict.materials[0].digest
    assert permissive.effective_fingerprint != strict.effective_fingerprint


def test_graph_presentation_does_not_split_effective_configuration(
    world: World,
) -> None:
    presentation_a = world.operator.runnables.register(
        "presentation-a", space=presentation_space_a, scope=sp.ROOT
    ).configure().resolution
    presentation_b = world.operator.runnables.register(
        "presentation-b", space=presentation_space_b, scope=sp.ROOT
    ).configure().resolution

    assert presentation_a.id != presentation_b.id
    assert presentation_a.effective_fingerprint == presentation_b.effective_fingerprint


def test_function_node_outputs_and_cache_change_configured_identity(
    world: World,
) -> None:
    runnable = world.operator.runnables.register(
        "dynamic-node", space=dynamic_node_space, scope=sp.ROOT
    )
    try:
        output_a = runnable.configure().resolution
        DYNAMIC_NODE["output"] = "b"
        output_b = runnable.configure().resolution
        DYNAMIC_NODE.update(output="a", cache=True)
        cached_a = runnable.configure().resolution
    finally:
        DYNAMIC_NODE.update(output="a", cache=False)

    assert len({output_a.id, output_b.id, cached_a.id}) == 3
    assert (
        len(
            {
                output_a.effective_fingerprint,
                output_b.effective_fingerprint,
                cached_a.effective_fingerprint,
            }
        )
        == 3
    )


def test_graph_node_clone_and_stop_policy_change_configured_identity(
    world: World,
) -> None:
    runnable = world.operator.runnables.register(
        "graph-node-execution", space=graph_node_execution_space, scope=sp.ROOT
    )
    try:
        ordinary = runnable.configure().resolution
        GRAPH_NODE_EXECUTION["clone"] = True
        cloned = runnable.configure().resolution
        GRAPH_NODE_EXECUTION.update(clone=False, complete_on_stop=True)
        completing = runnable.configure().resolution
    finally:
        GRAPH_NODE_EXECUTION.update(clone=False, complete_on_stop=False)

    assert len({ordinary.id, cloned.id, completing.id}) == 3
    assert (
        len(
            {
                ordinary.effective_fingerprint,
                cloned.effective_fingerprint,
                completing.effective_fingerprint,
            }
        )
        == 3
    )


def test_graph_node_child_identity_and_schema_change_configured_identity(
    world: World,
) -> None:
    runnable = world.operator.runnables.register(
        "graph-node-child-execution", space=map_child_execution_space, scope=sp.ROOT
    )
    try:
        child_a = runnable.configure().resolution
        MAP_CHILD_EXECUTION["identity"] = "alternate-id"
        alternate_identity = runnable.configure().resolution
        MAP_CHILD_EXECUTION.update(identity="item-id", schema=ChildSchemaB)
        child_b = runnable.configure().resolution
    finally:
        MAP_CHILD_EXECUTION.update(identity="item-id", schema=ChildSchemaA)

    assert len({child_a.id, alternate_identity.id, child_b.id}) == 3
    assert (
        len(
            {
                child_a.effective_fingerprint,
                alternate_identity.effective_fingerprint,
                child_b.effective_fingerprint,
            }
        )
        == 3
    )


@pytest.mark.parametrize("attribute", ["map_execution_config", "complete_on_stop"])
def test_missing_hypergraph_exact_identity_surface_refuses_clearly(
    monkeypatch: pytest.MonkeyPatch, attribute: str
) -> None:
    graph = graph_node_execution_space(None)
    monkeypatch.delattr(GraphNode, attribute)

    with pytest.raises(IdentityUnavailableError, match=attribute):
        identify_runtime(graph_node_execution_space, graph)


def test_mapping_subclass_state_changes_configured_identity(world: World) -> None:
    runnable = world.operator.runnables.register(
        "mapping-subclass", space=mapping_subclass_space, scope=sp.ROOT
    )
    try:
        forward = runnable.configure().resolution
        MAPPING_BEHAVIOR["reverse"] = True
        reverse = runnable.configure().resolution
    finally:
        MAPPING_BEHAVIOR["reverse"] = False

    assert forward.materials[0].digest != reverse.materials[0].digest
    assert forward.effective_fingerprint != reverse.effective_fingerprint


def test_list_subclass_state_changes_configured_identity(world: World) -> None:
    runnable = world.operator.runnables.register(
        "list-subclass", space=list_subclass_space, scope=sp.ROOT
    )
    try:
        forward = runnable.configure().resolution
        LIST_BEHAVIOR["reverse"] = True
        reverse = runnable.configure().resolution
    finally:
        LIST_BEHAVIOR["reverse"] = False

    assert forward.materials[0].digest != reverse.materials[0].digest
    assert forward.effective_fingerprint != reverse.effective_fingerprint


def test_private_slotted_container_state_changes_identity() -> None:
    forward = identify_runtime(ascending_space, HiddenList(reverse=False))
    reverse = identify_runtime(ascending_space, HiddenList(reverse=True))

    assert forward.configured_behavior_digest != reverse.configured_behavior_digest


def test_inherited_same_name_slots_retain_each_owner_value() -> None:
    forward = identify_runtime(
        ascending_space,
        DerivedSlotList(base_flag=False, derived_flag=True),
    )
    reverse = identify_runtime(
        ascending_space,
        DerivedSlotList(base_flag=True, derived_flag=True),
    )

    assert forward.configured_behavior_digest != reverse.configured_behavior_digest


def test_generic_object_retains_dict_and_slot_state() -> None:
    disabled = identify_runtime(ascending_space, HybridState(flag=False))
    enabled = identify_runtime(ascending_space, HybridState(flag=True))

    assert disabled.configured_behavior_digest != enabled.configured_behavior_digest


def test_distinct_int_enum_classes_have_distinct_identity() -> None:
    identity_a = identify_runtime(ascending_space, NumericModeA.ENABLED)
    identity_b = identify_runtime(ascending_space, NumericModeB.ENABLED)

    assert identity_a.configured_behavior_digest != (
        identity_b.configured_behavior_digest
    )


def test_distinct_enum_member_names_have_distinct_identity() -> None:
    first = identify_runtime(ascending_space, NamedMode.FIRST)
    second = identify_runtime(ascending_space, NamedMode.SECOND)

    assert first.configured_behavior_digest != second.configured_behavior_digest


def test_partial_bound_method_retains_receiver_identity() -> None:
    partial_a = functools.partial(PartialReceiver("A").render, "prefix")
    partial_b = functools.partial(PartialReceiver("B").render, "prefix")

    identity_a = identify_runtime(ascending_space, partial_a)
    identity_b = identify_runtime(ascending_space, partial_b)

    assert identity_a.configured_behavior_digest != (
        identity_b.configured_behavior_digest
    )


def test_partial_subclass_state_changes_identity() -> None:
    forward = BehavioralPartial(sort_values, reverse=False)
    reverse = BehavioralPartial(sort_values, reverse=True)

    identity_a = identify_runtime(ascending_space, forward)
    identity_b = identify_runtime(ascending_space, reverse)

    assert identity_a.configured_behavior_digest != (
        identity_b.configured_behavior_digest
    )


def test_graph_subclass_refuses_incomplete_identity() -> None:
    with pytest.raises(IdentityUnavailableError, match="Graph subclass"):
        identify_runtime(ascending_space, BehavioralGraph(reverse=True))


def test_bound_hypernode_uses_complete_node_identity() -> None:
    output_a = FunctionNode(
        dynamic_node_function,
        name="bound_node",
        output_name="a",
        cache=False,
    )
    output_b = FunctionNode(
        dynamic_node_function,
        name="bound_node",
        output_name="b",
        cache=True,
    )

    identity_a = identify_runtime(ascending_space, output_a)
    identity_b = identify_runtime(ascending_space, output_b)

    assert identity_a.configured_behavior_digest != (
        identity_b.configured_behavior_digest
    )


def test_opaque_bound_method_instance_refuses_identity(world: World) -> None:
    with pytest.raises(IdentityUnavailableError, match="identity.*builtins.object"):
        world.operator.runnables.register(
            "opaque-bound-method", space=opaque_bound_method_space, scope=sp.ROOT
        )


def test_unknown_hypernode_subclass_refuses_identity(world: World) -> None:
    with pytest.raises(
        IdentityUnavailableError, match="unsupported HyperNode subclass"
    ):
        world.operator.runnables.register(
            "custom-node", space=custom_node_subclass_space, scope=sp.ROOT
        )


def test_opaque_gate_method_instance_refuses_identity(world: World) -> None:
    with pytest.raises(IdentityUnavailableError, match="identity.*builtins.object"):
        world.operator.runnables.register(
            "opaque-gate", space=opaque_gate_space, scope=sp.ROOT
        )


def test_user_type_error_is_not_reclassified_as_identity_refusal(world: World) -> None:
    with pytest.raises(TypeError, match="user bug"):
        world.operator.runnables.register(
            "user-type-error", space=user_type_error_space, scope=sp.ROOT
        )


def test_route_execution_policy_changes_configured_identity(world: World) -> None:
    runnable = world.operator.runnables.register(
        "route-execution", space=route_execution_space, scope=sp.ROOT
    )
    try:
        ordinary = runnable.configure().resolution
        ROUTE_EXECUTION["fallback"] = "route_target"
        fallback = runnable.configure().resolution
        ROUTE_EXECUTION.update(fallback=None, multi_target=True)
        multi = runnable.configure().resolution
        ROUTE_EXECUTION.update(multi_target=False, default_open=False)
        closed = runnable.configure().resolution
    finally:
        ROUTE_EXECUTION.update(fallback=None, multi_target=False, default_open=True)

    assert len({ordinary.id, fallback.id, multi.id, closed.id}) == 4
    assert (
        len(
            {
                ordinary.effective_fingerprint,
                fallback.effective_fingerprint,
                multi.effective_fingerprint,
                closed.effective_fingerprint,
            }
        )
        == 4
    )


def test_route_description_does_not_split_effective_configuration(
    world: World,
) -> None:
    route_a = world.operator.runnables.register(
        "described-route-a", space=described_route_space_a, scope=sp.ROOT
    ).configure().resolution
    route_b = world.operator.runnables.register(
        "described-route-b", space=described_route_space_b, scope=sp.ROOT
    ).configure().resolution

    assert route_a.id != route_b.id
    assert route_a.effective_fingerprint == route_b.effective_fingerprint


def test_one_space_and_values_detect_only_bound_node_body_change(world: World) -> None:
    runnable = world.operator.runnables.register(
        "fixed-node", space=fixed_node_space, scope=sp.ROOT
    )
    try:
        ascending = runnable.configure(values={"top_k": 2}).resolution
        BOUND_IMPLEMENTATION["node"] = descending_answer
        descending = runnable.configure(values={"top_k": 2}).resolution
    finally:
        BOUND_IMPLEMENTATION["node"] = ascending_answer

    assert ascending.submitted == descending.submitted == {"top_k": 2}
    assert ascending.materials[0].digest != descending.materials[0].digest
    assert ascending.id != descending.id
    assert ascending.effective_fingerprint != descending.effective_fingerprint
