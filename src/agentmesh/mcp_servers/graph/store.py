"""In-memory property graph over the synthetic regulatory relationships.

This is a stub with a real traversal implementation, not a lookup table. It
loads nodes and edges from ``data/graph/regulatory_graph.json`` and walks them,
which keeps the tool contract honest about what a graph backend would return.

Replacing it with Neo4j means implementing :class:`GraphStore`'s three query
methods against a driver. The agents never see this class - they see the MCP
tools - so the swap does not touch agent code.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from agentmesh.config import get_settings
from agentmesh.observability import get_logger

log = get_logger(__name__)

EDGE_HAS_REQUIREMENT = "HAS_REQUIREMENT"
EDGE_COVERED_BY = "COVERED_BY"
EDGE_OWNED_BY = "OWNED_BY"


@dataclass
class Node:
    id: str
    type: str
    name: str
    attributes: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "type": self.type, "name": self.name, **self.attributes}


@dataclass
class Edge:
    source: str
    type: str
    target: str


class GraphStore:
    """Adjacency-list graph with typed edges."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_settings().graph_file
        self.nodes: dict[str, Node] = {}
        self.out: dict[str, list[Edge]] = defaultdict(list)
        self.inbound: dict[str, list[Edge]] = defaultdict(list)
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            log.warning("graph.file_missing", path=str(self.path))
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))

        for raw in data.get("nodes", []):
            node_id = raw.get("id")
            if not node_id:
                continue
            attributes = {
                k: v for k, v in raw.items() if k not in {"id", "type", "name"} and v is not None
            }
            self.nodes[node_id] = Node(
                id=node_id,
                type=raw.get("type", "Unknown"),
                name=raw.get("name", node_id),
                attributes=attributes,
            )

        for raw in data.get("edges", []):
            src, tgt = raw.get("from"), raw.get("to")
            if not src or not tgt:
                continue
            if src not in self.nodes or tgt not in self.nodes:
                log.warning("graph.dangling_edge", source=src, target=tgt)
                continue
            edge = Edge(src, raw.get("type", "RELATED_TO"), tgt)
            self.out[src].append(edge)
            self.inbound[tgt].append(edge)

        log.info("graph.loaded", nodes=len(self.nodes), edges=sum(len(v) for v in self.out.values()))

    # -- lookups ------------------------------------------------------------

    def node(self, node_id: str) -> Node | None:
        return self.nodes.get(node_id)

    def nodes_of_type(self, node_type: str) -> list[Node]:
        return [n for n in self.nodes.values() if n.type == node_type]

    def resolve(self, term: str, *, node_type: str | None = None) -> list[Node]:
        """Find nodes by id, exact name, or substring/topic match.

        Agents pass loose terms ("kyc-onboarding", "retention", "REG-RBI-KYC"),
        so resolution is deliberately forgiving - but it only ever returns real
        nodes, never a guess.
        """
        needle = (term or "").strip().lower()
        if not needle:
            return []

        candidates = self.nodes.values() if node_type is None else self.nodes_of_type(node_type)
        exact = [n for n in candidates if n.id.lower() == needle or n.name.lower() == needle]
        if exact:
            return exact

        partial = [
            n
            for n in candidates
            if needle in n.id.lower()
            or needle in n.name.lower()
            or needle == str(n.attributes.get("topic", "")).lower()
            or needle == str(n.attributes.get("document_id", "")).lower()
        ]
        if partial:
            return partial

        # Last resort: token overlap on the node name.
        tokens = {t for t in needle.replace("-", " ").split() if len(t) > 3}
        if not tokens:
            return []
        return [n for n in candidates if tokens & set(n.name.lower().split())]

    def neighbours(self, node_id: str, edge_type: str, *, reverse: bool = False) -> list[Node]:
        edges = self.inbound[node_id] if reverse else self.out[node_id]
        picked = [e for e in edges if e.type == edge_type]
        keys = [e.source if reverse else e.target for e in picked]
        return [self.nodes[k] for k in keys if k in self.nodes]

    # -- traversals used by the tools ---------------------------------------

    def requirements_for(self, regulation_id: str) -> list[Node]:
        return self.neighbours(regulation_id, EDGE_HAS_REQUIREMENT)

    def controls_for(self, requirement_id: str) -> list[Node]:
        return self.neighbours(requirement_id, EDGE_COVERED_BY)

    def owners_for(self, control_id: str) -> list[Node]:
        return self.neighbours(control_id, EDGE_OWNED_BY)

    def regulations_for_requirement(self, requirement_id: str) -> list[Node]:
        return self.neighbours(requirement_id, EDGE_HAS_REQUIREMENT, reverse=True)

    def requirements_for_control(self, control_id: str) -> list[Node]:
        return self.neighbours(control_id, EDGE_COVERED_BY, reverse=True)

    def controls_for_owner(self, owner_id: str) -> list[Node]:
        return self.neighbours(owner_id, EDGE_OWNED_BY, reverse=True)

    def paths_from_regulation(self, regulation_id: str) -> list[dict[str, Any]]:
        """Regulation -> Requirement -> Control -> Owner, as flat rows."""
        rows: list[dict[str, Any]] = []
        for requirement in self.requirements_for(regulation_id):
            controls = self.controls_for(requirement.id)
            if not controls:
                rows.append(
                    {
                        "requirement": requirement.as_dict(),
                        "control": None,
                        "owners": [],
                        "coverage": "uncovered",
                    }
                )
                continue
            for control in controls:
                owners = self.owners_for(control.id)
                rows.append(
                    {
                        "requirement": requirement.as_dict(),
                        "control": control.as_dict(),
                        "owners": [o.as_dict() for o in owners],
                        "coverage": control.attributes.get("status", "unknown"),
                    }
                )
        return rows

    def stats(self) -> dict[str, int]:
        counts: dict[str, int] = defaultdict(int)
        for node in self.nodes.values():
            counts[node.type] += 1
        counts["edges"] = sum(len(v) for v in self.out.values())
        return dict(counts)


@lru_cache(maxsize=1)
def get_graph() -> GraphStore:
    return GraphStore()


def reset_graph() -> None:
    get_graph.cache_clear()
