"""Health and introspection endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from agentmesh.agents.a2a_client import ResearchAgentClient
from agentmesh.api.deps import get_broker_dep, get_research_client, settings_dep
from agentmesh.api.schemas import HealthResponse
from agentmesh.config import Settings
from agentmesh.guardrails.permissions import ALLOWLIST
from agentmesh.mcp_client.broker import ToolBroker

router = APIRouter(tags=["ops"])


@router.get("/health", response_model=HealthResponse, summary="Service health")
async def health(
    request: Request,
    settings: Settings = Depends(settings_dep),
    broker: ToolBroker = Depends(get_broker_dep),
    research: ResearchAgentClient = Depends(get_research_client),
) -> HealthResponse:
    """Report what the process can actually reach.

    Returns 200 even when a dependency is down - the body says which one. A
    degraded mesh still serves reads, and an orchestrator should look at the
    fields rather than at the status code alone.
    """
    from agentmesh import __version__
    from agentmesh.guardrails.pii import get_redactor

    model = request.app.state.model_client
    return HealthResponse(
        status="ok",
        version=__version__,
        environment=settings.environment,
        model_provider=model.provider_name,
        model_name=model.model,
        pii_engine=get_redactor().engine_name,
        mcp_sessions=broker.is_running,
        research_agent_reachable=await research.health(),
        checkpointer=request.app.state.workflow_ready,
    )


@router.get("/api/v1/tool-permissions", summary="Per-agent tool allow-lists")
async def tool_permissions() -> dict:
    """Expose the allow-list so the UI and the docs cannot drift from the code."""
    return {role.value: sorted(tools) for role, tools in ALLOWLIST.items()}
