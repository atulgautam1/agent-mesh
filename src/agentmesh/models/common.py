"""Enums and value objects used across the whole system."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utcnow() -> datetime:
    return datetime.now(UTC)


class Severity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return _SEVERITY_RANK[self]


_SEVERITY_RANK = {
    Severity.INFO: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}


class ReviewStatus(StrEnum):
    RECEIVED = "received"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"  # stopped by a guardrail, never reached the model


TERMINAL_STATUSES = frozenset(
    {ReviewStatus.COMPLETED, ReviewStatus.REJECTED, ReviewStatus.FAILED, ReviewStatus.BLOCKED}
)


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class SourceKind(StrEnum):
    REGULATION = "regulation"
    INTERNAL_POLICY = "internal_policy"
    CONTROL_GRAPH = "control_graph"


class StrictModel(BaseModel):
    """Base for anything that may be populated from model output.

    ``extra="forbid"`` matters: a model that invents an extra field is a signal
    worth failing on rather than silently dropping.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class EvidenceRef(StrictModel):
    """A pointer back to the source text that supports a finding.

    Findings without at least one of these are rejected by
    ``ComplianceReport`` validation - that is the traceability requirement.
    """

    source_kind: SourceKind
    document_id: str = Field(min_length=1, max_length=200)
    title: str = Field(default="", max_length=300)
    clause: str | None = Field(default=None, max_length=120)
    page: int | None = Field(default=None, ge=1)
    quote: str = Field(default="", max_length=1200)
    retrieved_by: str = Field(default="", max_length=80, description="tool that produced this")

    @field_validator("quote")
    @classmethod
    def _collapse(cls, v: str) -> str:
        return " ".join(v.split())

    def citation(self) -> str:
        bits = [self.document_id]
        if self.clause:
            bits.append(f"clause {self.clause}")
        if self.page:
            bits.append(f"p.{self.page}")
        return ", ".join(bits)
