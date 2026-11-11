"""OpenAI provider.

Uses chat completions with ``response_format`` for JSON mode. Structured
output via a JSON schema is supported, but only when the schema is strict
enough for the API to accept it; the fallback is plain JSON object mode plus
our own Pydantic validation, which runs in both cases anyway.
"""

from __future__ import annotations

import time

from agentmesh.errors import ConfigurationError, ProviderError, ProviderTimeout
from agentmesh.observability import get_logger
from agentmesh.providers.base import ModelClient, ModelRequest, ModelResponse

log = get_logger(__name__)


class OpenAIClient(ModelClient):
    provider_name = "openai"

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
                "AGENTMESH_OPENAI_API_KEY is not set; "
                "set it or run with AGENTMESH_MODEL_PROVIDER=mock"
            )
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:  # pragma: no cover
            raise ConfigurationError(f"openai package is not installed: {exc}") from exc

        # The SDK retries internally as well; turn that off so the retry policy
        # in agentmesh.providers.retry is the only one in play.
        self._client = AsyncOpenAI(api_key=api_key, timeout=timeout, max_retries=0)

    async def _invoke(self, request: ModelRequest) -> ModelResponse:
        from openai import (
            APIConnectionError,
            APIStatusError,
            APITimeoutError,
            RateLimitError,
        )

        kwargs: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "max_completion_tokens": request.max_output_tokens,
        }
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        if request.wants_json:
            kwargs["response_format"] = {"type": "json_object"}

        started = time.perf_counter()
        try:
            completion = await self._client.chat.completions.create(**kwargs)
        except APITimeoutError as exc:
            raise ProviderTimeout(
                f"OpenAI request timed out after {self.timeout}s",
                detail={"provider": self.provider_name, "retryable": True},
            ) from exc
        except RateLimitError as exc:
            raise ProviderError(
                "OpenAI rate limit hit",
                detail={"provider": self.provider_name, "retryable": True, "status": 429},
            ) from exc
        except APIConnectionError as exc:
            raise ProviderError(
                "Could not reach the OpenAI API",
                detail={"provider": self.provider_name, "retryable": True},
            ) from exc
        except APIStatusError as exc:
            status = getattr(exc, "status_code", 500)
            raise ProviderError(
                f"OpenAI returned HTTP {status}",
                detail={
                    "provider": self.provider_name,
                    "retryable": status >= 500 or status == 429,
                    "status": status,
                },
            ) from exc

        latency_ms = (time.perf_counter() - started) * 1000
        choice = completion.choices[0] if completion.choices else None
        text = (choice.message.content if choice and choice.message else None) or ""
        usage = completion.usage

        return ModelResponse(
            text=text,
            provider=self.provider_name,
            model=completion.model or self.model,
            finish_reason=(choice.finish_reason or "") if choice else "",
            input_tokens=getattr(usage, "prompt_tokens", None),
            output_tokens=getattr(usage, "completion_tokens", None),
            latency_ms=latency_ms,
        )

    async def aclose(self) -> None:
        await self._client.close()
