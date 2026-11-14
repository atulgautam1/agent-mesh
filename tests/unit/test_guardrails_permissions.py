"""Tool allow-lists and the approval grant signer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agentmesh.errors import SecurityViolation, ToolPermissionDenied
from agentmesh.guardrails.approval import issue_grant, verify_grant
from agentmesh.guardrails.permissions import (
    ALLOWLIST,
    TOOL_REGISTRY,
    WRITE_TOOLS,
    AgentRole,
    ToolServer,
    authorize,
    is_allowed,
    requires_approval,
    tools_for,
)
from agentmesh.models.tickets import ApprovalGrant


def test_every_registered_tool_has_a_server():
    assert set(TOOL_REGISTRY) >= {
        "search_policies",
        "read_policy",
        "list_policies",
        "query_regulatory_graph",
        "find_related_controls",
        "find_control_owner",
        "create_review_ticket",
        "get_ticket",
        "list_tickets",
    }
    for tool, server in TOOL_REGISTRY.items():
        assert isinstance(server, ToolServer), tool


def test_allowlists_only_reference_known_tools():
    for role, tools in ALLOWLIST.items():
        unknown = tools - set(TOOL_REGISTRY)
        assert not unknown, f"{role} references unknown tools: {unknown}"


def test_research_agent_is_read_only():
    research = tools_for(AgentRole.RESEARCH)
    assert research == {"search_policies", "read_policy", "list_policies"}
    assert not research & WRITE_TOOLS


def test_research_agent_cannot_reach_the_ticketing_server():
    """Least privilege: no tool in its allow-list is on the ticketing server."""
    for tool in tools_for(AgentRole.RESEARCH):
        assert TOOL_REGISTRY[tool] is not ToolServer.TICKETING


def test_supervisor_can_create_tickets_but_not_list_them():
    supervisor = tools_for(AgentRole.SUPERVISOR)
    assert "create_review_ticket" in supervisor
    assert "list_tickets" not in supervisor


def test_api_role_is_read_only():
    assert not tools_for(AgentRole.API) & WRITE_TOOLS


def test_authorize_returns_the_owning_server():
    assert authorize(AgentRole.SUPERVISOR, "search_policies") is ToolServer.DOCUMENTS
    assert authorize(AgentRole.SUPERVISOR, "find_control_owner") is ToolServer.GRAPH
    assert authorize(AgentRole.SUPERVISOR, "create_review_ticket") is ToolServer.TICKETING


def test_authorize_denies_tools_outside_the_allowlist():
    with pytest.raises(ToolPermissionDenied) as excinfo:
        authorize(AgentRole.RESEARCH, "create_review_ticket")
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["role"] == "research"


def test_authorize_rejects_unknown_tools():
    with pytest.raises(ToolPermissionDenied):
        authorize(AgentRole.SUPERVISOR, "delete_everything")


def test_requires_approval_only_for_writes():
    assert requires_approval("create_review_ticket")
    assert not requires_approval("search_policies")
    assert not requires_approval("get_ticket")


def test_is_allowed_matches_authorize():
    for role in AgentRole:
        for tool in TOOL_REGISTRY:
            if is_allowed(role, tool):
                assert authorize(role, tool)
            else:
                with pytest.raises(ToolPermissionDenied):
                    authorize(role, tool)


# -- approval grants ---------------------------------------------------------


def test_issued_grant_verifies():
    grant = issue_grant("rev_1", "lead@example.com")
    verify_grant(grant, expected_review_id="rev_1")
    assert grant.expires_at > grant.issued_at


def test_grant_is_bound_to_one_review():
    grant = issue_grant("rev_1", "lead@example.com")
    with pytest.raises(SecurityViolation) as excinfo:
        verify_grant(grant, expected_review_id="rev_2")
    assert excinfo.value.detail["reason"] in {"bad_signature", "review_mismatch"}


def test_tampering_with_any_field_invalidates_the_signature():
    grant = issue_grant("rev_1", "lead@example.com")
    for field, value in [
        ("review_id", "rev_other"),
        ("approved_by", "attacker@example.com"),
        ("nonce", "replaced-nonce"),
        ("expires_at", grant.expires_at + timedelta(days=365)),
    ]:
        tampered = grant.model_copy(update={field: value})
        with pytest.raises(SecurityViolation):
            verify_grant(tampered, expected_review_id=tampered.review_id)


def test_fabricated_grant_is_rejected():
    """What a model could plausibly emit: correct shape, invented signature."""
    forged = ApprovalGrant(
        review_id="rev_1",
        nonce="made-up",
        approved_by="chief.risk.officer@example.com",
        issued_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        signature="0" * 64,
    )
    with pytest.raises(SecurityViolation) as excinfo:
        verify_grant(forged, expected_review_id="rev_1")
    assert excinfo.value.detail["reason"] == "bad_signature"


def test_expired_grant_is_rejected():
    grant = issue_grant("rev_1", "lead@example.com", ttl_seconds=-1)
    with pytest.raises(SecurityViolation) as excinfo:
        verify_grant(grant, expected_review_id="rev_1")
    assert excinfo.value.detail["reason"] == "expired"


def test_nonces_are_unique_per_issue():
    nonces = {issue_grant("rev_1", "lead@example.com").nonce for _ in range(25)}
    assert len(nonces) == 25


def test_grant_signature_does_not_contain_the_key(settings):
    grant = issue_grant("rev_1", "lead@example.com")
    assert settings.approval_signing_key.get_secret_value() not in grant.signature
