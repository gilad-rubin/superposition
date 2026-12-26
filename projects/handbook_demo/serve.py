"""One configured Agents SDK agent over the registered knowledge base."""

from __future__ import annotations

import json
import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields as dataclass_fields
from pathlib import Path
from typing import Any

import yaml
from agents import (
    Agent,
    FunctionTool,
    RunContextWrapper,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    function_tool,
    tool_input_guardrail,
)
from agents.function_schema import function_schema
from agents.strict_schema import ensure_strict_json_schema
from hyperrules import matches
from hypster import HP, Rule, field
from pydantic import BaseModel

import sp
from projects.handbook_demo.client import HandbookSession
from sp.identity import IdentityUnavailableError, callable_implementation_digest


PROFILE_PATH = (
    Path(__file__).resolve().parents[2] / "profiles" / "demo-workspace" / "serving.yaml"
)
PROFILE_KEYS = {
    "index",
    "knowledge_base",
    "model",
    "prompt_additions",
    "retrieval_limit",
    "system_prompt",
    "use_citations",
}
CITE_SOURCES_INSTRUCTION = (
    "Cite every claim with the exact retrieved document title and page."
)
BASE_SYSTEM_PROMPT = (
    "Answer the support question only from evidence returned by the retrieval tool.\n"
    "State the runbook fact directly and do not invent details."
)

AGENT_IDENTITY_FIELDS = frozenset(
    {
        "name",
        "handoff_description",
        "tools",
        "mcp_servers",
        "mcp_config",
        "instructions",
        "prompt",
        "handoffs",
        "model",
        "model_settings",
        "input_guardrails",
        "output_guardrails",
        "output_type",
        "hooks",
        "tool_use_behavior",
        "reset_tool_choice",
    }
)
FUNCTION_TOOL_IDENTITY_FIELDS = frozenset(
    {
        "name",
        "description",
        "params_json_schema",
        "on_invoke_tool",
        "strict_json_schema",
        "is_enabled",
        "tool_input_guardrails",
        "tool_output_guardrails",
        "needs_approval",
        "timeout_seconds",
        "timeout_behavior",
        "timeout_error_function",
        "defer_loading",
        "custom_data_extractor",
        "_failure_error_function",
        "_use_default_failure_error_function",
        "_is_agent_tool",
        "_is_codex_tool",
        "_agent_instance",
        "_tool_namespace",
        "_tool_namespace_description",
        "_mcp_title",
        "_tool_origin",
        "_emit_tool_origin",
    }
)


@dataclass(frozen=True)
class ConfiguredFunctionToolReceipt:
    """Project-owned proof of one tool's exact construction recipe."""

    tool: FunctionTool
    callback: Any
    factory: Callable[..., ConfiguredFunctionToolReceipt]
    knowledge_base: str
    index: str
    retrieval_limit: int
    callback_implementation: Callable[..., Any] | None = None


@dataclass(frozen=True)
class FunctionToolCallbackIdentity:
    """Verified executable behind an SDK callback wrapper."""

    wrapper_type: type
    implementation: Callable[..., Any]
    invoke_digest: str
    is_sync_function_tool: bool
    schema: FunctionToolSchemaIdentity
    handled_error: Callable[..., Any]


@dataclass(frozen=True)
class FunctionParameterIdentity:
    """Deterministic callable parameter shape."""

    name: str
    kind: str
    has_default: bool
    default: Any
    has_annotation: bool
    annotation: Any


@dataclass(frozen=True)
class FunctionSignatureIdentity:
    """Deterministic callable signature without inspect sentinels."""

    parameters: tuple[FunctionParameterIdentity, ...]
    has_return_annotation: bool
    return_annotation: Any


@dataclass(frozen=True)
class FunctionToolSchemaIdentity:
    """Stable execution-relevant view of an Agents SDK FuncSchema."""

    name: str
    description: str | None
    params_json_schema: dict[str, Any]
    takes_context: bool
    strict_json_schema: bool
    signature: FunctionSignatureIdentity
    model: PlainArgsModelIdentity


@dataclass(frozen=True)
class ModelAnnotationIdentity:
    """One declared field annotation on a plain generated args model."""

    name: str
    annotation: Any


@dataclass(frozen=True)
class PlainArgsModelIdentity:
    """Verified behavior facts for an SDK-generated plain BaseModel."""

    name: str
    module: str
    base: str
    config: dict[str, Any]
    annotations: tuple[ModelAnnotationIdentity, ...]
    namespace: tuple[str, ...]


@dataclass(frozen=True)
class HandbookAgent:
    """The real SDK agent plus the resolved referents used to run it."""

    agent: Agent[HandbookSession]
    knowledge_base: str
    index: str
    retrieval_limit: int
    composed_from: tuple[str, ...]
    tool_receipts: tuple[ConfiguredFunctionToolReceipt, ...]

    @property
    def input_signature(self) -> dict[str, str]:
        return {"question": "str", "end_user_id": "str"}

    def cache_key(self) -> dict[str, Any]:
        """Return the exact configured behavior without traversing SDK cycles."""
        _require_identity_fields(self.agent, AGENT_IDENTITY_FIELDS)
        if len(self.agent.tools) != len(self.tool_receipts):
            raise IdentityUnavailableError(
                "exact identity refuses replaced handbook agent tools: "
                f"{len(self.agent.tools)} tools != {len(self.tool_receipts)} receipts"
            )
        tools = [
            _function_tool_identity(tool, receipt)
            for tool, receipt in zip(self.agent.tools, self.tool_receipts, strict=True)
        ]
        return {
            "sdk_agent_type": type(self.agent),
            "name": self.agent.name,
            "handoff_description": self.agent.handoff_description,
            "tools": tools,
            "mcp_servers": self.agent.mcp_servers,
            "mcp_config": self.agent.mcp_config,
            "instructions": self.agent.instructions,
            "prompt": self.agent.prompt,
            "handoffs": self.agent.handoffs,
            "model": self.agent.model,
            "model_settings": self.agent.model_settings,
            "input_guardrails": self.agent.input_guardrails,
            "output_guardrails": self.agent.output_guardrails,
            "output_type": self.agent.output_type,
            "hooks": self.agent.hooks,
            "tool_use_behavior": self.agent.tool_use_behavior,
            "reset_tool_choice": self.agent.reset_tool_choice,
            "knowledge_base": self.knowledge_base,
            "index": self.index,
            "retrieval_limit": self.retrieval_limit,
            "composed_from": self.composed_from,
        }


def _require_identity_fields(value: Any, expected: frozenset[str]) -> None:
    actual = frozenset(field.name for field in dataclass_fields(value))
    if actual != expected:
        new_fields = sorted(actual - expected)
        removed_fields = sorted(expected - actual)
        raise IdentityUnavailableError(
            f"exact identity is not defined for {type(value).__name__} fields; "
            f"new={new_fields}, removed={removed_fields}"
        )


def _function_tool_identity(
    tool: Any, receipt: ConfiguredFunctionToolReceipt
) -> dict[str, Any]:
    if not isinstance(tool, FunctionTool):
        raise IdentityUnavailableError(
            "exact HandbookAgent identity currently requires FunctionTool tools; "
            f"received {type(tool).__name__}"
        )
    if tool is not receipt.tool or tool.on_invoke_tool is not receipt.callback:
        raise IdentityUnavailableError(
            "exact identity refuses a replaced handbook tool or callback"
        )
    _require_identity_fields(tool, FUNCTION_TOOL_IDENTITY_FIELDS)
    if tool._agent_instance is not None:
        raise IdentityUnavailableError(
            "exact identity is unavailable for a FunctionTool with _agent_instance"
        )
    input_guardrails = [
        {
            "name": guardrail.name,
            "guardrail_function": guardrail.guardrail_function,
        }
        for guardrail in (tool.tool_input_guardrails or [])
    ]
    return {
        "name": tool.name,
        "description": tool.description,
        "params_json_schema": tool.params_json_schema,
        "on_invoke_tool": {
            "factory": receipt.factory,
            "knowledge_base": receipt.knowledge_base,
            "index": receipt.index,
            "retrieval_limit": receipt.retrieval_limit,
            "callback": _verified_callback_identity(tool, receipt),
        },
        "strict_json_schema": tool.strict_json_schema,
        "is_enabled": tool.is_enabled,
        "tool_input_guardrails": input_guardrails,
        "tool_output_guardrails": tool.tool_output_guardrails,
        "needs_approval": tool.needs_approval,
        "timeout_seconds": tool.timeout_seconds,
        "timeout_behavior": tool.timeout_behavior,
        "timeout_error_function": tool.timeout_error_function,
        "defer_loading": tool.defer_loading,
        "custom_data_extractor": tool.custom_data_extractor,
        "_failure_error_function": tool._failure_error_function,
        "_use_default_failure_error_function": (
            tool._use_default_failure_error_function
        ),
        "_is_agent_tool": tool._is_agent_tool,
        "_is_codex_tool": tool._is_codex_tool,
        "_agent_instance": None,
        "_tool_namespace": tool._tool_namespace,
        "_tool_namespace_description": tool._tool_namespace_description,
        "_mcp_title": tool._mcp_title,
        "_tool_origin": tool._tool_origin,
        "_emit_tool_origin": tool._emit_tool_origin,
    }


def _verified_callback_identity(
    tool: FunctionTool, receipt: ConfiguredFunctionToolReceipt
) -> Any:
    callback = tool.on_invoke_tool
    implementation = receipt.callback_implementation
    if inspect.isfunction(callback) or inspect.ismethod(callback):
        if implementation is not None and callback is not implementation:
            raise IdentityUnavailableError(
                "exact identity refuses an inconsistent handbook tool callback"
            )
        return callback
    if implementation is None:
        raise IdentityUnavailableError(
            "exact identity requires the handbook tool callback implementation"
        )
    callback_state = vars(callback)
    expected_state = {
        "_invoke_tool_impl",
        "_on_handled_error",
        "_function_tool",
        "__agents_sync_function_tool__",
    }
    if set(callback_state) != expected_state:
        raise IdentityUnavailableError(
            "exact identity refuses unexpected handbook callback wrapper state: "
            f"new={sorted(set(callback_state) - expected_state)}, "
            f"removed={sorted(expected_state - set(callback_state))}"
        )
    if callback_state["_function_tool"] is not tool:
        raise IdentityUnavailableError(
            "exact identity refuses a callback wrapper bound to another tool"
        )
    invoke = callback_state["_invoke_tool_impl"]
    handled_error = callback_state["_on_handled_error"]
    wrapper_sync = callback_state["__agents_sync_function_tool__"]
    if (
        not callable(invoke)
        or not callable(handled_error)
        or type(wrapper_sync) is not bool
    ):
        raise IdentityUnavailableError(
            "exact identity cannot identify the handbook tool callback wrapper"
        )
    invoke_values = _exact_closure(
        invoke,
        expected=("is_sync_function_tool", "schema", "the_func"),
        label="invoke",
    )
    is_sync_function_tool, schema, the_func = invoke_values
    if type(is_sync_function_tool) is not bool or wrapper_sync != is_sync_function_tool:
        raise IdentityUnavailableError(
            "exact identity refuses inconsistent handbook callback sync state"
        )
    if the_func is not implementation:
        raise IdentityUnavailableError(
            "exact identity refuses an inconsistent handbook tool callback wrapper"
        )
    return FunctionToolCallbackIdentity(
        wrapper_type=type(callback),
        implementation=implementation,
        invoke_digest=callable_implementation_digest(invoke),
        is_sync_function_tool=is_sync_function_tool,
        schema=_schema_identity(schema, tool=tool, implementation=implementation),
        handled_error=handled_error,
    )


def _exact_closure(
    callback: Callable[..., Any], *, expected: tuple[str, ...], label: str
) -> tuple[Any, ...]:
    code = getattr(callback, "__code__", None)
    freevars = getattr(code, "co_freevars", None)
    closure = getattr(callback, "__closure__", None)
    if freevars != expected or closure is None or len(closure) != len(expected):
        raise IdentityUnavailableError(
            f"exact identity refuses unexpected {label} freevars: {freevars!r}"
        )
    return tuple(cell.cell_contents for cell in closure)


def _schema_identity(
    schema: Any, *, tool: FunctionTool, implementation: Callable[..., Any]
) -> FunctionToolSchemaIdentity:
    expected_fields = {
        "name",
        "description",
        "params_pydantic_model",
        "params_json_schema",
        "signature",
        "takes_context",
        "strict_json_schema",
    }
    state = vars(schema)
    if set(state) != expected_fields:
        raise IdentityUnavailableError(
            "exact identity refuses unexpected handbook tool schema fields: "
            f"new={sorted(set(state) - expected_fields)}, "
            f"removed={sorted(expected_fields - set(state))}"
        )
    signature = inspect.signature(implementation)
    if schema.signature != signature:
        raise IdentityUnavailableError(
            "exact identity refuses schema signature unrelated to tool implementation"
        )
    generated_schema = schema.params_pydantic_model.model_json_schema()
    expected_schema = (
        ensure_strict_json_schema(generated_schema)
        if schema.strict_json_schema
        else generated_schema
    )
    if expected_schema != schema.params_json_schema:
        raise IdentityUnavailableError(
            "exact identity refuses a generated model/schema mismatch"
        )
    if (
        schema.name != tool.name
        or schema.description != tool.description
        or schema.params_json_schema != tool.params_json_schema
        or schema.strict_json_schema != tool.strict_json_schema
    ):
        raise IdentityUnavailableError(
            "exact identity refuses callback schema unrelated to FunctionTool fields"
        )
    reference_schema = function_schema(
        implementation,
        name_override=schema.name,
        description_override=schema.description,
        strict_json_schema=schema.strict_json_schema,
    )
    return FunctionToolSchemaIdentity(
        name=schema.name,
        description=schema.description,
        params_json_schema=schema.params_json_schema,
        takes_context=schema.takes_context,
        strict_json_schema=schema.strict_json_schema,
        signature=_signature_identity(signature),
        model=_plain_args_model_identity(
            schema.params_pydantic_model,
            reference=reference_schema.params_pydantic_model,
        ),
    )


def _plain_args_model_identity(
    model: type[BaseModel], *, reference: type[BaseModel]
) -> PlainArgsModelIdentity:
    refusal = "exact identity requires a plain SDK-generated args model behavior"
    if not isinstance(model, type) or not issubclass(model, BaseModel):
        raise IdentityUnavailableError(refusal)
    decorator_fields = (
        "validators",
        "field_validators",
        "root_validators",
        "field_serializers",
        "model_serializers",
        "model_validators",
        "computed_fields",
    )
    decorators = model.__pydantic_decorators__
    is_plain = (
        model.__bases__ == (BaseModel,)
        and model.model_config == reference.model_config
        and set(model.__dict__) == set(reference.__dict__)
        and model.__annotations__ == reference.__annotations__
        and model.__module__ == reference.__module__
        and all(not getattr(decorators, name) for name in decorator_fields)
        and model.__pydantic_custom_init__ is False
        and model.__pydantic_post_init__ is None
        and model.__pydantic_computed_fields__ == {}
        and model.__private_attributes__ == {}
        and model.__class_vars__ == set()
        and model.__init__ is BaseModel.__init__
        and model.model_post_init is BaseModel.model_post_init
    )
    if not is_plain:
        raise IdentityUnavailableError(refusal)
    return PlainArgsModelIdentity(
        name=model.__name__,
        module=model.__module__,
        base="pydantic.BaseModel",
        config=dict(model.model_config),
        annotations=tuple(
            ModelAnnotationIdentity(name=name, annotation=annotation)
            for name, annotation in sorted(model.__annotations__.items())
        ),
        namespace=tuple(sorted(model.__dict__)),
    )


def _signature_identity(signature: inspect.Signature) -> FunctionSignatureIdentity:
    empty = inspect.Signature.empty
    parameters = tuple(
        FunctionParameterIdentity(
            name=parameter.name,
            kind=parameter.kind.name,
            has_default=parameter.default is not empty,
            default=None if parameter.default is empty else parameter.default,
            has_annotation=parameter.annotation is not empty,
            annotation=None if parameter.annotation is empty else parameter.annotation,
        )
        for parameter in signature.parameters.values()
    )
    return FunctionSignatureIdentity(
        parameters=parameters,
        has_return_annotation=signature.return_annotation is not empty,
        return_annotation=(
            None
            if signature.return_annotation is empty
            else signature.return_annotation
        ),
    )


def load_serving_profile(path: str | Path = PROFILE_PATH) -> dict[str, Any]:
    """Read one strict profile mapping; no missing or empty profile is accepted."""
    profile_path = Path(path)
    try:
        loaded = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ValueError(
            f"invalid serving profile YAML: {profile_path}: {error}"
        ) from error
    if not isinstance(loaded, dict):
        raise ValueError(f"serving profile YAML must contain a mapping: {profile_path}")
    unknown = sorted(set(loaded) - PROFILE_KEYS)
    if unknown:
        raise ValueError(f"unknown serving profile keys: {unknown}")
    missing = sorted(PROFILE_KEYS - set(loaded))
    if missing:
        raise ValueError(f"serving profile is missing required keys: {missing}")
    return dict(loaded)


def split_serving_profile(profile: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Split a serving profile into the knowledge base it BINDS and the values
    it configures — the two coordinates a profile is born with."""
    values = dict(profile)
    knowledge_base = values.pop("knowledge_base", None)
    if not isinstance(knowledge_base, str) or not knowledge_base.strip():
        raise ValueError("a serving profile must name the knowledge base it binds")
    return knowledge_base, values


def _retrieval_tool(
    *, knowledge_base: str, index: str, retrieval_limit: int
) -> ConfiguredFunctionToolReceipt:
    @tool_input_guardrail(name="query_only_arguments")
    def query_only_arguments(
        data: ToolInputGuardrailData,
    ) -> ToolGuardrailFunctionOutput:
        try:
            arguments = json.loads(data.context.tool_arguments)
        except json.JSONDecodeError:
            return ToolGuardrailFunctionOutput.raise_exception({"invalid_json": True})
        if not isinstance(arguments, dict):
            return ToolGuardrailFunctionOutput.raise_exception(
                {"expected_arguments": "object"}
            )
        unknown_arguments = sorted(set(arguments) - {"query"})
        if unknown_arguments:
            return ToolGuardrailFunctionOutput.raise_exception(
                {"unknown_arguments": unknown_arguments}
            )
        return ToolGuardrailFunctionOutput.allow()

    def search_handbook_kb_impl(
        context: RunContextWrapper[HandbookSession], query: str
    ) -> str:
        """Search the bound handbook knowledge base for evidence.

        Args:
            query: The handbook evidence to retrieve.
        """
        hits = context.context.search(
            knowledge_base,
            query=query,
            index=index,
            limit=retrieval_limit,
        )
        if not hits:
            return "No handbook evidence was retrieved."
        return "\n\n".join(
            (
                f"Source: {hit.title}, page {hit.page_number}\n"
                f"Document id: {hit.document_id}\n"
                f"Station: {hit.station}\n"
                f"Evidence:\n{hit.text}"
            )
            for hit in hits
        )

    search_handbook_kb = function_tool(
        search_handbook_kb_impl,
        name_override="search_handbook_kb",
        failure_error_function=None,
        tool_input_guardrails=[query_only_arguments],
    )
    return ConfiguredFunctionToolReceipt(
        tool=search_handbook_kb,
        callback=search_handbook_kb.on_invoke_tool,
        factory=_retrieval_tool,
        knowledge_base=knowledge_base,
        index=index,
        retrieval_limit=retrieval_limit,
        callback_implementation=search_handbook_kb_impl,
    )


def _compose_system_prompt(
    system_prompt: str, *, use_citations: bool, prompt_additions: list[Rule]
) -> tuple[str, tuple[str, ...]]:
    fragments = ["system_prompt"]
    additions: list[str] = []
    context = {"use_citations": use_citations}
    for rule in prompt_additions:
        if not matches(rule.when, context):
            continue
        if rule.name is None:
            raise ValueError("a matched prompt addition must have a fragment name")
        if not isinstance(rule.then, dict):
            raise ValueError(
                f"prompt addition {rule.name!r} must have a mapping payload"
            )
        unknown = sorted(set(rule.then) - {"prompt", "target"})
        if unknown:
            raise ValueError(
                f"prompt addition {rule.name!r} has unknown payload keys: {unknown}"
            )
        if rule.then.get("target") != "system":
            raise ValueError(f"prompt addition {rule.name!r} must target 'system'")
        prompt = rule.then.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"prompt addition {rule.name!r} has no prompt text")
        fragments.append(rule.name)
        additions.append(prompt.strip())
    if additions:
        return f"{system_prompt.rstrip()}\n\n" + "\n\n".join(additions), tuple(
            fragments
        )
    return system_prompt, tuple(fragments)


def handbook_agent_space(hp: HP, kb: sp.InstanceVersion) -> HandbookAgent:
    """Construct the configured SDK agent over the BOUND knowledge base.

    WHICH knowledge base this agent serves is a content coordinate, not a
    knob: the caller binds it (``uses={"kb": …}``) and the composition reads
    the name off the bound snapshot, so every Resolution records the exact
    KB version it was configured against. WHICH named index to search inside
    that KB stays a query-time value (Retrieval Profile, ADR 0011).
    """
    model = hp.select(
        ["gpt-5.4-nano"],
        name="model",
        default="gpt-5.4-nano",
        options_only=True,
    )
    system_prompt = hp.text(
        BASE_SYSTEM_PROMPT,
        name="system_prompt",
        multiline=True,
        metadata={"ui": True},
    )
    use_citations = hp.bool(True, name="use_citations", metadata={"ui": True})
    prompt_additions = hp.rules(
        when=[field.bool(name="use_citations")],
        then=[
            field.select(["system"], name="target"),
            field.text(name="prompt", multiline=True),
        ],
        name="prompt_additions",
        default=[],
        metadata={"ui": True},
    )
    knowledge_base = kb.instance
    index = hp.text("default", name="index")
    retrieval_limit = hp.int(2, name="retrieval_limit", min=1, max=20)
    instructions, composed_from = _compose_system_prompt(
        system_prompt,
        use_citations=use_citations,
        prompt_additions=prompt_additions,
    )
    retrieval_tool = _retrieval_tool(
        knowledge_base=knowledge_base,
        index=index,
        retrieval_limit=retrieval_limit,
    )
    agent = Agent[HandbookSession](
        name="Handbook agent",
        instructions=instructions,
        model=model,
        tools=[retrieval_tool.tool],
    )
    return HandbookAgent(
        agent=agent,
        knowledge_base=knowledge_base,
        index=index,
        retrieval_limit=retrieval_limit,
        composed_from=composed_from,
        tool_receipts=(retrieval_tool,),
    )
