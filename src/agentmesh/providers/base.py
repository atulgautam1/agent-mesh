"""The ModelClient interface every agent talks to.

No agent imports a provider SDK. They take a ``ModelClient`` and call
:meth:`ModelClient.complete`. That is what makes the provider swappable from
configuration, and what makes the mock provider enough to run the whole
system without an API key.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any

from agentmesh.observability import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class ModelRequest:
    """One completion request, provider independent."""

    system: str
    user: str
    max_output_tokens: int = 2048
    temperature: float = 0.0
    # When set, the provider is asked for JSON. Providers that support native
    # structured output use the schema; the others fall back to a strong
    # instruction plus our own validation, which runs either way.
    json_schema: dict[str, Any] | None = None
    schema_name: str = "response"

    @property
    def wants_json(self) -> bool:
        return self.json_schema is not None


@dataclass
class ModelResponse:
    text: str
    provider: str
    model: str
    finish_reason: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int = 1
    latency_ms: float = 0.0
    degraded: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def log_fields(self) -> dict[str, Any]:
        """Safe to log: counts and identifiers only, never prompt or output text."""
        return {
            "provider": self.provider,
            "model": self.model,
            "finish_reason": self.finish_reason,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "attempts": self.attempts,
            "latency_ms": round(self.latency_ms, 2),
            "response_chars": len(self.text),
        }


class ModelClient(abc.ABC):
    """Base class. Subclasses implement :meth:`_invoke` only.

    Retry, timing and logging live in :meth:`complete` so every provider gets
    the same behaviour and no subclass can forget it.
    """

    provider_name: str = "base"

    def __init__(self, model: str, *, timeout: float = 60.0, max_retries: int = 3) -> None:
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries

    @abc.abstractmethod
    async def _invoke(self, request: ModelRequest) -> ModelResponse:
        """Make a single call. Raise ProviderError / ProviderTimeout on failure."""

    async def complete(self, request: ModelRequest) -> ModelResponse:
        from agentmesh.providers.retry import with_retries

        response = await with_retries(
            lambda: self._invoke(request),
            max_attempts=self.max_retries,
            label=f"{self.provider_name}.complete",
        )
        log.info("model.completed", **response.log_fields())
        return response

    async def aclose(self) -> None:
        """Release provider resources. Safe to call more than once."""
        return None

    def describe(self) -> dict[str, Any]:
        return {"provider": self.provider_name, "model": self.model}
