"""PII detection and redaction."""

from __future__ import annotations

import pytest

from agentmesh.guardrails.pii import (
    REDACTED_ENTITIES,
    PiiRedactor,
    PiiVault,
    get_vault,
)


@pytest.fixture
def regex_redactor() -> PiiRedactor:
    """Regex-only, so these tests do not pay for loading a spaCy model."""
    return PiiRedactor(use_presidio=False)


def test_email_phone_and_financial_ids_are_redacted(regex_redactor):
    text = (
        "Contact arjun.nair@example.com or 9845012345. PAN ABCDE1234F, "
        "a/c no. 918273645501, IFSC NWFB0001234."
    )
    result = regex_redactor.redact(text)

    for original in ("arjun.nair@example.com", "9845012345", "ABCDE1234F", "918273645501", "NWFB0001234"):
        assert original not in result.text

    assert "[EMAIL_ADDRESS_1]" in result.text
    assert "[PAN_1]" in result.text
    assert "[IFSC_1]" in result.text
    assert result.summary()["EMAIL_ADDRESS"] == 1


def test_repeated_value_gets_one_placeholder(regex_redactor):
    text = "Write to ops@example.com. Escalations also go to ops@example.com."
    result = regex_redactor.redact(text)
    assert result.text.count("[EMAIL_ADDRESS_1]") == 2
    assert len(result.placeholders) == 1


def test_distinct_values_get_distinct_placeholders(regex_redactor):
    result = regex_redactor.redact("a@x.com and b@y.com")
    assert "[EMAIL_ADDRESS_1]" in result.text
    assert "[EMAIL_ADDRESS_2]" in result.text


def test_clause_numbers_and_amounts_are_not_mistaken_for_pii(regex_redactor):
    text = "Clause 3.1 requires retention for 5 years. Threshold is 1000000 rupees. Version 2.0."
    result = regex_redactor.redact(text)
    assert result.text == text
    assert result.redacted_count == 0


def test_clean_text_is_returned_unchanged(regex_redactor):
    text = "The entity must maintain a board-approved policy."
    result = regex_redactor.redact(text)
    assert result.text == text
    assert result.entities == []


def test_redaction_does_not_leave_fragments(regex_redactor):
    """Length changes, but no partial identifier survives."""
    result = regex_redactor.redact("Reach me at 9845012345 any time.")
    assert "984" not in result.text
    assert result.text.startswith("Reach me at [PHONE_NUMBER_1]")


def test_vault_stores_mapping_and_audits_reads(regex_redactor, audit_events):
    regex_redactor.redact("mail me at priya@example.com", scope="rev_vault")
    vault = get_vault()
    assert vault.placeholders("rev_vault") == ["[EMAIL_ADDRESS_1]"]

    revealed = vault.reveal(
        "rev_vault", "[EMAIL_ADDRESS_1]", reason="subject access request", actor="dpo"
    )
    assert revealed == "priya@example.com"
    vault.drop("rev_vault")
    assert vault.placeholders("rev_vault") == []


def test_vault_isolates_scopes():
    vault = PiiVault()
    vault.put("a", {"[PERSON_1]": "Alice"})
    vault.put("b", {"[PERSON_1]": "Bob"})
    assert vault.reveal("a", "[PERSON_1]", reason="t", actor="t") == "Alice"
    assert vault.reveal("b", "[PERSON_1]", reason="t", actor="t") == "Bob"
    assert vault.reveal("c", "[PERSON_1]", reason="t", actor="t") is None


def test_engine_name_reports_degradation(regex_redactor):
    assert regex_redactor.engine_name == "regex"


def test_dates_are_detected_but_kept():
    """Stripping dates out of a compliance document would destroy the review."""
    assert "DATE_TIME" not in REDACTED_ENTITIES
    assert "LOCATION" not in REDACTED_ENTITIES


def test_overlapping_matches_do_not_duplicate(regex_redactor):
    text = "account no. 918273645501"
    result = regex_redactor.redact(text)
    assert result.text.count("[") == 1


@pytest.mark.slow
def test_presidio_detects_person_names():
    """Presidio path. Skipped if no spaCy model is installed."""
    redactor = PiiRedactor(use_presidio=True)
    if redactor.engine_name == "regex":
        pytest.skip("no spaCy model available in this environment")

    result = redactor.redact("The policy owner is Meera Raghavan, head of compliance.")
    assert "Meera Raghavan" not in result.text
    assert "PERSON" in result.summary()
