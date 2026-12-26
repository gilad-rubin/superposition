"""Deterministic Agents SDK model boundary shared by local handbook walkthroughs."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any

from agents import Model, ModelProvider, ModelResponse, ModelTracing, Usage
from agents.agent_output import AgentOutputSchemaBase
from agents.handoffs import Handoff
from agents.model_settings import ModelSettings
from agents.tool import Tool
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from openai.types.responses.response_prompt_param import ResponsePromptParam

from projects.handbook_demo import CITE_SOURCES_INSTRUCTION


EXPECTED_ANSWER = "The runbook specifies Service credit 5 USD/seat by EOD."
EXPECTED_SOURCE = "Support Ops - SLA credits and escalation"


class RetrievalBoundaryModel(Model):
    """Deterministic two-turn model whose answer follows retrieved evidence."""

    def __init__(self, *, answer: str | None) -> None:
        self.answer = answer
        self.call_count = 0

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[dict[str, Any]],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> ModelResponse:
        self.call_count += 1
        if self.call_count % 2 == 1:
            return ModelResponse(
                output=[
                    ResponseFunctionToolCall(
                        arguments='{"query":"Goodwill waiver incident review"}',
                        call_id="call_retrieve_1",
                        name=tools[0].name,  # type: ignore[union-attr]
                        type="function_call",
                    )
                ],
                usage=Usage(),
                response_id=None,
            )
        if not isinstance(input, list):
            raise TypeError("tool response input must be a list")
        tool_output = next(
            str(item["output"])
            for item in input
            if item.get("type") == "function_call_output"
        )
        source = re.search(r"Source: (.+), page (\d+)", tool_output)
        if source is None:
            raise RuntimeError("retrieval output did not identify a source")
        answer = self.answer
        if answer is None:
            answer = (
                EXPECTED_ANSWER
                if EXPECTED_SOURCE in tool_output
                else "The runbook gives no credit amount."
            )
        if CITE_SOURCES_INSTRUCTION in (system_instructions or ""):
            answer += f" [{source.group(1)}, p. {source.group(2)}]"
        return ModelResponse(
            output=[
                ResponseOutputMessage(
                    id="message_1",
                    content=[
                        ResponseOutputText(
                            annotations=[], text=answer, type="output_text"
                        )
                    ],
                    role="assistant",
                    status="completed",
                    type="message",
                )
            ],
            usage=Usage(),
            response_id=None,
        )

    def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async def empty() -> AsyncIterator[Any]:
            if False:
                yield None

        return empty()


class BoundaryModelProvider(ModelProvider):
    def __init__(self, answer: str | None) -> None:
        self.model = RetrievalBoundaryModel(answer=answer)

    def get_model(self, model_name: str | None) -> Model:
        if model_name != "gpt-5.4-nano":
            raise ValueError(f"unexpected configured model: {model_name!r}")
        return self.model
