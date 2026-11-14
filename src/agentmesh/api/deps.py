"""Dependency wiring.

Long-lived objects (the broker's MCP sessions, the compiled graph and its
checkpointer, the provider client) are created once in the lifespan handler
and stashed on ``app.state``. Routers read them through these dependencies, so
nothing in a request handler constructs infrastructure.
"""

from __future__ import annotations

from fastapi import Request

from agentmesh.agents.a2a_client import ResearchAgentClient
from agentmesh.api.service import ReviewService
from agentmesh.config import Settings, get_settings
from agentmesh.mcp_client.broker import ToolBroker
from agentmesh.storage.repositories import TicketRepository


def get_service(request: Request) -> ReviewService:
    return request.app.state.service


def get_tickets(request: Request) -> TicketRepository:
    return request.app.state.tickets


def get_broker_dep(request: Request) -> ToolBroker:
    return request.app.state.broker


def get_research_client(request: Request) -> ResearchAgentClient:
    return request.app.state.research_client


def settings_dep() -> Settings:
    return get_settings()
