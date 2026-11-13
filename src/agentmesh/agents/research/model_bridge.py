"""Adapter that lets a Google ADK agent run on our ModelClient.

ADK expects a :class:`google.adk.models.BaseLlm`. Our agents are written
against :class:`~agentmesh.providers.base.ModelClient` so that the provider is
a configuration choice. This class bridges the two, which is what allows the
ADK research agent to run against OpenAI, Gemini, Claude or the mock provider
without the agent definition changing.

Scope: text in, text out. ADK's function-calling loop is not wired through
this bridge, because ``ModelClient`` is deliberately a plain completion
interface. The research agent therefore retrieves evidence through the MCP
broker (which enforces its allow-list) and uses the ADK agent for the
reasoning step over that evidence. See docs/architecture.md for why.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.genai import types as genai_types

from agentmesh.observability import get_logger
from agentmesh.providers.base import ModelClient, ModelRequest

log = get_logger(__name__)


class ModelClientLlm(BaseLlm):
    """ADK model implementation backed by an Agent Mesh ``ModelClient``."""

    # BaseLlm is a pydantic model, so the delegate has to be declared as a field.
    client: Any = None
    schema_name: str = "response"
    max_output_tokens: int = 2048
    temperature: float = 0.0

    def __init__(self, client: ModelClient, **kwargs: Any) -> None:
        # BaseLlm is a pydantic model, so declared fields are accepted as kwargs
        # at runtime even though the published signature does not list them.
        super().__init__(  # type: ignore[call-arg]
            model=f"{client.provider_name}:{client.model}", client=client, **kwargs
        )

    @classmethod
    def supported_models(cls) -> list[str]:
        # Matches "mock:...", "openai:...", and so on.
        return [r"(mock|openai|gemini|anthropic):.*"]

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        system, user = _flatten(llm_request)

        response = await self.client.complete(
            ModelRequest(
                system=system,
                user=user,
                max_output_tokens=self.max_output_tokens,
                temperature=self.temperature,
                json_schema={"type": "object"} if self.schema_name != "response" else None,
                schema_name=self.schema_name,
            )
        )

        log.info(
            "adk.model.response",
            provider=response.provider,
            model=response.model,
            response_chars=len(response.text),
            attempts=response.attempts,
        )

        yield LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part(text=response.text)],
            ),
            turn_complete=True,
            custom_metadata={
                "provider": response.provider,
                "model": response.model,
                "attempts": response.attempts,
                "latency_ms": round(response.latency_ms, 2),
            },
        )


def _flatten(llm_request: LlmRequest) -> tuple[str, str]:
    """Collapse an ADK request into a (system, user) pair."""
    system = ""
    config = getattr(llm_request, "config", None)
    if config is not None:
        instruction = getattr(config, "system_instruction", None)
        if isinstance(instruction, str):
            system = instruction
        elif instruction is not None:
            system = "\n".join(_text_of(instruction))

    chunks: list[str] = []
    for content in getattr(llm_request, "contents", None) or []:
        text = "\n".join(_text_of(content))
        if not text:
            continue
        role = getattr(content, "role", "user") or "user"
        chunks.append(text if role == "user" else f"[{role}]\n{text}")

    return system, "\n\n".join(chunks)


def _text_of(content: Any) -> list[str]:
    parts = getattr(content, "parts", None)
    if parts is None:
        return [str(content)] if content else []
    return [p.text for p in parts if getattr(p, "text", None)]
