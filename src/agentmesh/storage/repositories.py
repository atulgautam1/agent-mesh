"""Data access for reviews, tickets, approvals and audit events.

Repositories own the SQL. Nothing above this layer builds a query, and nothing
below it knows about HTTP or LangGraph.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentmesh.errors import Conflict, NotFound
from agentmesh.guardrails.audit import AuditAction, AuditSink
from agentmesh.models.common import ReviewStatus, Severity
from agentmesh.models.tickets import Ticket, TicketCreateRequest, TicketStatus
from agentmesh.observability import get_logger
from agentmesh.storage.db import session_scope
from agentmesh.storage.models import ApprovalRow, AuditRow, ReviewRow, TicketRow

log = get_logger(__name__)


def new_review_id() -> str:
    return f"rev_{uuid.uuid4().hex[:12]}"


def new_ticket_id() -> str:
    return f"CR-{uuid.uuid4().hex[:8].upper()}"


class ReviewRepository:
    """Read model for reviews. Authoritative workflow state is the checkpoint."""

    def create(
        self,
        *,
        review_id: str,
        thread_id: str,
        document_id: str,
        document_title: str,
        requested_by: str,
        jurisdiction: str = "IN",
        status: ReviewStatus = ReviewStatus.RECEIVED,
    ) -> ReviewRow:
        with session_scope() as session:
            row = ReviewRow(
                review_id=review_id,
                thread_id=thread_id,
                status=status.value,
                document_id=document_id,
                document_title=document_title,
                requested_by=requested_by,
                jurisdiction=jurisdiction,
            )
            session.add(row)
            session.flush()
            session.expunge(row)
            return row

    def update(self, review_id: str, **fields: Any) -> ReviewRow:
        with session_scope() as session:
            row = session.get(ReviewRow, review_id)
            if row is None:
                raise NotFound(f"Review {review_id} not found")
            for key, value in fields.items():
                if isinstance(value, ReviewStatus | Severity):
                    value = value.value
                setattr(row, key, value)
            row.updated_at = datetime.now(UTC)
            session.flush()
            session.expunge(row)
            return row

    def get(self, review_id: str) -> ReviewRow | None:
        with session_scope() as session:
            row = session.get(ReviewRow, review_id)
            if row is not None:
                session.expunge(row)
            return row

    def require(self, review_id: str) -> ReviewRow:
        row = self.get(review_id)
        if row is None:
            raise NotFound(f"Review {review_id} not found", detail={"review_id": review_id})
        return row

    def list_reviews(
        self,
        *,
        status: ReviewStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ReviewRow]:
        with session_scope() as session:
            stmt = select(ReviewRow).order_by(ReviewRow.created_at.desc())
            if status is not None:
                stmt = stmt.where(ReviewRow.status == status.value)
            rows = list(session.scalars(stmt.limit(limit).offset(offset)))
            for row in rows:
                session.expunge(row)
            return rows

    def counts_by_status(self) -> dict[str, int]:
        with session_scope() as session:
            stmt = select(ReviewRow.status, func.count()).group_by(ReviewRow.status)
            return dict(session.execute(stmt).all())

    # -- approvals ----------------------------------------------------------

    def record_decision(
        self,
        review_id: str,
        *,
        decision: str,
        decided_by: str,
        note: str | None = None,
        nonce: str | None = None,
    ) -> ApprovalRow:
        with session_scope() as session:
            if session.get(ReviewRow, review_id) is None:
                raise NotFound(f"Review {review_id} not found")
            row = ApprovalRow(
                review_id=review_id,
                decision=decision,
                decided_by=decided_by,
                note=note,
                nonce=nonce,
            )
            session.add(row)
            session.flush()
            session.expunge(row)
            return row

    def decisions_for(self, review_id: str) -> list[ApprovalRow]:
        with session_scope() as session:
            rows = list(
                session.scalars(
                    select(ApprovalRow)
                    .where(ApprovalRow.review_id == review_id)
                    .order_by(ApprovalRow.decided_at)
                )
            )
            for row in rows:
                session.expunge(row)
            return rows


class TicketRepository:
    """Ticket writes. Used by the ticketing MCP server, read by the API."""

    def create(
        self,
        request: TicketCreateRequest,
        *,
        approved_by: str,
        approval_nonce: str,
        approved_at: datetime | None = None,
        session: Session | None = None,
    ) -> Ticket:
        """Insert a ticket.

        Raises :class:`Conflict` if ``approval_nonce`` has already been spent.
        The check is the UNIQUE constraint, not a prior SELECT, so two
        concurrent calls cannot both succeed.
        """
        ticket = Ticket(
            ticket_id=new_ticket_id(),
            review_id=request.review_id,
            document_id=request.document_id,
            document_title=request.document_title,
            title=request.title,
            summary=request.summary,
            severity=request.severity,
            status=TicketStatus.OPEN,
            findings=request.findings,
            evidence_citations=request.evidence_citations(),
            assignees=request.assignees,
            requested_by=request.requested_by,
            approved_by=approved_by,
            approval_nonce=approval_nonce,
            approved_at=approved_at or datetime.now(UTC),
        )

        row = TicketRow(
            ticket_id=ticket.ticket_id,
            review_id=ticket.review_id,
            document_id=ticket.document_id,
            document_title=ticket.document_title,
            title=ticket.title,
            summary=ticket.summary,
            severity=ticket.severity.value,
            status=ticket.status.value,
            findings_json=[f.model_dump(mode="json") for f in ticket.findings],
            evidence_json=ticket.evidence_citations,
            assignees_json=ticket.assignees,
            requested_by=ticket.requested_by,
            approved_by=ticket.approved_by,
            approval_nonce=ticket.approval_nonce,
            approved_at=ticket.approved_at,
            created_at=ticket.created_at,
        )

        try:
            if session is not None:
                session.add(row)
                session.flush()
            else:
                with session_scope() as scoped:
                    scoped.add(row)
                    scoped.flush()
        except IntegrityError as exc:
            existing = self.get_by_nonce(approval_nonce)
            log.warning(
                "ticket.duplicate_nonce",
                review_id=request.review_id,
                nonce=approval_nonce,
                existing_ticket=existing.ticket_id if existing else None,
            )
            raise Conflict(
                "A ticket has already been created for this approval",
                detail={
                    "review_id": request.review_id,
                    "existing_ticket_id": existing.ticket_id if existing else None,
                    "reason": "approval_nonce_already_used",
                },
            ) from exc

        log.info(
            "ticket.created",
            ticket_id=ticket.ticket_id,
            review_id=ticket.review_id,
            severity=ticket.severity.value,
            findings=len(ticket.findings),
        )
        return ticket

    def get(self, ticket_id: str) -> Ticket | None:
        with session_scope() as session:
            row = session.get(TicketRow, ticket_id)
            return _to_ticket(row) if row else None

    def get_by_nonce(self, nonce: str) -> Ticket | None:
        with session_scope() as session:
            row = session.scalar(select(TicketRow).where(TicketRow.approval_nonce == nonce))
            return _to_ticket(row) if row else None

    def list_tickets(
        self,
        *,
        review_id: str | None = None,
        severity: Severity | None = None,
        status: TicketStatus | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Ticket]:
        with session_scope() as session:
            stmt = select(TicketRow).order_by(TicketRow.created_at.desc())
            if review_id:
                stmt = stmt.where(TicketRow.review_id == review_id)
            if severity:
                stmt = stmt.where(TicketRow.severity == severity.value)
            if status:
                stmt = stmt.where(TicketRow.status == status.value)
            if query:
                like = f"%{query.strip()}%"
                stmt = stmt.where(
                    TicketRow.title.ilike(like)
                    | TicketRow.summary.ilike(like)
                    | TicketRow.document_id.ilike(like)
                    | TicketRow.ticket_id.ilike(like)
                )
            return [_to_ticket(r) for r in session.scalars(stmt.limit(limit).offset(offset))]

    def count(self) -> int:
        with session_scope() as session:
            return int(session.scalar(select(func.count()).select_from(TicketRow)) or 0)

    def set_status(self, ticket_id: str, status: TicketStatus) -> Ticket:
        with session_scope() as session:
            row = session.get(TicketRow, ticket_id)
            if row is None:
                raise NotFound(f"Ticket {ticket_id} not found")
            row.status = status.value
            session.flush()
            return _to_ticket(row)


class DatabaseAuditSink(AuditSink):
    """Writes audit events to ``audit_events`` in addition to the log stream."""

    def record(
        self,
        action: AuditAction,
        *,
        review_id: str | None = None,
        actor: str = "system",
        outcome: str = "ok",
        detail: dict[str, Any] | None = None,
    ) -> None:
        log.info(
            "audit",
            action=action.value,
            review_id=review_id,
            actor=actor,
            outcome=outcome,
            detail=detail or {},
        )
        with session_scope() as session:
            session.add(
                AuditRow(
                    review_id=review_id,
                    action=action.value,
                    actor=actor,
                    outcome=outcome,
                    detail_json=detail or {},
                )
            )


class AuditRepository:
    def list_events(self, *, review_id: str | None = None, limit: int = 200) -> list[dict]:
        with session_scope() as session:
            stmt = select(AuditRow).order_by(AuditRow.created_at.desc()).limit(limit)
            if review_id:
                stmt = stmt.where(AuditRow.review_id == review_id)
            return [
                {
                    "id": r.id,
                    "review_id": r.review_id,
                    "action": r.action,
                    "actor": r.actor,
                    "outcome": r.outcome,
                    "detail": r.detail_json or {},
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in session.scalars(stmt)
            ]


def _to_ticket(row: TicketRow) -> Ticket:
    return Ticket(
        ticket_id=row.ticket_id,
        review_id=row.review_id,
        document_id=row.document_id,
        document_title=row.document_title or "",
        title=row.title,
        summary=row.summary,
        severity=Severity(row.severity),
        status=TicketStatus(row.status),
        findings=row.findings_json or [],
        evidence_citations=row.evidence_json or [],
        assignees=row.assignees_json or [],
        requested_by=row.requested_by or "",
        approved_by=row.approved_by or "",
        approval_nonce=row.approval_nonce or "",
        approved_at=row.approved_at,
        created_at=row.created_at,
    )
