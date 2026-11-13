"""A2A server exposing the research agent.

Runs as its own FastAPI process on port 8100. The supervisor reaches it only
over A2A - it never imports :class:`ResearchAgent` directly, which is what
makes the agent-to-agent hop in the architecture a real network boundary.

The executor validates the incoming message against ``ResearchRequest`` before
the agent sees it, and returns the result as a JSON text artifact. JSON text
rather than a protobuf data part because protobuf Struct coerces integers to
floats, and round-tripping through our Pydantic schemas should be lossless.
"""

from __future__ import annotations

import json

from a2a.helpers import new_task_from_user_message, new_text_artifact
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (
    add_a2a_routes_to_fastapi,
    create_agent_card_routes,
    create_jsonrpc_routes,
    create_rest_routes,
)
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from fastapi import FastAPI
from pydantic import ValidationError

from agentmesh.agents.research.agent import ResearchAgent
from agentmesh.agents.research.agent_card import build_agent_card
from agentmesh.config import get_settings
from agentmesh.errors import ValidationFailure
from agentmesh.guardrails.injection import Channel, get_screener
from agentmesh.mcp_client.broker import ToolBroker
from agentmesh.models.research import ResearchRequest
from agentmesh.observability import configure_logging, get_logger, log_context

log = get_logger(__name__)

ARTIFACT_NAME = "research_result"
ERROR_ARTIFACT = "research_error"


class ResearchAgentExecutor(AgentExecutor):
    """Bridges A2A task lifecycle to :class:`ResearchAgent`."""

    def __init__(self, agent: ResearchAgent) -> None:
        self.agent = agent

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None:
            # The framework should never dispatch without one; refusing beats
            # constructing a task from nothing.
            raise ValueError("A2A request arrived without a message")

        if context.current_task is None:
            await event_queue.enqueue_event(new_task_from_user_message(context.message))

        updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
        await updater.start_work()

        raw = context.get_user_input() or ""

        try:
            request = _parse_request(raw)
        except ValidationFailure as exc:
            log.warning("a2a.request_invalid", reason=exc.message)
            await updater.add_artifact(
                list(
                    new_text_artifact(
                        ERROR_ARTIFACT,
                        json.dumps({"error": "invalid_request", "reason": exc.message}),
                    ).parts
                ),
                name=ERROR_ARTIFACT,
            )
            await updater.failed()
            return

        with log_context(review_id=request.review_id, agent="research"):
            try:
                result = await self.agent.research(request)
            except Exception as exc:  # noqa: BLE001 - must not kill the server
                log.error("a2a.research_failed", error_type=type(exc).__name__)
                await updater.add_artifact(
                    list(
                        new_text_artifact(
                            ERROR_ARTIFACT,
                            json.dumps(
                                {"error": "research_failed", "reason": type(exc).__name__}
                            ),
                        ).parts
                    ),
                    name=ERROR_ARTIFACT,
                )
                await updater.failed()
                return

            await updater.add_artifact(
                list(
                    new_text_artifact(
                        ARTIFACT_NAME,
                        result.model_dump_json(),
                    ).parts
                ),
                name=ARTIFACT_NAME,
            )
            await updater.complete()
            log.info(
                "a2a.research_complete",
                findings=len(result.findings),
                degraded=result.degraded,
                documents=len(result.consulted_documents),
            )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
        await updater.cancel()


def _parse_request(raw: str) -> ResearchRequest:
    """Validate the inbound payload.

    The incoming message is screened too. The supervisor is a trusted peer, but
    "trusted peer" is an assumption about deployment, not a property of the
    bytes on the wire.
    """
    screened = get_screener().screen(raw, Channel.AGENT_RESPONSE, source="a2a:inbound")
    if screened.hits:
        log.warning("a2a.inbound_suspicious", **screened.as_event())

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationFailure(f"Request body was not JSON: {exc.msg}") from exc

    try:
        return ResearchRequest.model_validate(data)
    except ValidationError as exc:
        issues = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()][:5]
        raise ValidationFailure("; ".join(issues)) from exc


def build_app(agent: ResearchAgent | None = None, *, broker: ToolBroker | None = None) -> FastAPI:
    """Create the A2A FastAPI app.

    ``broker`` is injectable so tests can drive the app over an ASGI transport
    with a broker they control.
    """
    settings = get_settings()
    owned_broker = broker is None
    active_broker = broker or ToolBroker()
    research_agent = agent or ResearchAgent(broker=active_broker)
    card = build_agent_card()

    app = FastAPI(
        title="Agent Mesh - Regulatory Research Agent",
        version="0.4.0",
        description=(
            "Google ADK research agent exposed over A2A. "
            "Agent card: /.well-known/agent-card.json"
        ),
    )

    @app.on_event("startup")
    async def _startup() -> None:
        if owned_broker:
            # Research only needs the document server.
            from agentmesh.guardrails.permissions import ToolServer

            await active_broker.start([ToolServer.DOCUMENTS])
        log.info("research_agent.ready", url=settings.research_agent_url)

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        if owned_broker:
            await active_broker.aclose()

    @app.get("/health", tags=["ops"])
    async def health() -> dict:
        return {
            "status": "ok",
            "agent": card.name,
            "version": card.version,
            "mcp_sessions": active_broker.is_running,
        }

    handler = DefaultRequestHandler(
        agent_executor=ResearchAgentExecutor(research_agent),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/"),
        rest_routes=create_rest_routes(handler),
    )
    return app


app = None  # populated by run(); kept so `uvicorn ... --factory build_app` also works


def run() -> None:
    import uvicorn

    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)
    port = int(settings.research_agent_url.rstrip("/").rsplit(":", 1)[-1] or 8100)
    uvicorn.run(
        "agentmesh.agents.research.a2a_server:build_app",
        factory=True,
        host=settings.api_host,
        port=port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    run()
