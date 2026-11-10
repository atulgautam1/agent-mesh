"""Contracts for the supervisor <-> research-agent conversation.

These models are the A2A payload schema. The supervisor serialises a
``ResearchRequest`` into the outgoing message and validates whatever comes
back against ``ResearchResult`` - a remote agent that returns something else
is treated as a failed delegation, not as data.
"""

from __future__ import annotations

from pydantic import Field, field_validator

from agentmesh.models.common import EvidenceRef, Severity, StrictModel


class ResearchTopic(StrictModel):
    """One regulatory question the supervisor wants answered."""

    topic_id: str = Field(min_length=1, max_length=60)
    question: str = Field(min_length=5, max_length=600)
    keywords: list[str] = Field(default_factory=list, max_length=12)
    regulator_hint: str | None = Field(default=None, max_length=40)

    @field_validator("keywords")
    @classmethod
    def _tidy(cls, v: list[str]) -> list[str]:
        seen: list[str] = []
        for kw in v:
            k = kw.strip().lower()
            if k and k not in seen:
                seen.append(k)
        return seen


class ResearchPlan(StrictModel):
    """Produced by the supervisor's planning node."""

    summary: str = Field(default="", max_length=1500)
    topics: list[ResearchTopic] = Field(min_length=1, max_length=8)
    graph_entities: list[str] = Field(default_factory=list, max_length=12)


class ResearchRequest(StrictModel):
    """The A2A request body."""

    review_id: str = Field(min_length=1, max_length=80)
    jurisdiction: str = Field(default="IN", max_length=40)
    document_summary: str = Field(default="", max_length=4000)
    topics: list[ResearchTopic] = Field(min_length=1, max_length=8)


class ResearchFinding(StrictModel):
    """One regulatory requirement the research agent located."""

    topic_id: str = Field(min_length=1, max_length=60)
    regulation: str = Field(min_length=1, max_length=200)
    requirement: str = Field(min_length=5, max_length=2000)
    obligation_level: str = Field(default="mandatory", max_length=40)
    suggested_severity: Severity = Severity.MEDIUM
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=10)


class ResearchResult(StrictModel):
    """The A2A response body."""

    review_id: str = Field(min_length=1, max_length=80)
    agent: str = Field(default="regulatory-research-agent", max_length=120)
    summary: str = Field(default="", max_length=4000)
    findings: list[ResearchFinding] = Field(default_factory=list, max_length=40)
    consulted_documents: list[str] = Field(default_factory=list, max_length=60)
    unresolved_topics: list[str] = Field(default_factory=list, max_length=20)
    degraded: bool = Field(
        default=False,
        description="True when the agent fell back to keyword-only research "
        "because the model provider was unavailable.",
    )
    notes: list[str] = Field(default_factory=list, max_length=20)
