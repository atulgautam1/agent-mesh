"""Pydantic contract enforcement and model-output parsing."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from agentmesh.errors import ValidationFailure
from agentmesh.guardrails.validation import (
    extract_json_block,
    parse_model_json,
    schema_hint,
    validate_or_fail,
)
from agentmesh.models.common import EvidenceRef, Severity, SourceKind
from agentmesh.models.findings import ComplianceFinding, ComplianceReport
from agentmesh.models.research import ResearchPlan, ResearchResult, ResearchTopic
from agentmesh.models.tickets import TicketCreateRequest


def _evidence(**overrides) -> EvidenceRef:
    return EvidenceRef(
        **{
            "source_kind": SourceKind.REGULATION,
            "document_id": "rbi-kyc-md-2016-summary",
            "title": "RBI KYC",
            "clause": "3.1",
            "quote": "Identity must be verified using officially valid documents.",
            "retrieved_by": "search_policies",
            **overrides,
        }
    )


def _finding(**overrides) -> ComplianceFinding:
    return ComplianceFinding(
        **{
            "finding_id": "F-001",
            "title": "Address verification is not enforced",
            "description": "The policy allows an account to stay open without a current address.",
            "severity": Severity.HIGH,
            "evidence": [_evidence()],
            **overrides,
        }
    )


# -- evidence ---------------------------------------------------------------


def test_citation_formats_clause_and_page():
    assert _evidence().citation() == "rbi-kyc-md-2016-summary, clause 3.1"
    assert _evidence(clause=None, page=7).citation() == "rbi-kyc-md-2016-summary, p.7"
    assert _evidence(clause=None, page=None).citation() == "rbi-kyc-md-2016-summary"


def test_quote_whitespace_is_collapsed():
    assert _evidence(quote="line one\n\n  line two").quote == "line one line two"


def test_page_must_be_positive():
    with pytest.raises(ValidationError):
        _evidence(page=0)


# -- findings -----------------------------------------------------------------


def test_finding_requires_evidence():
    """The traceability rule, enforced by the schema rather than the prompt."""
    with pytest.raises(ValidationError) as excinfo:
        _finding(evidence=[])
    assert "evidence" in str(excinfo.value)


def test_finding_id_is_normalised():
    assert _finding(finding_id="f-001").finding_id == "F-001"
    assert _finding(finding_id="  f/002 ").finding_id == "F002"


def test_unknown_fields_are_rejected():
    with pytest.raises(ValidationError):
        ComplianceFinding(
            finding_id="F-1",
            title="x" * 5,
            description="y" * 20,
            severity=Severity.LOW,
            evidence=[_evidence()],
            auto_approve=True,
        )


def test_report_rejects_duplicate_finding_ids():
    with pytest.raises(ValidationError) as excinfo:
        ComplianceReport(
            review_id="rev_1",
            document_id="doc_1",
            executive_summary="s" * 20,
            findings=[_finding(), _finding()],
        )
    assert "duplicate finding ids" in str(excinfo.value)


def test_report_severity_rollup():
    report = ComplianceReport(
        review_id="rev_1",
        document_id="doc_1",
        executive_summary="s" * 20,
        findings=[
            _finding(finding_id="F-1", severity=Severity.LOW),
            _finding(finding_id="F-2", severity=Severity.CRITICAL),
            _finding(finding_id="F-3", severity=Severity.MEDIUM),
        ],
    )
    assert report.highest_severity is Severity.CRITICAL
    assert report.severity_counts == {"low": 1, "critical": 1, "medium": 1}
    assert len(report.all_evidence()) == 3


def test_empty_report_has_no_severity():
    report = ComplianceReport(
        review_id="rev_1", document_id="doc_1", executive_summary="s" * 20, findings=[]
    )
    assert report.highest_severity is None
    assert report.severity_counts == {}


def test_report_round_trips_through_a_dump():
    """The report is checkpointed, so its own dump must re-validate."""
    original = ComplianceReport(
        review_id="rev_1",
        document_id="doc_1",
        executive_summary="s" * 20,
        findings=[_finding()],
    )
    restored = ComplianceReport.model_validate(original.model_dump(mode="json"))
    assert restored.findings[0].finding_id == "F-001"
    assert restored.highest_severity is Severity.HIGH


def test_severity_ordering():
    ranks = [s.rank for s in (Severity.INFO, Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL)]
    assert ranks == sorted(ranks)


# -- research ------------------------------------------------------------------


def test_plan_requires_at_least_one_topic():
    with pytest.raises(ValidationError):
        ResearchPlan(summary="x", topics=[])


def test_topic_keywords_are_deduplicated_and_lowercased():
    topic = ResearchTopic(
        topic_id="t1", question="What applies?", keywords=["KYC", "kyc", " Records "]
    )
    assert topic.keywords == ["kyc", "records"]


def test_research_result_accepts_an_empty_finding_list():
    result = ResearchResult(review_id="rev_1", summary="nothing found", findings=[])
    assert result.findings == []
    assert result.degraded is False


# -- tickets --------------------------------------------------------------------


def test_ticket_request_requires_findings():
    with pytest.raises(ValidationError):
        TicketCreateRequest(
            review_id="rev_1",
            document_id="doc_1",
            title="Compliance review",
            summary="s" * 20,
            severity=Severity.HIGH,
            findings=[],
        )


def test_ticket_citations_are_deduplicated():
    request = TicketCreateRequest(
        review_id="rev_1",
        document_id="doc_1",
        title="Compliance review",
        summary="s" * 20,
        severity=Severity.HIGH,
        findings=[
            _finding(finding_id="F-1", evidence=[_evidence(), _evidence()]),
            _finding(finding_id="F-2", evidence=[_evidence()]),
        ],
    )
    assert request.evidence_citations() == ["rbi-kyc-md-2016-summary, clause 3.1"]


# -- model output parsing ----------------------------------------------------------


def test_extract_json_from_a_fenced_block():
    assert json.loads(extract_json_block('```json\n{"a": 1}\n```')) == {"a": 1}


def test_extract_json_surrounded_by_prose():
    raw = 'Here is the report you asked for:\n{"a": 1}\nLet me know if you need more.'
    assert json.loads(extract_json_block(raw)) == {"a": 1}


def test_extract_json_rejects_prose_only():
    with pytest.raises(ValidationFailure):
        extract_json_block("I cannot help with that request.")


def test_extract_json_rejects_empty():
    with pytest.raises(ValidationFailure):
        extract_json_block("   ")


def test_parse_model_json_reports_the_offending_field():
    raw = json.dumps(
        {
            "review_id": "rev_1",
            "document_id": "doc_1",
            "executive_summary": "short",  # below min_length
            "findings": [],
        }
    )
    with pytest.raises(ValidationFailure) as excinfo:
        parse_model_json(raw, ComplianceReport, context="test")
    issues = " ".join(excinfo.value.detail["issues"])
    assert "executive_summary" in issues


def test_parse_model_json_rejects_malformed_json():
    with pytest.raises(ValidationFailure) as excinfo:
        parse_model_json('{"a": }', ComplianceReport)
    assert "not valid JSON" in excinfo.value.message


def test_validation_failure_detail_excludes_the_offending_value():
    """Error detail is logged and returned, so it must not echo content."""
    raw = json.dumps(
        {
            "review_id": "rev_1",
            "document_id": "doc_1",
            "executive_summary": "x" * 20,
            "findings": [{"finding_id": "F-1", "secret_field": "sensitive-value"}],
        }
    )
    with pytest.raises(ValidationFailure) as excinfo:
        parse_model_json(raw, ComplianceReport)
    assert "sensitive-value" not in str(excinfo.value.detail)


def test_validate_or_fail_accepts_decoded_payloads():
    result = validate_or_fail(
        {"review_id": "rev_1", "summary": "ok", "findings": []}, ResearchResult
    )
    assert result.review_id == "rev_1"


def test_schema_hint_drops_noise_keys():
    hint = schema_hint(ResearchPlan)
    assert '"title"' not in hint
    assert "topics" in hint
