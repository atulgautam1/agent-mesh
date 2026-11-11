"""Audit trail for security and approval decisions.

Two sinks, on purpose: structured logs (operational, ephemeral) and the
``audit_events`` table (durable, queryable, shown in the UI). The table is
what a reviewer looks at six months later to answer "who approved this ticket
and what did the guardrails say at the time".

Nothing written here may contain raw document text or PII. Callers pass
counts, rule ids, verdicts and fingerprints.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from agentmesh.observability import get_logger

log = get_logger(__name__)


class AuditAction(StrEnum):
    REVIEW_SUBMITTED = "review.submitted"
    PII_REDACTED = "pii.redacted"
    INJECTION_SCREENED = "injection.screened"
    INJECTION_BLOCKED = "injection.blocked"
    TOOL_INVOKED = "tool.invoked"
    TOOL_DENIED = "tool.denied"
    RESEARCH_DELEGATED = "research.delegated"
    RESEARCH_FAILED = "research.failed"
    OUTPUT_REJECTED = "output.rejected"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_REJECTED = "approval.rejected"
    APPROVAL_DENIED = "approval.denied"
    TICKET_CREATED = "ticket.created"
    TICKET_BLOCKED = "ticket.blocked"
    WORKFLOW_FAILED = "workflow.failed"


class AuditSink:
    """Interface so tests can capture events without touching the database."""

    def record(
        self,
        action: AuditAction,
        *,
        review_id: str | None = None,
        actor: str = "system",
        outcome: str = "ok",
        detail: dict[str, Any] | None = None,
    ) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class LoggingAuditSink(AuditSink):
    """Fallback sink used before the database is wired up (and in unit tests)."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def record(
        self,
        action: AuditAction,
        *,
        review_id: str | None = None,
        actor: str = "system",
        outcome: str = "ok",
        detail: dict[str, Any] | None = None,
    ) -> None:
        event = {
            "action": action.value,
            "review_id": review_id,
            "actor": actor,
            "outcome": outcome,
            "detail": detail or {},
        }
        self.events.append(event)
        log.info("audit", **event)


_sink: AuditSink = LoggingAuditSink()


def set_audit_sink(sink: AuditSink) -> None:
    """Swap the process-wide sink. Called once during API startup."""
    global _sink
    _sink = sink


def get_audit_sink() -> AuditSink:
    return _sink


def audit(
    action: AuditAction,
    *,
    review_id: str | None = None,
    actor: str = "system",
    outcome: str = "ok",
    detail: dict[str, Any] | None = None,
) -> None:
    """Record one decision. Never raises - auditing must not break a review."""
    try:
        _sink.record(action, review_id=review_id, actor=actor, outcome=outcome, detail=detail)
    except Exception as exc:  # noqa: BLE001
        log.error("audit.sink_failed", action=action.value, error=type(exc).__name__)
