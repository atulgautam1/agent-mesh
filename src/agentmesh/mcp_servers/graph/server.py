"""Graph MCP server: query_regulatory_graph, find_related_controls, find_control_owner.

Answers "which controls cover this obligation, and who owns them" from the
synthetic control graph. Output is structured JSON only - this server returns
no free text that could carry an instruction, which is why it needs no
injection screening of its own.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field

from agentmesh.mcp_servers._contracts import ToolResult
from agentmesh.mcp_servers.graph.store import get_graph
from agentmesh.observability import configure_logging, get_logger

log = get_logger(__name__)

server = MCPServer(
    name="agentmesh-graph",
    version="0.4.0",
    instructions=(
        "Read-only traversal of the regulatory control graph: "
        "Regulation -> HAS_REQUIREMENT -> Requirement -> COVERED_BY -> Control -> "
        "OWNED_BY -> Owner. Returns structured JSON."
    ),
)

MAX_ROWS = 50


class GraphPath(BaseModel):
    requirement: dict | None = None
    control: dict | None = None
    owners: list[dict] = Field(default_factory=list)
    coverage: str = "unknown"


class GraphQueryResponse(ToolResult):
    term: str = ""
    matched_node: dict | None = None
    match_count: int = 0
    alternatives: list[dict] = Field(default_factory=list)
    paths: list[GraphPath] = Field(default_factory=list)
    uncovered_requirements: list[str] = Field(default_factory=list)


class RelatedControlsResponse(ToolResult):
    term: str = ""
    matched_node: dict | None = None
    controls: list[dict] = Field(default_factory=list)
    requirements: list[dict] = Field(default_factory=list)
    coverage_summary: dict[str, int] = Field(default_factory=dict)


class ControlOwnerResponse(ToolResult):
    term: str = ""
    matched_node: dict | None = None
    owners: list[dict] = Field(default_factory=list)
    controls_in_scope: list[dict] = Field(default_factory=list)


def _not_found(cls, term: str, node_type: str, hint_nodes: list[str]):
    return cls.failure(
        "node_not_found",
        f"Nothing in the graph matches {term!r}.",
        f"Known {node_type.lower()} ids include: {', '.join(hint_nodes[:8])}",
        term=term,
    )


@server.tool(
    description=(
        "Walk the graph from a regulation, requirement or topic and return the "
        "requirement -> control -> owner chain, flagging uncovered requirements."
    )
)
def query_regulatory_graph(term: str, limit: int = 20) -> GraphQueryResponse:
    """Traverse from a regulation or topic.

    Args:
        term: A regulation id, document id, requirement id, topic, or name fragment.
        limit: Maximum paths to return (1-50).
    """
    cleaned = (term or "").strip()
    if len(cleaned) < 2:
        return GraphQueryResponse.failure(
            "invalid_term",
            "Term must be at least 2 characters.",
            "Pass a regulation id, topic or requirement id.",
            term=cleaned,
        )

    graph = get_graph()
    matches = graph.resolve(cleaned)
    if not matches:
        return _not_found(
            GraphQueryResponse,
            cleaned,
            "Regulation",
            [n.id for n in graph.nodes_of_type("Regulation")],
        )

    primary = matches[0]
    bounded = max(1, min(limit, MAX_ROWS))

    if primary.type == "Regulation":
        rows = graph.paths_from_regulation(primary.id)
    elif primary.type == "Requirement":
        controls = graph.controls_for(primary.id)
        rows = (
            [
                {
                    "requirement": primary.as_dict(),
                    "control": c.as_dict(),
                    "owners": [o.as_dict() for o in graph.owners_for(c.id)],
                    "coverage": c.attributes.get("status", "unknown"),
                }
                for c in controls
            ]
            if controls
            else [
                {
                    "requirement": primary.as_dict(),
                    "control": None,
                    "owners": [],
                    "coverage": "uncovered",
                }
            ]
        )
    elif primary.type == "Control":
        rows = [
            {
                "requirement": r.as_dict(),
                "control": primary.as_dict(),
                "owners": [o.as_dict() for o in graph.owners_for(primary.id)],
                "coverage": primary.attributes.get("status", "unknown"),
            }
            for r in graph.requirements_for_control(primary.id)
        ]
    else:  # Owner
        rows = [
            {
                "requirement": None,
                "control": c.as_dict(),
                "owners": [primary.as_dict()],
                "coverage": c.attributes.get("status", "unknown"),
            }
            for c in graph.controls_for_owner(primary.id)
        ]

    paths = [GraphPath(**row) for row in rows[:bounded]]
    uncovered = sorted(
        {
            p.requirement["id"]
            for p in paths
            if p.requirement and (p.control is None or p.coverage == "gap")
        }
    )

    log.info(
        "tool.query_regulatory_graph",
        term=cleaned,
        matched=primary.id,
        node_type=primary.type,
        paths=len(paths),
    )
    return GraphQueryResponse(
        term=cleaned,
        matched_node=primary.as_dict(),
        match_count=len(matches),
        alternatives=[n.as_dict() for n in matches[1:6]],
        paths=paths,
        uncovered_requirements=uncovered,
    )


@server.tool(
    description=(
        "Find the controls that cover a requirement, regulation or topic, with "
        "their implementation status."
    )
)
def find_related_controls(term: str, include_gaps_only: bool = False) -> RelatedControlsResponse:
    """List controls related to a term.

    Args:
        term: A requirement id, regulation id, topic or control id.
        include_gaps_only: Return only controls whose status is 'gap' or 'partial'.
    """
    cleaned = (term or "").strip()
    if len(cleaned) < 2:
        return RelatedControlsResponse.failure(
            "invalid_term",
            "Term must be at least 2 characters.",
            "Pass a requirement id, regulation id or topic.",
            term=cleaned,
        )

    graph = get_graph()
    matches = graph.resolve(cleaned)
    if not matches:
        return _not_found(
            RelatedControlsResponse,
            cleaned,
            "Requirement",
            [n.id for n in graph.nodes_of_type("Requirement")],
        )

    primary = matches[0]
    requirements: list[dict] = []
    controls: dict[str, dict] = {}
    rows: list[dict] = []

    if primary.type == "Regulation":
        reqs = graph.requirements_for(primary.id)
    elif primary.type == "Requirement":
        reqs = [primary]
    elif primary.type == "Control":
        reqs = graph.requirements_for_control(primary.id)
        controls[primary.id] = primary.as_dict()
    else:
        reqs = []
        for control in graph.controls_for_owner(primary.id):
            controls[control.id] = control.as_dict()

    for requirement in reqs:
        requirements.append(requirement.as_dict())
        for control in graph.controls_for(requirement.id):
            entry = controls.setdefault(control.id, control.as_dict())
            covers = entry.setdefault("covers_requirements", [])
            if requirement.id not in covers:
                covers.append(requirement.id)

    for control_id, entry in controls.items():
        entry["owners"] = [o.as_dict() for o in graph.owners_for(control_id)]

    rows = list(controls.values())
    if include_gaps_only:
        rows = [c for c in rows if c.get("status") in {"gap", "partial"}]

    summary: dict[str, int] = {}
    for row in rows:
        status = str(row.get("status", "unknown"))
        summary[status] = summary.get(status, 0) + 1

    log.info(
        "tool.find_related_controls",
        term=cleaned,
        matched=primary.id,
        controls=len(rows),
        gaps_only=include_gaps_only,
    )
    return RelatedControlsResponse(
        term=cleaned,
        matched_node=primary.as_dict(),
        controls=rows[:MAX_ROWS],
        requirements=requirements[:MAX_ROWS],
        coverage_summary=summary,
    )


@server.tool(description="Find the accountable owner for a control, requirement or regulation.")
def find_control_owner(term: str) -> ControlOwnerResponse:
    """Resolve accountability.

    Args:
        term: A control id, requirement id, regulation id or topic.
    """
    cleaned = (term or "").strip()
    if len(cleaned) < 2:
        return ControlOwnerResponse.failure(
            "invalid_term",
            "Term must be at least 2 characters.",
            "Pass a control id or requirement id.",
            term=cleaned,
        )

    graph = get_graph()
    matches = graph.resolve(cleaned)
    if not matches:
        return _not_found(
            ControlOwnerResponse,
            cleaned,
            "Control",
            [n.id for n in graph.nodes_of_type("Control")],
        )

    primary = matches[0]
    controls: list = []
    if primary.type == "Control":
        controls = [primary]
    elif primary.type == "Requirement":
        controls = graph.controls_for(primary.id)
    elif primary.type == "Regulation":
        controls = [
            c for r in graph.requirements_for(primary.id) for c in graph.controls_for(r.id)
        ]
    elif primary.type == "Owner":
        return ControlOwnerResponse(
            term=cleaned,
            matched_node=primary.as_dict(),
            owners=[primary.as_dict()],
            controls_in_scope=[c.as_dict() for c in graph.controls_for_owner(primary.id)],
        )

    seen: dict[str, dict] = {}
    for control in controls:
        for owner in graph.owners_for(control.id):
            entry = seen.setdefault(owner.id, {**owner.as_dict(), "controls": []})
            if control.id not in entry["controls"]:
                entry["controls"].append(control.id)

    log.info(
        "tool.find_control_owner",
        term=cleaned,
        matched=primary.id,
        owners=len(seen),
    )
    return ControlOwnerResponse(
        term=cleaned,
        matched_node=primary.as_dict(),
        owners=list(seen.values()),
        controls_in_scope=[c.as_dict() for c in controls][:MAX_ROWS],
    )


def run() -> None:
    from agentmesh.config import get_settings

    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)
    log.info("mcp.graph.starting", graph_file=str(settings.graph_file))
    server.run("stdio")


if __name__ == "__main__":
    run()
