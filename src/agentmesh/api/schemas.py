"""Request and response models for the HTTP API.

Separate from the domain models on purpose: the API contract should be free to
change independently of the schemas the agents validate against, and response
models let us control exactly what leaves the process (no PII mapping, no
prompt text, no grant signatures).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agentmesh.models.common import ReviewStatus, Severity
from agentmesh.models.findings import ComplianceReport
from agentmesh.models.research import ResearchResult
from agentmesh.models.tickets import Ticket


class CreateReviewRequest(BaseModel):
    """JSON body for POST /api/v1/reviews.

    File uploads use the multipart variant of the same endpoint; both end up
    in the same service call.
    """

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    document_id: str = Field(min_length=1, max_length=200, examples=["int-kyc-policy-v3"])
    document_text: str = Field(
        min_length=20,
        max_length=400_000,
        description="Plain text of the document under review.",
    )
    document_title: str = Field(default="", max_length=300)
    instructions: str = Field(
        default="",
        max_length=4000,
        description="What the reviewer wants checked.",
        examples=["Check KYC, record retention and outsourcing obligations."],
    )
    requested_by: str = Field(default="unknown", max_length=120)
    jurisdiction: str = Field(default="IN", max_length=40)


class ReviewAccepted(BaseModel):
    review_id: str
    status: ReviewStatus
    correlation_id: str
    awaiting_approval: bool
    finding_count: int = 0
    highest_severity: Severity | None = None
    message: str = ""


class GuardrailEvent(BaseModel):
    channel: str
    verdict: str
    score: float
    rules: list[str] = Field(default_factory=list)
    hit_count: int = 0
    target: str = ""


class PendingApproval(BaseModel):
    """What a human needs in order to decide."""

    review_id: str
    document_id: str
    document_title: str = ""
    severity: Severity | None = None
    finding_count: int = 0
    requested_by: str = ""
    created_at: datetime | None = None
    research_degraded: bool = False
    guardrail_events: list[dict[str, Any]] = Field(default_factory=list)
    proposed_ticket: dict[str, Any] | None = None


class ReviewDetail(BaseModel):
    review_id: str
    status: ReviewStatus
    document_id: str
    document_title: str = ""
    requested_by: str = ""
    jurisdiction: str = "IN"
    created_at: datetime
    updated_at: datetime
    awaiting_approval: bool = False
    highest_severity: Severity | None = None
    finding_count: int = 0
    ticket_id: str | None = None
    rejection_reason: str | None = None
    error: str | None = None
    report: ComplianceReport | None = None
    research: ResearchResult | None = None
    pending_ticket: dict[str, Any] | None = None
    guardrail_events: list[dict[str, Any]] = Field(default_factory=list)
    timeline: list[dict[str, Any]] = Field(default_factory=list)
    pii_summary: dict[str, Any] = Field(default_factory=dict)


class ReviewSummary(BaseModel):
    review_id: str
    status: ReviewStatus
    document_id: str
    document_title: str = ""
    requested_by: str = ""
    highest_severity: Severity | None = None
    finding_count: int = 0
    ticket_id: str | None = None
    created_at: datetime
    updated_at: datetime


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    approved_by: str = Field(min_length=1, max_length=120, examples=["compliance.lead@example.com"])
    note: str = Field(default="", max_length=1000)


class RejectionRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    rejected_by: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=1000, examples=["Needs legal input first."])


class DecisionResponse(BaseModel):
    review_id: str
    status: ReviewStatus
    decision: str
    decided_by: str
    ticket_id: str | None = None
    message: str = ""


class TicketListResponse(BaseModel):
    count: int
    total: int
    tickets: list[Ticket] = Field(default_factory=list)


class AuditEvent(BaseModel):
    id: int
    review_id: str | None = None
    action: str
    actor: str
    outcome: str
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: str | None = None


class DashboardStats(BaseModel):
    total_reviews: int = 0
    completed_reviews: int = 0
    pending_approvals: int = 0
    rejected_reviews: int = 0
    failed_reviews: int = 0
    tickets_created: int = 0
    by_status: dict[str, int] = Field(default_factory=dict)


class HealthResponse(BaseModel):
    status: str
    version: str
    environment: str
    model_provider: str
    model_name: str
    pii_engine: str
    mcp_sessions: bool
    research_agent_reachable: bool
    checkpointer: bool


class ErrorResponse(BaseModel):
    """Every non-2xx response from this API has this shape."""

    error: str = Field(description="Machine-readable error code")
    message: str
    detail: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = None
