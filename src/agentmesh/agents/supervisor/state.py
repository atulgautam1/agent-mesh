"""The LangGraph state object for the supervisor.

Everything the workflow knows lives here, and it is all JSON-serialisable
because the checkpointer has to write it to SQLite and read it back in a
different process.

Note what is *not* here: no approval boolean. Whether a human approved is
carried by the signed grant that arrives in the resume payload and is verified
inside the ticketing server. A field in this dict could be written by any node;
a signature cannot be forged by one.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


def _merge_dicts(left: dict | None, right: dict | None) -> dict:
    return {**(left or {}), **(right or {})}


class SupervisorState(TypedDict, total=False):
    """State for one compliance review."""

    # -- identity -----------------------------------------------------------
    review_id: str
    thread_id: str
    correlation_id: str
    requested_by: str
    jurisdiction: str

    # -- the document under review -------------------------------------------
    document_id: str
    document_title: str
    document_text: str  # redacted; the original never enters state
    document_chars_original: int
    instructions: str  # screened and sanitised

    # -- workflow bookkeeping -------------------------------------------------
    status: str
    current_node: str
    failed_node: str
    error: str
    error_type: str
    attempts: Annotated[dict[str, int], _merge_dicts]

    # -- guardrail output -----------------------------------------------------
    pii_summary: dict[str, Any]
    guardrail_events: Annotated[list[dict[str, Any]], operator.add]
    timeline: Annotated[list[dict[str, Any]], operator.add]

    # -- agent and tool results ------------------------------------------------
    plan: dict[str, Any]
    research: dict[str, Any]
    policy_evidence: list[dict[str, Any]]
    graph_evidence: list[dict[str, Any]]
    report: dict[str, Any]

    # -- approval --------------------------------------------------------------
    pending_ticket: dict[str, Any]
    approval_decision: str
    approval_actor: str
    approval_note: str
    approval_grant: dict[str, Any]
    ticket_id: str
    rejection_reason: str


def initial_state(
    *,
    review_id: str,
    thread_id: str,
    correlation_id: str,
    document_id: str,
    document_title: str,
    document_text: str,
    instructions: str,
    requested_by: str,
    jurisdiction: str,
) -> SupervisorState:
    """Build the starting state.

    ``document_text`` here is still the raw upload. The redaction node replaces
    it before any prompt is built; nothing between START and that node sends
    text to a provider.
    """
    return SupervisorState(
        review_id=review_id,
        thread_id=thread_id,
        correlation_id=correlation_id,
        requested_by=requested_by,
        jurisdiction=jurisdiction,
        document_id=document_id,
        document_title=document_title,
        document_text=document_text,
        document_chars_original=len(document_text),
        instructions=instructions,
        status="received",
        attempts={},
        guardrail_events=[],
        timeline=[],
        policy_evidence=[],
        graph_evidence=[],
    )


def timeline_entry(node: str, detail: str = "", **fields: Any) -> dict[str, Any]:
    """One row for the UI's workflow trace. Log-safe by construction."""
    from agentmesh.models.common import utcnow

    entry = {"node": node, "at": utcnow().isoformat()}
    if detail:
        entry["detail"] = detail
    entry.update(fields)
    return entry
