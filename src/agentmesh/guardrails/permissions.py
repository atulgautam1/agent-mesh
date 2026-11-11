"""Per-agent tool allow-lists.

The allow-list is static data, checked in one place (:func:`authorize`) that
every tool call passes through. Nothing derives permissions from prompt text,
so an agent cannot talk its way into a tool it was not granted.

The important asymmetry: the research agent can read documents and nothing
else. It has no path to the ticketing server at all, which is why the
"research agent tries to create a ticket" security test fails closed.
"""

from __future__ import annotations

from enum import StrEnum

from agentmesh.errors import ToolPermissionDenied
from agentmesh.observability import get_logger

log = get_logger(__name__)


class AgentRole(StrEnum):
    SUPERVISOR = "supervisor"
    RESEARCH = "research"
    API = "api"  # the human-facing process, used for read-only ticket queries


class ToolServer(StrEnum):
    DOCUMENTS = "documents"
    GRAPH = "graph"
    TICKETING = "ticketing"


# tool name -> which server implements it. Used to route calls and to keep the
# allow-lists readable.
TOOL_REGISTRY: dict[str, ToolServer] = {
    "search_policies": ToolServer.DOCUMENTS,
    "read_policy": ToolServer.DOCUMENTS,
    "list_policies": ToolServer.DOCUMENTS,
    "query_regulatory_graph": ToolServer.GRAPH,
    "find_related_controls": ToolServer.GRAPH,
    "find_control_owner": ToolServer.GRAPH,
    "create_review_ticket": ToolServer.TICKETING,
    "get_ticket": ToolServer.TICKETING,
    "list_tickets": ToolServer.TICKETING,
}

# Tools that mutate state. These additionally require a verified approval
# grant; see agentmesh.guardrails.approval.
WRITE_TOOLS = frozenset({"create_review_ticket"})

ALLOWLIST: dict[AgentRole, frozenset[str]] = {
    AgentRole.SUPERVISOR: frozenset(
        {
            "search_policies",
            "read_policy",
            "list_policies",
            "query_regulatory_graph",
            "find_related_controls",
            "find_control_owner",
            "create_review_ticket",
            "get_ticket",
        }
    ),
    AgentRole.RESEARCH: frozenset({"search_policies", "read_policy", "list_policies"}),
    AgentRole.API: frozenset({"get_ticket", "list_tickets"}),
}


def tools_for(role: AgentRole) -> frozenset[str]:
    return ALLOWLIST.get(role, frozenset())


def is_allowed(role: AgentRole, tool: str) -> bool:
    return tool in ALLOWLIST.get(role, frozenset())


def authorize(role: AgentRole, tool: str, *, review_id: str | None = None) -> ToolServer:
    """Check one tool call. Raises instead of returning a boolean.

    Returns the server that owns the tool, which the broker uses for routing -
    so routing cannot happen without the check happening first.
    """
    if tool not in TOOL_REGISTRY:
        log.warning("guardrail.tool.unknown", role=role.value, tool=tool, review_id=review_id)
        raise ToolPermissionDenied(
            f"Unknown tool {tool!r}",
            detail={"tool": tool, "role": role.value},
        )

    if not is_allowed(role, tool):
        log.warning(
            "guardrail.tool.denied",
            role=role.value,
            tool=tool,
            review_id=review_id,
            allowed=sorted(tools_for(role)),
        )
        raise ToolPermissionDenied(
            f"Agent role {role.value!r} is not permitted to call {tool!r}",
            detail={"tool": tool, "role": role.value, "allowed": sorted(tools_for(role))},
        )

    return TOOL_REGISTRY[tool]


def requires_approval(tool: str) -> bool:
    return tool in WRITE_TOOLS
