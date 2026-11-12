"""SQLAlchemy tables for tickets, reviews, approvals and the audit trail.

SQLite is the target. Two details matter for correctness rather than style:

* ``approval_nonce`` is UNIQUE on ``tickets``. That constraint, not a Python
  check, is what makes a duplicate approval unable to create a second ticket -
  two concurrent requests race to the same insert and one of them loses at the
  database level.
* ``reviews`` is a read model. The authoritative workflow state lives in the
  LangGraph checkpoint database; this table exists so the API can list and
  filter reviews without replaying checkpoints.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class ReviewRow(Base):
    """Read model for a compliance review."""

    __tablename__ = "reviews"

    review_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(80), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    document_id: Mapped[str] = mapped_column(String(200), index=True)
    document_title: Mapped[str] = mapped_column(String(300), default="")
    requested_by: Mapped[str] = mapped_column(String(120), default="")
    jurisdiction: Mapped[str] = mapped_column(String(40), default="IN")
    highest_severity: Mapped[str | None] = mapped_column(String(16), nullable=True)
    finding_count: Mapped[int] = mapped_column(Integer, default=0)
    ticket_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    report_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    research_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    pending_ticket_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    guardrail_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    approvals: Mapped[list[ApprovalRow]] = relationship(
        back_populates="review", cascade="all, delete-orphan", lazy="selectin"
    )


class ApprovalRow(Base):
    """One human decision on one review."""

    __tablename__ = "approvals"
    __table_args__ = (Index("ix_approvals_review_decision", "review_id", "decision"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str] = mapped_column(
        String(80), ForeignKey("reviews.review_id", ondelete="CASCADE"), index=True
    )
    decision: Mapped[str] = mapped_column(String(16))
    decided_by: Mapped[str] = mapped_column(String(120))
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    nonce: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    review: Mapped[ReviewRow] = relationship(back_populates="approvals")


class TicketRow(Base):
    """A created review ticket. Written only by the ticketing MCP server."""

    __tablename__ = "tickets"
    __table_args__ = (
        # The approval nonce is single use. This is the replay defence.
        UniqueConstraint("approval_nonce", name="uq_tickets_approval_nonce"),
        Index("ix_tickets_review_status", "review_id", "status"),
    )

    ticket_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    review_id: Mapped[str] = mapped_column(String(80), index=True)
    document_id: Mapped[str] = mapped_column(String(200), index=True)
    document_title: Mapped[str] = mapped_column(String(300), default="")
    title: Mapped[str] = mapped_column(String(240))
    summary: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(16), index=True)
    status: Mapped[str] = mapped_column(String(24), default="open", index=True)
    findings_json: Mapped[list] = mapped_column(JSON, default=list)
    evidence_json: Mapped[list] = mapped_column(JSON, default=list)
    assignees_json: Mapped[list] = mapped_column(JSON, default=list)
    requested_by: Mapped[str] = mapped_column(String(120), default="")
    approved_by: Mapped[str] = mapped_column(String(120), default="")
    approval_nonce: Mapped[str] = mapped_column(String(64))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class AuditRow(Base):
    """Durable record of security and approval decisions."""

    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_review_action", "review_id", "action"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(48), index=True)
    actor: Mapped[str] = mapped_column(String(120), default="system")
    outcome: Mapped[str] = mapped_column(String(24), default="ok")
    detail_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
