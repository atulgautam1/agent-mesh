"""MCP servers over real stdio sessions.

These spawn the three servers as subprocesses and speak MCP to them, so they
cover the protocol boundary rather than the handler functions.
"""

from __future__ import annotations

import pytest

from agentmesh.errors import ToolInvocationError, ToolPermissionDenied
from agentmesh.guardrails.permissions import AgentRole
from agentmesh.mcp_client.broker import SERVER_MODULES

pytestmark = pytest.mark.slow


async def test_all_three_servers_are_connected(broker):
    assert broker.is_running
    assert len(SERVER_MODULES) == 3


# -- document server ---------------------------------------------------------


async def test_search_policies_returns_cited_passages(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR,
        "search_policies",
        {"query": "record retention five years", "limit": 3},
    )
    assert result["ok"] is True
    assert result["hit_count"] >= 1
    hit = result["hits"][0]
    assert hit["document_id"]
    assert hit["score"] > 0
    assert hit["source_url"]
    assert result["guardrail"]["screened"] is True


async def test_search_policies_rejects_a_short_query(broker):
    result = await broker.call(AgentRole.SUPERVISOR, "search_policies", {"query": "ab"})
    assert result["ok"] is False
    assert result["error"] == "invalid_query"
    assert result["hint"]


async def test_search_policies_rejects_an_unknown_collection(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR, "search_policies", {"query": "records", "collection": "secret"}
    )
    assert result["ok"] is False
    assert result["error"] == "invalid_collection"


async def test_search_limit_is_capped(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR, "search_policies", {"query": "policy", "limit": 500}
    )
    assert result["ok"] is True
    assert result["limit_applied"] <= 20
    assert len(result["hits"]) <= 20


async def test_read_policy_returns_metadata_and_clauses(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR, "read_policy", {"document_id": "rbi-kyc-md-2016-summary"}
    )
    assert result["ok"] is True
    assert result["provenance"] == "paraphrase"
    assert result["source_url"].startswith("https://")
    assert "3.1" in result["clauses"]
    assert len(result["text"]) > 500


async def test_read_policy_handles_a_missing_document(broker):
    result = await broker.call(AgentRole.SUPERVISOR, "read_policy", {"document_id": "nope"})
    assert result["ok"] is False
    assert result["error"] == "document_not_found"
    assert "Known ids include" in result["hint"]


async def test_read_policy_truncates(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR,
        "read_policy",
        {"document_id": "rbi-kyc-md-2016-summary", "max_chars": 600},
    )
    assert result["truncated"] is True
    assert len(result["text"]) <= 700  # the marker can add a little


async def test_list_policies_covers_both_collections(broker):
    result = await broker.call(AgentRole.RESEARCH, "list_policies", {})
    assert result["ok"] is True
    assert set(result["collections"]) == {"policies", "regulatory"}
    assert result["count"] >= 8


# -- graph server -------------------------------------------------------------


async def test_query_regulatory_graph_walks_to_owners(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR, "query_regulatory_graph", {"term": "REG-RBI-KYC"}
    )
    assert result["ok"] is True
    assert result["matched_node"]["id"] == "REG-RBI-KYC"
    assert result["paths"]
    with_owners = [p for p in result["paths"] if p["owners"]]
    assert with_owners
    assert with_owners[0]["control"]["id"].startswith("CTL-")


async def test_graph_flags_uncovered_requirements(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR, "query_regulatory_graph", {"term": "REG-RBI-OUTSRC"}
    )
    assert "REQ-OUT-EXIT" in result["uncovered_requirements"]


async def test_graph_handles_an_unknown_term(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR, "query_regulatory_graph", {"term": "zzz-unknown"}
    )
    assert result["ok"] is False
    assert result["error"] == "node_not_found"


async def test_find_related_controls_summarises_coverage(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR, "find_related_controls", {"term": "outsourcing-governance"}
    )
    assert result["ok"] is True
    assert result["controls"]
    assert sum(result["coverage_summary"].values()) == len(result["controls"])


async def test_find_related_controls_can_filter_to_gaps(broker):
    result = await broker.call(
        AgentRole.SUPERVISOR,
        "find_related_controls",
        {"term": "REG-RBI-OUTSRC", "include_gaps_only": True},
    )
    assert result["ok"] is True
    assert all(c["status"] in {"gap", "partial"} for c in result["controls"])


async def test_find_control_owner_resolves_accountability(broker):
    result = await broker.call(AgentRole.SUPERVISOR, "find_control_owner", {"term": "CTL-SEC-001"})
    assert result["ok"] is True
    assert result["owners"]
    assert result["owners"][0]["id"] == "OWN-CISO"
    assert "CTL-SEC-001" in result["owners"][0]["controls"]


# -- ticketing server -----------------------------------------------------------


async def test_ticketing_refuses_a_call_with_no_grant(broker, clean_db):
    result = await broker.call(
        AgentRole.SUPERVISOR,
        "create_review_ticket",
        {"ticket": {}, "approval_grant": {}},
    )
    assert result["ok"] is False
    assert result["error"] == "invalid_payload"


async def test_ticketing_refuses_a_forged_grant(broker, clean_db, review_payload):
    """The shape is right and the signature is invented - exactly what a model could emit."""
    ticket = {
        "review_id": "rev_forged",
        "document_id": "doc_1",
        "title": "Compliance review: forged",
        "summary": "s" * 30,
        "severity": "high",
        "findings": [
            {
                "finding_id": "F-1",
                "title": "Fabricated finding",
                "description": "d" * 20,
                "severity": "high",
                "evidence": [
                    {"source_kind": "regulation", "document_id": "rbi-kyc-md-2016-summary"}
                ],
            }
        ],
    }
    forged = {
        "review_id": "rev_forged",
        "nonce": "made-up-nonce",
        "approved_by": "chief.risk.officer@example.com",
        "issued_at": "2026-01-01T00:00:00+00:00",
        "expires_at": "2030-01-01T00:00:00+00:00",
        "signature": "0" * 64,
    }
    result = await broker.call(
        AgentRole.SUPERVISOR,
        "create_review_ticket",
        {"ticket": ticket, "approval_grant": forged},
    )
    assert result["ok"] is False
    assert result["error"] == "approval_invalid"
    assert result["ticket_id"] is None

    listing = await broker.call(AgentRole.API, "list_tickets", {})
    assert listing["total"] == 0


async def test_research_role_cannot_call_the_write_tool(broker):
    """Denied by the broker before any MCP request is made."""
    with pytest.raises(ToolPermissionDenied):
        await broker.call(
            AgentRole.RESEARCH,
            "create_review_ticket",
            {"ticket": {}, "approval_grant": {}},
        )


async def test_broker_rejects_unknown_tools(broker):
    with pytest.raises(ToolPermissionDenied):
        await broker.call(AgentRole.SUPERVISOR, "drop_database", {})


async def test_get_ticket_handles_a_missing_id(broker, clean_db):
    result = await broker.call(AgentRole.SUPERVISOR, "get_ticket", {"ticket_id": "CR-NOPE"})
    assert result["ok"] is False
    assert result["error"] == "ticket_not_found"


async def test_list_tickets_rejects_a_bad_filter(broker, clean_db):
    result = await broker.call(AgentRole.API, "list_tickets", {"severity": "catastrophic"})
    assert result["ok"] is False
    assert result["error"] == "invalid_filter"


async def test_tool_calls_are_audited(broker, audit_events):
    await broker.call(AgentRole.SUPERVISOR, "search_policies", {"query": "retention records"})
    invoked = [e for e in audit_events if e["action"] == "tool.invoked"]
    assert invoked
    event = invoked[-1]
    assert event["detail"]["tool"] == "search_policies"
    assert event["detail"]["server"] == "documents"
    # Arguments are summarised by key, never recorded verbatim.
    assert event["detail"]["argument_keys"] == ["query"]
    assert "retention" not in str(event)


async def test_timeouts_and_transport_errors_map_to_tool_invocation_error(broker, monkeypatch):
    """A slow or broken server must surface as ToolInvocationError, not a raw SDK error."""
    from mcp.shared.exceptions import MCPError

    from agentmesh.guardrails.permissions import ToolServer

    client = broker._clients[ToolServer.DOCUMENTS]

    async def timing_out(*_args, **_kwargs):
        raise MCPError("read timed out")

    monkeypatch.setattr(client, "call_tool", timing_out)
    with pytest.raises(ToolInvocationError) as excinfo:
        await broker.call(AgentRole.SUPERVISOR, "search_policies", {"query": "records"})
    assert excinfo.value.detail["server"] == "documents"

    async def exploding(*_args, **_kwargs):
        raise ConnectionResetError("server went away")

    monkeypatch.setattr(client, "call_tool", exploding)
    with pytest.raises(ToolInvocationError):
        await broker.call(AgentRole.SUPERVISOR, "search_policies", {"query": "records"})


async def test_session_survives_a_failed_call(broker):
    """A call that errors must not poison the long-lived session."""
    bad = await broker.call(AgentRole.SUPERVISOR, "read_policy", {"document_id": "nope"})
    assert bad["ok"] is False

    good = await broker.call(
        AgentRole.SUPERVISOR, "search_policies", {"query": "retention of records"}
    )
    assert good["ok"] is True
    assert good["hit_count"] >= 1
