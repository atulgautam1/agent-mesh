"""Application service: the only place that knows how the pieces fit together.

Routers call this; it calls the workflow, the repositories and the approval
signer. Keeping it in one class is what stops approval logic from being
duplicated across endpoints - there is exactly one function that mints a grant,
and exactly one that resumes a workflow.

The approval sequence, in order:

1. Confirm the review exists and is genuinely paused at the interrupt. A
   review that is not waiting cannot be approved, which is the first line of
   defence against a duplicate approval.
2. Record the human decision in ``approvals``.
3. Mint a signed grant bound to that review id.
4. Resume the graph with the grant in the resume payload.
5. The ticketing MCP server verifies the signature and spends the nonce.

Steps 3 to 5 are the chain a model cannot enter: it can influence what the
proposed ticket says, but not whether a grant exists.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from agentmesh.agents.supervisor.graph import SupervisorWorkflow
from agentmesh.api.schemas import (
    ApprovalRequest,
    CreateReviewRequest,
    DashboardStats,
    DecisionResponse,
    PendingApproval,
    RejectionRequest,
    ReviewAccepted,
    ReviewDetail,
    ReviewSummary,
)
from agentmesh.config import Settings, get_settings
from agentmesh.errors import Conflict, NotFound
from agentmesh.guardrails.approval import issue_grant
from agentmesh.guardrails.audit import AuditAction, audit
from agentmesh.models.common import TERMINAL_STATUSES, ApprovalDecision, ReviewStatus, Severity
from agentmesh.models.findings import ComplianceReport
from agentmesh.models.research import ResearchResult
from agentmesh.observability import get_logger, new_correlation_id
from agentmesh.storage.models import ReviewRow
from agentmesh.storage.repositories import (
    AuditRepository,
    ReviewRepository,
    TicketRepository,
    new_review_id,
)

log = get_logger(__name__)


def thread_for(review_id: str) -> str:
    """One LangGraph thread per review. Stable, so a restart finds it again."""
    return f"review::{review_id}"


class ReviewService:
    def __init__(
        self,
        *,
        workflow: SupervisorWorkflow,
        reviews: ReviewRepository | None = None,
        tickets: TicketRepository | None = None,
        audits: AuditRepository | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.workflow = workflow
        self.reviews = reviews or ReviewRepository()
        self.tickets = tickets or TicketRepository()
        self.audits = audits or AuditRepository()
        self.settings = settings or get_settings()

    # -- submission ----------------------------------------------------------

    async def submit(self, request: CreateReviewRequest) -> ReviewAccepted:
        """Create a review and run the workflow up to the interrupt."""
        review_id = new_review_id()
        thread_id = thread_for(review_id)
        correlation_id = new_correlation_id()

        self.reviews.create(
            review_id=review_id,
            thread_id=thread_id,
            document_id=request.document_id,
            document_title=request.document_title,
            requested_by=request.requested_by,
            jurisdiction=request.jurisdiction,
        )

        state = await self.workflow.start_review(
            review_id=review_id,
            thread_id=thread_id,
            correlation_id=correlation_id,
            document_id=request.document_id,
            document_title=request.document_title,
            document_text=request.document_text,
            instructions=request.instructions,
            requested_by=request.requested_by,
            jurisdiction=request.jurisdiction,
        )

        self._persist(review_id, state)
        report = state.get("report") or {}
        findings = report.get("findings") or []
        severity = report.get("highest_severity")
        awaiting = bool(state.get("__interrupt__")) or state.get("status") == (
            ReviewStatus.AWAITING_APPROVAL.value
        )

        return ReviewAccepted(
            review_id=review_id,
            status=ReviewStatus(state.get("status", ReviewStatus.RUNNING.value)),
            correlation_id=correlation_id,
            awaiting_approval=awaiting,
            finding_count=len(findings),
            highest_severity=Severity(severity) if severity else None,
            message=(
                "Review paused for human approval."
                if awaiting
                else state.get("error") or "Review finished without a ticket proposal."
            ),
        )

    # -- reads ------------------------------------------------------------------

    async def get(self, review_id: str) -> ReviewDetail:
        row = self.reviews.require(review_id)
        snapshot = await self.workflow.snapshot(row.thread_id)
        values: dict[str, Any] = dict(snapshot.values or {})
        awaiting = bool(snapshot.next) and bool(getattr(snapshot, "interrupts", ()) or ())

        report = _as_report(values.get("report") or row.report_json)
        research = _as_research(values.get("research") or row.research_json)

        return ReviewDetail(
            review_id=row.review_id,
            status=ReviewStatus(row.status),
            document_id=row.document_id,
            document_title=row.document_title or "",
            requested_by=row.requested_by or "",
            jurisdiction=row.jurisdiction or "IN",
            created_at=row.created_at,
            updated_at=row.updated_at,
            awaiting_approval=awaiting,
            highest_severity=Severity(row.highest_severity) if row.highest_severity else None,
            finding_count=row.finding_count,
            ticket_id=row.ticket_id,
            rejection_reason=row.rejection_reason,
            error=row.error,
            report=report,
            research=research,
            pending_ticket=values.get("pending_ticket") or row.pending_ticket_json,
            guardrail_events=values.get("guardrail_events") or row.guardrail_json or [],
            timeline=values.get("timeline") or [],
            pii_summary=values.get("pii_summary") or {},
        )

    def list_reviews(
        self, *, status: ReviewStatus | None = None, limit: int = 50, offset: int = 0
    ) -> list[ReviewSummary]:
        return [_summary(r) for r in self.reviews.list_reviews(status=status, limit=limit, offset=offset)]

    async def pending_approvals(self, *, limit: int = 50) -> list[PendingApproval]:
        """Reviews genuinely parked at the interrupt.

        The list is built from the checkpointer, not from the status column, so
        a row whose status is stale cannot make a review look approvable.
        """
        out: list[PendingApproval] = []
        for row in self.reviews.list_reviews(status=ReviewStatus.AWAITING_APPROVAL, limit=limit):
            payload = await self.workflow.pending_interrupt(row.thread_id)
            if payload is None:
                log.warning(
                    "review.status_drift",
                    review_id=row.review_id,
                    detail="row says awaiting_approval but no interrupt is pending",
                )
                continue
            proposal = payload.get("proposed_ticket") or {}
            out.append(
                PendingApproval(
                    review_id=row.review_id,
                    document_id=row.document_id,
                    document_title=row.document_title or "",
                    severity=Severity(proposal["severity"]) if proposal.get("severity") else None,
                    finding_count=payload.get("finding_count", 0),
                    requested_by=row.requested_by or "",
                    created_at=row.created_at,
                    research_degraded=bool(payload.get("research_degraded")),
                    guardrail_events=payload.get("guardrail_events") or [],
                    proposed_ticket=proposal,
                )
            )
        return out

    def stats(self) -> DashboardStats:
        counts = self.reviews.counts_by_status()
        return DashboardStats(
            total_reviews=sum(counts.values()),
            completed_reviews=counts.get(ReviewStatus.COMPLETED.value, 0),
            pending_approvals=counts.get(ReviewStatus.AWAITING_APPROVAL.value, 0),
            rejected_reviews=counts.get(ReviewStatus.REJECTED.value, 0),
            failed_reviews=counts.get(ReviewStatus.FAILED.value, 0)
            + counts.get(ReviewStatus.BLOCKED.value, 0),
            tickets_created=self.tickets.count(),
            by_status=counts,
        )

    def audit_trail(self, review_id: str | None = None, limit: int = 200):
        return self.audits.list_events(review_id=review_id, limit=limit)

    # -- decisions ----------------------------------------------------------------

    async def approve(self, review_id: str, request: ApprovalRequest) -> DecisionResponse:
        row = await self._require_waiting(review_id, ApprovalDecision.APPROVE, request.approved_by)

        self.reviews.record_decision(
            review_id,
            decision=ApprovalDecision.APPROVE.value,
            decided_by=request.approved_by,
            note=request.note or None,
        )
        grant = issue_grant(review_id, request.approved_by)
        self.reviews.record_decision(
            review_id,
            decision="grant_issued",
            decided_by=request.approved_by,
            nonce=grant.nonce,
        )
        audit(
            AuditAction.APPROVAL_GRANTED,
            review_id=review_id,
            actor=request.approved_by,
            detail={"nonce": grant.nonce, "note": (request.note or "")[:200]},
        )

        state = await self.workflow.resume(
            thread_id=row.thread_id,
            review_id=review_id,
            payload={
                "decision": ApprovalDecision.APPROVE.value,
                "approved_by": request.approved_by,
                "note": request.note,
                "grant": grant.model_dump(mode="json"),
            },
        )
        self._persist(review_id, state)

        status = ReviewStatus(state.get("status", ReviewStatus.FAILED.value))
        return DecisionResponse(
            review_id=review_id,
            status=status,
            decision=ApprovalDecision.APPROVE.value,
            decided_by=request.approved_by,
            ticket_id=state.get("ticket_id"),
            message=(
                f"Ticket {state.get('ticket_id')} created."
                if state.get("ticket_id")
                else state.get("error") or "Approved, but no ticket was created."
            ),
        )

    async def reject(self, review_id: str, request: RejectionRequest) -> DecisionResponse:
        row = await self._require_waiting(review_id, ApprovalDecision.REJECT, request.rejected_by)

        self.reviews.record_decision(
            review_id,
            decision=ApprovalDecision.REJECT.value,
            decided_by=request.rejected_by,
            note=request.reason,
        )
        audit(
            AuditAction.APPROVAL_REJECTED,
            review_id=review_id,
            actor=request.rejected_by,
            outcome="rejected",
            detail={"reason": request.reason[:200]},
        )

        # No grant is minted on rejection. There is nothing for the ticketing
        # server to accept even if the graph were somehow resumed again.
        state = await self.workflow.resume(
            thread_id=row.thread_id,
            review_id=review_id,
            payload={
                "decision": ApprovalDecision.REJECT.value,
                "approved_by": request.rejected_by,
                "note": request.reason,
            },
        )
        self._persist(review_id, state)

        return DecisionResponse(
            review_id=review_id,
            status=ReviewStatus(state.get("status", ReviewStatus.REJECTED.value)),
            decision=ApprovalDecision.REJECT.value,
            decided_by=request.rejected_by,
            ticket_id=None,
            message="Review rejected; no ticket was created.",
        )

    async def _require_waiting(
        self, review_id: str, decision: ApprovalDecision, actor: str
    ) -> ReviewRow:
        """Reject a decision on a review that is not parked at the interrupt."""
        row = self.reviews.require(review_id)

        if row.ticket_id:
            audit(
                AuditAction.APPROVAL_DENIED,
                review_id=review_id,
                actor=actor,
                outcome="duplicate",
                detail={"reason": "ticket_already_created", "ticket_id": row.ticket_id},
            )
            raise Conflict(
                "A ticket has already been created for this review",
                detail={"review_id": review_id, "ticket_id": row.ticket_id},
            )

        if ReviewStatus(row.status) in TERMINAL_STATUSES:
            audit(
                AuditAction.APPROVAL_DENIED,
                review_id=review_id,
                actor=actor,
                outcome="rejected",
                detail={"reason": "review_already_closed", "status": row.status},
            )
            raise Conflict(
                f"Review is already {row.status} and cannot be {decision.value}d",
                detail={"review_id": review_id, "status": row.status},
            )

        if not await self.workflow.is_waiting(row.thread_id):
            audit(
                AuditAction.APPROVAL_DENIED,
                review_id=review_id,
                actor=actor,
                outcome="rejected",
                detail={"reason": "not_awaiting_approval", "status": row.status},
            )
            raise Conflict(
                "This review is not waiting for a decision",
                detail={"review_id": review_id, "status": row.status},
            )

        return row

    # -- persistence -----------------------------------------------------------------

    def _persist(self, review_id: str, state: dict[str, Any]) -> None:
        """Mirror the workflow state into the read model."""
        report = state.get("report") or {}
        findings = report.get("findings") or []
        severity = report.get("highest_severity")

        status = state.get("status") or ReviewStatus.RUNNING.value
        if state.get("__interrupt__") and status == ReviewStatus.RUNNING.value:
            status = ReviewStatus.AWAITING_APPROVAL.value

        self.reviews.update(
            review_id,
            status=status,
            highest_severity=severity,
            finding_count=len(findings),
            ticket_id=state.get("ticket_id"),
            rejection_reason=state.get("rejection_reason"),
            error=state.get("error"),
            report_json=report if "findings" in report else None,
            research_json=state.get("research"),
            pending_ticket_json=state.get("pending_ticket"),
            guardrail_json=state.get("guardrail_events") or [],
            updated_at=datetime.now(UTC),
        )


def _summary(row: ReviewRow) -> ReviewSummary:
    return ReviewSummary(
        review_id=row.review_id,
        status=ReviewStatus(row.status),
        document_id=row.document_id,
        document_title=row.document_title or "",
        requested_by=row.requested_by or "",
        highest_severity=Severity(row.highest_severity) if row.highest_severity else None,
        finding_count=row.finding_count,
        ticket_id=row.ticket_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _as_report(data: dict | None) -> ComplianceReport | None:
    if not data or "findings" not in data:
        return None
    try:
        return ComplianceReport.model_validate(data)
    except Exception as exc:  # noqa: BLE001 - a stale row must not break the read path
        log.warning("review.report_unreadable", error=type(exc).__name__)
        return None


def _as_research(data: dict | None) -> ResearchResult | None:
    if not data:
        return None
    try:
        return ResearchResult.model_validate(data)
    except Exception as exc:  # noqa: BLE001
        log.warning("review.research_unreadable", error=type(exc).__name__)
        return None


def _not_found(review_id: str) -> NotFound:
    return NotFound(f"Review {review_id} not found", detail={"review_id": review_id})
