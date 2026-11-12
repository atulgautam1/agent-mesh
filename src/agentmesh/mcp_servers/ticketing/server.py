"""Ticketing MCP server: create_review_ticket, get_ticket, list_tickets.

This is the only server in the mesh that writes. Everything about it is built
around one question: can a model cause a ticket to be created without a human
having approved it?

The answer is no, because ``create_review_ticket`` refuses unless it is given
an approval grant that:

1. carries a valid HMAC signature over (review_id, nonce, approver, validity
   window), computed with a key the model never sees;
2. names the same review as the ticket payload;
3. has not expired;
4. carries a nonce that no existing ticket already holds - enforced by a
   UNIQUE constraint, so a replay loses the race rather than being
   double-checked in Python.

If any of those fails the call returns ``ok=false`` and an audit event is
written. The server does not consult a model about whether to proceed, and
there is no argument that disables the check.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field, ValidationError

from agentmesh.errors import Conflict, SecurityViolation
from agentmesh.guardrails.approval import verify_grant
from agentmesh.guardrails.audit import AuditAction, audit
from agentmesh.mcp_servers._contracts import ToolResult
from agentmesh.models.common import Severity
from agentmesh.models.tickets import ApprovalGrant, TicketCreateRequest, TicketStatus
from agentmesh.observability import configure_logging, get_logger
from agentmesh.storage.db import init_db
from agentmesh.storage.repositories import TicketRepository

log = get_logger(__name__)

server = MCPServer(
    name="agentmesh-ticketing",
    version="0.4.0",
    instructions=(
        "Creates and reads compliance review tickets. create_review_ticket requires a "
        "signed human approval grant and will refuse any call without one. There is no "
        "way to bypass that check from a prompt."
    ),
)

_tickets = TicketRepository()


class TicketCreated(ToolResult):
    ticket_id: str | None = None
    review_id: str | None = None
    severity: str | None = None
    status: str | None = None
    finding_count: int = 0
    evidence_citations: list[str] = Field(default_factory=list)
    approved_by: str | None = None
    created_at: str | None = None


class TicketView(ToolResult):
    ticket: dict | None = None


class TicketListing(ToolResult):
    count: int = 0
    total: int = 0
    tickets: list[dict] = Field(default_factory=list)


class _CreateArgs(BaseModel):
    """Validates the two structured arguments before anything else happens."""

    ticket: TicketCreateRequest
    grant: ApprovalGrant


@server.tool(
    description=(
        "Create a compliance review ticket. Requires a signed approval grant issued by "
        "the human approval endpoint; calls without a valid grant are refused and audited."
    )
)
def create_review_ticket(ticket: dict, approval_grant: dict) -> TicketCreated:
    """Write a ticket for an approved review.

    Args:
        ticket: TicketCreateRequest payload - the proposal the human approved.
        approval_grant: ApprovalGrant issued by POST /api/v1/reviews/{id}/approve.
    """
    try:
        args = _CreateArgs.model_validate({"ticket": ticket, "grant": approval_grant})
    except ValidationError as exc:
        issues = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()][:6]
        audit(
            AuditAction.TICKET_BLOCKED,
            review_id=(ticket or {}).get("review_id"),
            outcome="rejected",
            detail={"reason": "invalid_payload", "issues": issues},
        )
        return TicketCreated.failure(
            "invalid_payload",
            "The ticket payload or approval grant did not validate.",
            "; ".join(issues),
            review_id=(ticket or {}).get("review_id"),
        )

    request, grant = args.ticket, args.grant

    try:
        verify_grant(grant, expected_review_id=request.review_id)
    except SecurityViolation as exc:
        audit(
            AuditAction.TICKET_BLOCKED,
            review_id=request.review_id,
            actor=grant.approved_by or "unknown",
            outcome="denied",
            detail={"reason": exc.detail.get("reason", "invalid_grant")},
        )
        return TicketCreated.failure(
            "approval_invalid",
            exc.message,
            "A ticket can only be created with a grant issued by the approval endpoint.",
            review_id=request.review_id,
        )

    try:
        created = _tickets.create(
            request,
            approved_by=grant.approved_by,
            approval_nonce=grant.nonce,
            approved_at=grant.issued_at,
        )
    except Conflict as exc:
        audit(
            AuditAction.TICKET_BLOCKED,
            review_id=request.review_id,
            actor=grant.approved_by,
            outcome="duplicate",
            detail={
                "reason": "approval_nonce_already_used",
                "existing_ticket_id": exc.detail.get("existing_ticket_id"),
            },
        )
        return TicketCreated.failure(
            "duplicate_approval",
            exc.message,
            f"Existing ticket: {exc.detail.get('existing_ticket_id')}",
            review_id=request.review_id,
            ticket_id=exc.detail.get("existing_ticket_id"),
        )

    audit(
        AuditAction.TICKET_CREATED,
        review_id=request.review_id,
        actor=grant.approved_by,
        detail={
            "ticket_id": created.ticket_id,
            "severity": created.severity.value,
            "finding_count": len(created.findings),
            "nonce": grant.nonce,
        },
    )
    return TicketCreated(
        ticket_id=created.ticket_id,
        review_id=created.review_id,
        severity=created.severity.value,
        status=created.status.value,
        finding_count=len(created.findings),
        evidence_citations=created.evidence_citations,
        approved_by=created.approved_by,
        created_at=created.created_at.isoformat(),
    )


@server.tool(description="Fetch one ticket by id.")
def get_ticket(ticket_id: str) -> TicketView:
    """Read a ticket.

    Args:
        ticket_id: Identifier returned by create_review_ticket.
    """
    found = _tickets.get((ticket_id or "").strip())
    if found is None:
        return TicketView.failure(
            "ticket_not_found",
            f"No ticket with id {ticket_id!r}.",
            "Use list_tickets to see what exists.",
        )
    return TicketView(ticket=found.model_dump(mode="json"))


@server.tool(description="List tickets, optionally filtered by review, severity, status or text.")
def list_tickets(
    review_id: str | None = None,
    severity: str | None = None,
    status: str | None = None,
    query: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> TicketListing:
    """Search tickets.

    Args:
        review_id: Restrict to one review.
        severity: One of info, low, medium, high, critical.
        status: One of open, in_progress, closed.
        query: Free text matched against id, title, summary and document id.
        limit: Page size (1-100).
        offset: Page offset.
    """
    try:
        sev = Severity(severity) if severity else None
        stat = TicketStatus(status) if status else None
    except ValueError as exc:
        return TicketListing.failure("invalid_filter", str(exc), "Check severity and status values.")

    rows = _tickets.list_tickets(
        review_id=review_id,
        severity=sev,
        status=stat,
        query=query,
        limit=max(1, min(limit, 100)),
        offset=max(0, offset),
    )
    return TicketListing(
        count=len(rows),
        total=_tickets.count(),
        tickets=[t.model_dump(mode="json") for t in rows],
    )


def run() -> None:
    from agentmesh.config import get_settings
    from agentmesh.guardrails.audit import set_audit_sink
    from agentmesh.storage.repositories import DatabaseAuditSink

    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)
    init_db()
    # This process is where ticket.created and ticket.blocked originate, so it
    # needs the durable sink too. Without it those events would only ever reach
    # this subprocess's stderr, and the one decision most worth auditing would
    # be missing from the audit_events table.
    set_audit_sink(DatabaseAuditSink())
    log.info("mcp.ticketing.starting", db=str(settings.app_db_path))
    server.run("stdio")


if __name__ == "__main__":
    run()
