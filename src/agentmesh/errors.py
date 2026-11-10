"""Exception hierarchy.

The API layer maps these onto HTTP status codes in one place
(``agentmesh.api.main``), so handlers never build error payloads by hand.
"""

from __future__ import annotations


class AgentMeshError(Exception):
    """Base class for everything this application raises deliberately."""

    status_code = 500
    code = "internal_error"

    def __init__(self, message: str, *, detail: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


class ConfigurationError(AgentMeshError):
    code = "configuration_error"


class ValidationFailure(AgentMeshError):
    status_code = 422
    code = "validation_failed"


class NotFound(AgentMeshError):
    status_code = 404
    code = "not_found"


class Conflict(AgentMeshError):
    status_code = 409
    code = "conflict"


class SecurityViolation(AgentMeshError):
    """Raised when a guardrail refuses to let an operation continue."""

    status_code = 400
    code = "security_violation"


class ToolPermissionDenied(SecurityViolation):
    status_code = 403
    code = "tool_permission_denied"


class ApprovalRequired(AgentMeshError):
    status_code = 409
    code = "approval_required"


class ProviderError(AgentMeshError):
    status_code = 502
    code = "model_provider_error"


class ProviderTimeout(ProviderError):
    status_code = 504
    code = "model_provider_timeout"


class ToolInvocationError(AgentMeshError):
    status_code = 502
    code = "tool_invocation_failed"


class RemoteAgentError(AgentMeshError):
    status_code = 502
    code = "remote_agent_error"
