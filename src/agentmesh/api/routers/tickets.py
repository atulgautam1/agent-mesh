"""Ticket read endpoints.

Read-only by design. The API process cannot create a ticket: the only writer
is the ticketing MCP server, and it only writes when handed a valid approval
grant. There is deliberately no POST here.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from agentmesh.api.deps import get_tickets
from agentmesh.api.schemas import ErrorResponse, TicketListResponse
from agentmesh.errors import NotFound
from agentmesh.models.common import Severity
from agentmesh.models.tickets import Ticket, TicketStatus
from agentmesh.storage.repositories import TicketRepository

router = APIRouter(prefix="/api/v1/tickets", tags=["tickets"])


@router.get("", response_model=TicketListResponse, summary="List and search tickets")
async def list_tickets(
    review_id: str | None = Query(None),
    severity: Severity | None = Query(None),
    status: TicketStatus | None = Query(None),
    q: str | None = Query(None, max_length=200, description="Free-text search"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    tickets: TicketRepository = Depends(get_tickets),
) -> TicketListResponse:
    rows = tickets.list_tickets(
        review_id=review_id,
        severity=severity,
        status=status,
        query=q,
        limit=limit,
        offset=offset,
    )
    return TicketListResponse(count=len(rows), total=tickets.count(), tickets=rows)


@router.get(
    "/{ticket_id}",
    response_model=Ticket,
    summary="Get one ticket",
    responses={404: {"model": ErrorResponse, "description": "Ticket not found"}},
)
async def get_ticket(
    ticket_id: str,
    tickets: TicketRepository = Depends(get_tickets),
) -> Ticket:
    found = tickets.get(ticket_id)
    if found is None:
        raise NotFound(f"Ticket {ticket_id} not found", detail={"ticket_id": ticket_id})
    return found
