"""Model provider abstraction. Agents depend on ModelClient, never on an SDK."""

from agentmesh.providers.base import ModelClient, ModelRequest, ModelResponse
from agentmesh.providers.mock_client import MockModelClient
from agentmesh.providers.registry import (
    build_client,
    close_model_client,
    get_model_client,
    set_model_client,
)

__all__ = [
    "MockModelClient",
    "ModelClient",
    "ModelRequest",
    "ModelResponse",
    "build_client",
    "close_model_client",
    "get_model_client",
    "set_model_client",
]
