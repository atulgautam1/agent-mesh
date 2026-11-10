"""Compliance findings and the report the supervisor must produce."""

from __future__ import annotations

from pydantic import Field, computed_field, field_validator, model_validator

from agentmesh.models.common import EvidenceRef, Severity, StrictModel

# Computed on the report; stripped on input so a dumped report re-validates.
_COMPUTED_FIELDS = frozenset({"highest_severity", "severity_counts"})


class ComplianceFinding(StrictModel):
    finding_id: str = Field(min_length=1, max_length=40)
    title: str = Field(min_length=3, max_length=240)
    description: str = Field(min_length=10, max_length=4000)
    severity: Severity
    regulation: str = Field(default="", max_length=200)
    requirement_summary: str = Field(default="", max_length=2000)
    gap: str = Field(default="", max_length=2000)
    recommendation: str = Field(default="", max_length=2000)
    related_controls: list[str] = Field(default_factory=list, max_length=15)
    control_owners: list[str] = Field(default_factory=list, max_length=15)
    evidence: list[EvidenceRef] = Field(min_length=1, max_length=12)

    @field_validator("finding_id")
    @classmethod
    def _slug(cls, v: str) -> str:
        cleaned = "".join(ch for ch in v.upper() if ch.isalnum() or ch in "-_")
        if not cleaned:
            raise ValueError("finding_id must contain alphanumeric characters")
        return cleaned


class ComplianceReport(StrictModel):
    """The validated output of the findings-generation node.

    Two invariants are enforced here rather than left to the prompt:
    unique finding ids, and at least one evidence reference per finding
    (the latter via ``ComplianceFinding``).
    """

    review_id: str = Field(min_length=1, max_length=80)
    document_id: str = Field(min_length=1, max_length=200)
    executive_summary: str = Field(min_length=10, max_length=4000)
    findings: list[ComplianceFinding] = Field(default_factory=list, max_length=50)
    model_provider: str = Field(default="", max_length=40)
    model_name: str = Field(default="", max_length=120)
    research_degraded: bool = False
    caveats: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="before")
    @classmethod
    def _drop_computed(cls, data):
        """Allow a dumped report to be re-validated.

        ``highest_severity`` and ``severity_counts`` are computed fields, so
        they appear in ``model_dump`` output. The report round-trips through
        the LangGraph checkpoint, and ``extra="forbid"`` would otherwise reject
        its own serialised form on the way back in.
        """
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k not in _COMPUTED_FIELDS}
        return data

    @model_validator(mode="after")
    def _unique_ids(self) -> ComplianceReport:
        ids = [f.finding_id for f in self.findings]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate finding ids: {sorted(dupes)}")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def highest_severity(self) -> Severity | None:
        if not self.findings:
            return None
        return max((f.severity for f in self.findings), key=lambda s: s.rank)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def severity_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for f in self.findings:
            counts[f.severity.value] = counts.get(f.severity.value, 0) + 1
        return counts

    def all_evidence(self) -> list[EvidenceRef]:
        return [e for f in self.findings for e in f.evidence]
