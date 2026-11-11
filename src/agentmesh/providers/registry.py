"""Provider selection.

One function decides which client an agent gets. Agents never branch on
provider themselves.
"""

from __future__ import annotations

from typing import Any

from agentmesh.config import ProviderName, Settings, get_settings
from agentmesh.errors import ConfigurationError
from agentmesh.observability import get_logger
from agentmesh.providers.base import ModelClient
from agentmesh.providers.mock_client import MockModelClient

log = get_logger(__name__)


def build_client(provider: ProviderName | None = None, *, settings: Settings | None = None) -> ModelClient:
    """Construct a client for ``provider`` (defaults to the configured one)."""
    settings = settings or get_settings()
    name = provider or settings.model_provider

    if name == "mock":
        return MockModelClient()

    common: dict[str, Any] = {
        "timeout": settings.model_timeout_seconds,
        "max_retries": settings.model_max_retries,
    }

    if name == "openai":
        from agentmesh.providers.openai_client import OpenAIClient

        key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
        return OpenAIClient(settings.openai_model, key, **common)

    if name == "gemini":
        from agentmesh.providers.gemini_client import GeminiClient

        key = settings.google_api_key.get_secret_value() if settings.google_api_key else None
        return GeminiClient(settings.gemini_model, key, **common)

    if name == "anthropic":
        from agentmesh.providers.anthropic_client import AnthropicClient

        key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else None
        return AnthropicClient(settings.anthropic_model, key, **common)

    raise ConfigurationError(f"Unknown model provider {name!r}")


_client: ModelClient | None = None


def get_model_client() -> ModelClient:
    """Process-wide client. Providers keep a connection pool, so share one."""
    global _client
    if _client is None:
        _client = build_client()
        log.info("model.provider.selected", **_client.describe())
    return _client


def set_model_client(client: ModelClient | None) -> None:
    """Override the shared client. Used by tests and by the API lifespan."""
    global _client
    _client = client


async def close_model_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
