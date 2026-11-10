"""Ticket schemas plus the signed approval grant that gates ticket writes."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from agentmesh.models.common import Severity, StrictModel, utcnow
from agentmesh.models.findings import ComplianceFinding


class TicketStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    CLOSED = "closed"


class ApprovalGrant(BaseModel):
    """Proof that a human approved one specific review.

    Minted by the API after a human calls the approve endpoint, signed with a
    secret the LLM never sees, and verified inside the ticketing MCP server.
    A model can emit text that *looks* like a grant; it cannot produce a valid
    signature, and the nonce is single-use.
    """

    model_config = ConfigDict(extra="forbid")

    review_id: str
    nonce: str
    approved_by: str
    issued_at: datetime
    expires_at: datetime
    signature: str


class TicketCreateRequest(StrictModel):
    """Payload handed to the ticketing MCP server.

    Built by the supervisor before the interrupt and shown verbatim to the
    human approver, so what is approved is what gets written.
    """

    review_id: str = Field(min_length=1, max_length=80)
    document_id: str = Field(min_length=1, max_length=200)
    document_title: str = Field(default="", max_length=300)
    title: str = Field(min_length=5, max_length=240)
    summary: str = Field(min_length=10, max_length=4000)
    severity: Severity
    findings: list[ComplianceFinding] = Field(min_length=1, max_length=50)
    assignees: list[str] = Field(default_factory=list, max_length=10)
    requested_by: str = Field(default="unknown", max_length=120)

    def evidence_citations(self) -> list[str]:
        out: list[str] = []
        for f in self.findings:
            for e in f.evidence:
                c = e.citation()
                if c not in out:
                    out.append(c)
        return out


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: str
    review_id: str
    document_id: str
    document_title: str = ""
    title: str
    summary: str
    severity: Severity
    status: TicketStatus = TicketStatus.OPEN
    findings: list[ComplianceFinding] = Field(default_factory=list)
    evidence_citations: list[str] = Field(default_factory=list)
    assignees: list[str] = Field(default_factory=list)
    requested_by: str = ""
    approved_by: str = ""
    approval_nonce: str = ""
    approved_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)
