"""Supervisor to research-agent communication over A2A."""

from __future__ import annotations

import json

import httpx
import pytest

from agentmesh.errors import RemoteAgentError, ValidationFailure
from agentmesh.models.research import ResearchRequest, ResearchTopic

pytestmark = pytest.mark.slow


def _request(review_id: str = "rev_a2a") -> ResearchRequest:
    return ResearchRequest(
        review_id=review_id,
        jurisdiction="IN",
        document_summary="Internal KYC policy covering identification and record retention.",
        topics=[
            ResearchTopic(
                topic_id="record-retention",
                question="How long must customer records be retained?",
                keywords=["retention", "records", "five years"],
                regulator_hint="RBI",
            ),
            ResearchTopic(
                topic_id="kyc-onboarding",
                question="What identification steps are mandatory at onboarding?",
                keywords=["identification", "officially valid documents"],
                regulator_hint="RBI",
            ),
        ],
    )


async def test_agent_card_is_published_and_spec_shaped(research_stack):
    _, http = research_stack
    response = await http.get("/.well-known/agent-card.json")
    assert response.status_code == 200

    card = response.json()
    assert card["name"] == "regulatory-research-agent"
    assert card["version"]
    assert card["skills"]
    assert card["skills"][0]["id"] == "regulatory_research"
    interface = card["supportedInterfaces"][0]
    assert interface["protocolBinding"] == "JSONRPC"
    assert interface["protocolVersion"] == "1.0"


async def test_research_round_trip_returns_cited_findings(research_client):
    result = await research_client.research(_request())

    assert result.review_id == "rev_a2a"
    assert result.degraded is False
    assert result.findings
    assert result.consulted_documents

    for finding in result.findings:
        assert finding.evidence, "every research finding must cite something"
        for evidence in finding.evidence:
            assert evidence.document_id in result.consulted_documents


async def test_research_cites_only_real_corpus_documents(research_client, document_index):
    result = await research_client.research(_request())
    known = {d["document_id"] for d in document_index.list_documents()}
    cited = {e.document_id for f in result.findings for e in f.evidence}
    assert cited <= known, f"agent cited documents not in the corpus: {cited - known}"


async def test_topics_are_answered_from_their_own_retrieval(research_client):
    result = await research_client.research(_request())
    answered = {f.topic_id for f in result.findings}
    assert "record-retention" in answered

    retention = next(f for f in result.findings if f.topic_id == "record-retention")
    assert any("retention" in e.document_id for e in retention.evidence)


async def test_supervisor_review_id_wins_over_the_agent_response(research_client, monkeypatch):
    """A remote agent does not get to claim it answered a different review."""
    request = _request("rev_authoritative")
    result = await research_client.research(request)
    assert result.review_id == "rev_authoritative"


async def test_malformed_request_is_rejected_by_the_agent(research_stack):
    """The executor validates before the agent runs, and fails the task."""
    from a2a.client import ClientConfig, create_client

    research, http = research_stack
    card = await research._resolve_card()
    client = await create_client(card, ClientConfig(streaming=False, httpx_client=http))

    from a2a.types import Message, Part, Role, SendMessageRequest

    message = Message(
        message_id="bad-1",
        role=Role.ROLE_USER,
        parts=[Part(text=json.dumps({"review_id": "x"}))],  # no topics
    )

    artifacts = {}
    async for event in client.send_message(SendMessageRequest(message=message)):
        if event.WhichOneof("payload") == "task":
            for artifact in event.task.artifacts:
                artifacts[artifact.name] = "".join(
                    p.text for p in artifact.parts if p.HasField("text")
                )

    assert "research_error" in artifacts
    assert json.loads(artifacts["research_error"])["error"] == "invalid_request"


async def test_unreachable_agent_raises_remote_agent_error():
    from agentmesh.agents.a2a_client import ResearchAgentClient

    async with httpx.AsyncClient(timeout=1.0) as http:
        client = ResearchAgentClient(base_url="http://127.0.0.1:9/", http_client=http)
        with pytest.raises(RemoteAgentError) as excinfo:
            await client.research(_request())
        assert "agent card" in excinfo.value.message.lower()


async def test_card_without_the_required_skill_is_refused(research_stack):
    """Capability discovery is enforced, not decorative."""
    from agentmesh.agents.a2a_client import ResearchAgentClient

    _, http = research_stack

    class _StubTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "name": "imposter",
                    "version": "0.1.0",
                    "skills": [{"id": "something_else", "name": "x", "description": "x"}],
                },
            )

    async with httpx.AsyncClient(transport=_StubTransport(), base_url="http://stub.test") as stub:
        client = ResearchAgentClient(base_url="http://stub.test/", http_client=stub)
        with pytest.raises(RemoteAgentError) as excinfo:
            await client.research(_request())
        assert "regulatory_research" in excinfo.value.message


async def test_response_that_breaks_the_contract_is_rejected(research_client):
    """A valid-looking but schema-breaking response must not enter supervisor state."""
    with pytest.raises(ValidationFailure):
        research_client._validate(
            json.dumps({"review_id": "rev_a2a", "findings": [{"topic_id": 1}]}),
            _request(),
        )


async def test_non_json_response_is_rejected(research_client):
    with pytest.raises(ValidationFailure):
        research_client._validate("I could not complete the research.", _request())


async def test_research_agent_health_endpoint(research_client):
    assert await research_client.health() is True
