"""Inbound review request and the read model returned by the API."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from agentmesh.models.common import ReviewStatus, Severity, utcnow
from agentmesh.models.findings import ComplianceReport
from agentmesh.models.research import ResearchResult


class ReviewRequest(BaseModel):
    """What a caller submits to start a review."""

    model_config = ConfigDict(str_strip_whitespace=True)

    document_id: str = Field(min_length=1, max_length=200)
    document_title: str = Field(default="", max_length=300)
    document_text: str = Field(min_length=20, max_length=400_000)
    instructions: str = Field(default="", max_length=4000)
    requested_by: str = Field(default="unknown", max_length=120)
    jurisdiction: str = Field(default="IN", max_length=40)
    submitted_at: datetime = Field(default_factory=utcnow)


class ReviewSnapshot(BaseModel):
    """Everything the API knows about one review at a point in time."""

    review_id: str
    status: ReviewStatus
    document_id: str
    document_title: str = ""
    requested_by: str = ""
    created_at: datetime
    updated_at: datetime
    highest_severity: Severity | None = None
    report: ComplianceReport | None = None
    research: ResearchResult | None = None
    pending_ticket: dict | None = None
    ticket_id: str | None = None
    rejection_reason: str | None = None
    error: str | None = None
    guardrail_events: list[dict] = Field(default_factory=list)
    timeline: list[dict] = Field(default_factory=list)
