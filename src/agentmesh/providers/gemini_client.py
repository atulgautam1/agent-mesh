"""Google Gemini provider (google-genai SDK).

Gemini takes the system prompt as ``system_instruction`` on the config rather
than as a message, and supports native JSON output through
``response_mime_type``.
"""

from __future__ import annotations

import contextlib
import time

from agentmesh.errors import ConfigurationError, ProviderError, ProviderTimeout
from agentmesh.observability import get_logger
from agentmesh.providers.base import ModelClient, ModelRequest, ModelResponse

log = get_logger(__name__)


class GeminiClient(ModelClient):
    provider_name = "gemini"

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
                "AGENTMESH_GOOGLE_API_KEY is not set; "
                "set it or run with AGENTMESH_MODEL_PROVIDER=mock"
            )
        try:
            from google import genai
        except ImportError as exc:  # pragma: no cover
            raise ConfigurationError(f"google-genai package is not installed: {exc}") from exc

        self._genai = genai
        # timeout is milliseconds in the genai http options
        self._client = genai.Client(
            api_key=api_key,
            http_options={"timeout": int(timeout * 1000)},
        )

    async def _invoke(self, request: ModelRequest) -> ModelResponse:
        from google.genai import errors as genai_errors
        from google.genai import types as genai_types

        config_kwargs: dict = {
            "system_instruction": request.system,
            "max_output_tokens": request.max_output_tokens,
            "temperature": request.temperature,
        }
        if request.wants_json:
            config_kwargs["response_mime_type"] = "application/json"

        started = time.perf_counter()
        try:
            result = await self._client.aio.models.generate_content(
                model=self.model,
                contents=request.user,
                config=genai_types.GenerateContentConfig(**config_kwargs),
            )
        except genai_errors.ServerError as exc:
            raise ProviderError(
                "Gemini server error",
                detail={"provider": self.provider_name, "retryable": True},
            ) from exc
        except genai_errors.ClientError as exc:
            status = getattr(exc, "code", 400)
            raise ProviderError(
                f"Gemini rejected the request (HTTP {status})",
                detail={
                    "provider": self.provider_name,
                    "retryable": status == 429,
                    "status": status,
                },
            ) from exc
        except TimeoutError as exc:
            raise ProviderTimeout(
                f"Gemini request timed out after {self.timeout}s",
                detail={"provider": self.provider_name, "retryable": True},
            ) from exc

        latency_ms = (time.perf_counter() - started) * 1000
        text = result.text or ""
        usage = getattr(result, "usage_metadata", None)
        candidates = getattr(result, "candidates", None) or []
        finish = ""
        if candidates:
            raw_finish = getattr(candidates[0], "finish_reason", None)
            finish = getattr(raw_finish, "name", None) or str(raw_finish or "")

        return ModelResponse(
            text=text,
            provider=self.provider_name,
            model=self.model,
            finish_reason=finish,
            input_tokens=getattr(usage, "prompt_token_count", None),
            output_tokens=getattr(usage, "candidates_token_count", None),
            latency_ms=latency_ms,
        )

    async def aclose(self) -> None:
        close = getattr(self._client, "close", None)
        if close is not None:
            with contextlib.suppress(Exception):  # best effort on shutdown
                close()
