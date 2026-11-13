"""The research agent's A2A Agent Card.

Published at ``/.well-known/agent-card.json``. The supervisor resolves this
card before sending anything, so capability discovery is a real step rather
than a hardcoded URL plus an assumption.
"""

from __future__ import annotations

from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill

from agentmesh.config import get_settings

PROTOCOL_VERSION = "1.0"

SKILL_REGULATORY_RESEARCH = AgentSkill(
    id="regulatory_research",
    name="Regulatory research",
    description=(
        "Given compliance review topics, finds the applicable RBI and SEBI obligations in "
        "the indexed regulatory corpus and returns evidence-backed requirements, each "
        "citing the document and clause it came from."
    ),
    tags=["compliance", "regulatory", "rbi", "sebi", "research"],
    examples=[
        "What customer identification steps are mandatory at onboarding?",
        "What are the cyber incident reporting timelines for a regulated entity?",
        "How long must transaction records be retained?",
    ],
    input_modes=["application/json", "text/plain"],
    output_modes=["application/json"],
)


def build_agent_card(url: str | None = None) -> AgentCard:
    settings = get_settings()
    return AgentCard(
        name="regulatory-research-agent",
        description=(
            "Google ADK research agent for Indian financial services compliance. Reads the "
            "regulatory corpus through the document MCP server and returns structured, "
            "evidence-backed findings. Read-only: it cannot create tickets."
        ),
        version="0.4.0",
        provider=AgentProvider(
            organization="Agent Mesh",
            url="https://github.com/agentmesh/agent-mesh",
        ),
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        supported_interfaces=[
            AgentInterface(
                url=url or settings.research_agent_url,
                protocol_binding="JSONRPC",
                protocol_version=PROTOCOL_VERSION,
            )
        ],
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json"],
        skills=[SKILL_REGULATORY_RESEARCH],
    )
