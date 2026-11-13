"""A2A client used by the supervisor to delegate research.

Three things this module is responsible for:

* Discovery - resolve the agent card before talking to the agent, and check
  that the skill the supervisor needs is actually advertised.
* Transport - send the request, collect the task artifacts, pull out the one
  we asked for.
* Trust - the response is screened and validated before it is allowed into the
  supervisor's state. A remote agent is an untrusted source, even a friendly
  one.
"""

from __future__ import annotations

import json
import uuid

import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_artifact_text
from a2a.types import Message, Part, Role, SendMessageRequest

from agentmesh.config import Settings, get_settings
from agentmesh.errors import RemoteAgentError, ValidationFailure
from agentmesh.guardrails.audit import AuditAction, audit
from agentmesh.guardrails.injection import Channel, get_screener
from agentmesh.guardrails.validation import validate_or_fail
from agentmesh.models.research import ResearchRequest, ResearchResult
from agentmesh.observability import get_logger, timed

log = get_logger(__name__)

RESEARCH_SKILL_ID = "regulatory_research"
RESULT_ARTIFACT = "research_result"


class ResearchAgentClient:
    """Thin A2A client for the regulatory research agent."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.base_url = (base_url or self.settings.research_agent_url).rstrip("/") + "/"
        self._http = http_client
        self._owns_http = http_client is None
        self._card = None

    async def _client(self):
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=self.settings.research_agent_timeout_seconds
            )
        if self._card is None:
            self._card = await self._resolve_card()
        return await create_client(
            self._card,
            ClientConfig(streaming=False, httpx_client=self._http),
        )

    async def _resolve_card(self):
        """Fetch and sanity-check the agent card."""
        from a2a.types import AgentCard

        url = self.base_url + ".well-known/agent-card.json"
        try:
            response = await self._http.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise RemoteAgentError(
                f"Could not fetch the research agent card from {url}",
                detail={"url": url, "error": type(exc).__name__},
            ) from exc

        try:
            from google.protobuf.json_format import ParseDict

            card = ParseDict(response.json(), AgentCard(), ignore_unknown_fields=True)
        except Exception as exc:  # noqa: BLE001 - malformed card
            raise RemoteAgentError(
                "Research agent card was not parseable",
                detail={"url": url, "error": type(exc).__name__},
            ) from exc

        skills = [s.id for s in card.skills]
        if RESEARCH_SKILL_ID not in skills:
            raise RemoteAgentError(
                f"Research agent does not advertise the {RESEARCH_SKILL_ID!r} skill",
                detail={"advertised_skills": skills},
            )

        log.info(
            "a2a.card_resolved",
            agent=card.name,
            version=card.version,
            skills=skills,
        )
        return card

    async def health(self) -> bool:
        try:
            if self._http is None:
                self._http = httpx.AsyncClient(timeout=5.0)
            response = await self._http.get(self.base_url + "health")
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def research(self, request: ResearchRequest) -> ResearchResult:
        """Delegate one research request over A2A.

        Raises :class:`RemoteAgentError` when the hop itself fails and
        :class:`ValidationFailure` when the response does not match the
        contract. The supervisor decides what to do with either.
        """
        client = await self._client()
        payload = request.model_dump_json()

        message = Message(
            message_id=uuid.uuid4().hex,
            role=Role.ROLE_USER,
            parts=[Part(text=payload)],
            metadata=None,
        )

        artifacts: dict[str, str] = {}
        task_state = None

        try:
            with timed(
                log,
                "a2a.research_call",
                review_id=request.review_id,
                topics=len(request.topics),
            ):
                async for event in client.send_message(SendMessageRequest(message=message)):
                    which = event.WhichOneof("payload")
                    if which == "task":
                        task_state = event.task.status.state
                        for artifact in event.task.artifacts:
                            artifacts[artifact.name] = get_artifact_text(artifact)
                    elif which == "message":
                        artifacts.setdefault("message", _message_text(event.message))
        except RemoteAgentError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport, timeout, protocol
            audit(
                AuditAction.RESEARCH_FAILED,
                review_id=request.review_id,
                outcome="error",
                detail={"error": type(exc).__name__, "url": self.base_url},
            )
            raise RemoteAgentError(
                f"A2A call to the research agent failed: {type(exc).__name__}",
                detail={"url": self.base_url, "error": type(exc).__name__},
            ) from exc

        if RESULT_ARTIFACT not in artifacts:
            detail = {
                "artifacts": sorted(artifacts),
                "task_state": int(task_state) if task_state is not None else None,
            }
            audit(
                AuditAction.RESEARCH_FAILED,
                review_id=request.review_id,
                outcome="error",
                detail=detail,
            )
            raise RemoteAgentError(
                "Research agent returned no research_result artifact",
                detail=detail,
            )

        return self._validate(artifacts[RESULT_ARTIFACT], request)

    def _validate(self, raw: str, request: ResearchRequest) -> ResearchResult:
        screened = get_screener().screen(raw, Channel.AGENT_RESPONSE, source="a2a:research")
        if screened.hits:
            log.warning("a2a.response_suspicious", review_id=request.review_id, **screened.as_event())
            audit(
                AuditAction.INJECTION_SCREENED,
                review_id=request.review_id,
                actor="research-agent",
                outcome="suspicious",
                detail=screened.as_event(),
            )

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationFailure(
                "Research agent response was not JSON",
                detail={"review_id": request.review_id},
            ) from exc

        result = validate_or_fail(data, ResearchResult, context="a2a:research_result")

        # The remote agent does not get to claim it answered a different review.
        if result.review_id != request.review_id:
            log.warning(
                "a2a.review_id_mismatch",
                expected=request.review_id,
                received=result.review_id,
            )
            result.review_id = request.review_id

        audit(
            AuditAction.RESEARCH_DELEGATED,
            review_id=request.review_id,
            actor="supervisor",
            outcome="degraded" if result.degraded else "ok",
            detail={
                "findings": len(result.findings),
                "documents": len(result.consulted_documents),
                "unresolved": len(result.unresolved_topics),
            },
        )
        return result

    async def aclose(self) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None


def _message_text(message) -> str:
    return "".join(p.text for p in message.parts if p.HasField("text"))
