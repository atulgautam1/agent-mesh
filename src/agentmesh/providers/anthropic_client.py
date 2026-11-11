"""Anthropic Claude provider.

Claude has no JSON-only response mode, so for structured requests we add an
explicit instruction and rely on the Pydantic validation that every caller
performs regardless of provider.
"""

from __future__ import annotations

import time

from agentmesh.errors import ConfigurationError, ProviderError, ProviderTimeout
from agentmesh.observability import get_logger
from agentmesh.providers.base import ModelClient, ModelRequest, ModelResponse

log = get_logger(__name__)

JSON_SUFFIX = (
    "\n\nRespond with a single JSON object and nothing else. "
    "Do not wrap it in a code fence and do not add commentary."
)


class AnthropicClient(ModelClient):
    provider_name = "anthropic"

    def __init__(
        self,
        model: str,
        api_key: str | None,
        *,
        timeout: float = 60.0,
        max_retries: int = 3,
    ) -> None:
        super().__init__(model, timeout=timeout, max_retries=max_retries)
        if not api_key:
            raise ConfigurationError(
                "AGENTMESH_ANTHROPIC_API_KEY is not set; "
                "set it or run with AGENTMESH_MODEL_PROVIDER=mock"
            )
        try:
            from anthropic import AsyncAnthropic
        except ImportError as exc:  # pragma: no cover
            raise ConfigurationError(f"anthropic package is not installed: {exc}") from exc

        self._client = AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=0)

    async def _invoke(self, request: ModelRequest) -> ModelResponse:
        from anthropic import (
            APIConnectionError,
            APIStatusError,
            APITimeoutError,
            RateLimitError,
        )

        system = request.system + (JSON_SUFFIX if request.wants_json else "")

        started = time.perf_counter()
        try:
            # No temperature: the v2 Messages API dropped the parameter. Our
            # requests are deterministic by intent (temperature 0), which is the
            # default behaviour here, so nothing is lost - but passing it would
            # be a TypeError against a real key.
            message = await self._client.messages.create(
                model=self.model,
                max_tokens=request.max_output_tokens,
                system=system,
                messages=[{"role": "user", "content": request.user}],
            )
        except APITimeoutError as exc:
            raise ProviderTimeout(
                f"Anthropic request timed out after {self.timeout}s",
                detail={"provider": self.provider_name, "retryable": True},
            ) from exc
        except RateLimitError as exc:
            raise ProviderError(
                "Anthropic rate limit hit",
                detail={"provider": self.provider_name, "retryable": True, "status": 429},
            ) from exc
        except APIConnectionError as exc:
            raise ProviderError(
                "Could not reach the Anthropic API",
                detail={"provider": self.provider_name, "retryable": True},
            ) from exc
        except APIStatusError as exc:
            status = getattr(exc, "status_code", 500)
            raise ProviderError(
                f"Anthropic returned HTTP {status}",
                detail={
                    "provider": self.provider_name,
                    "retryable": status >= 500 or status == 429,
                    "status": status,
                },
            ) from exc

        latency_ms = (time.perf_counter() - started) * 1000
        # content is a union of block types; only text blocks carry .text.
        text = "".join(
            getattr(block, "text", "")
            for block in message.content
            if getattr(block, "type", "") == "text"
        )
        usage = message.usage

        return ModelResponse(
            text=text,
            provider=self.provider_name,
            model=message.model or self.model,
            finish_reason=message.stop_reason or "",
            input_tokens=getattr(usage, "input_tokens", None),
            output_tokens=getattr(usage, "output_tokens", None),
            latency_ms=latency_ms,
        )

    async def aclose(self) -> None:
        await self._client.close()
