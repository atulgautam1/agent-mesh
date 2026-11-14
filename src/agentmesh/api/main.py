"""FastAPI application factory.

Startup order matters and is the reason this is a lifespan rather than a pile
of ``@app.on_event`` handlers:

1. Database and audit sink, so that anything later can be audited.
2. MCP sessions (three subprocesses over stdio).
3. The supervisor workflow, which opens the checkpoint database. Any review
   that was waiting for approval when the process stopped is immediately
   resumable at this point - nothing has to be replayed.

Errors raised anywhere below the routers are translated into one response
shape by :func:`_install_error_handlers`, so no handler builds an error body
by hand.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from agentmesh import __version__
from agentmesh.agents.a2a_client import ResearchAgentClient
from agentmesh.agents.supervisor.graph import SupervisorWorkflow
from agentmesh.api.routers import health, reviews, tickets
from agentmesh.api.schemas import ErrorResponse
from agentmesh.api.service import ReviewService
from agentmesh.config import get_settings
from agentmesh.errors import AgentMeshError
from agentmesh.guardrails.audit import set_audit_sink
from agentmesh.mcp_client.broker import ToolBroker
from agentmesh.observability import (
    configure_logging,
    get_logger,
    log_context,
    new_correlation_id,
)
from agentmesh.providers.registry import get_model_client, set_model_client
from agentmesh.storage.db import init_db
from agentmesh.storage.repositories import DatabaseAuditSink, TicketRepository

log = get_logger(__name__)

DESCRIPTION = """\
Multi-agent compliance review platform.

A LangGraph supervisor runs the review, delegates regulatory research to a
Google ADK agent over A2A, and reaches its tools through three MCP servers
(documents, regulatory graph, ticketing). PII is redacted and every input is
screened for prompt injection before a model sees it, and no ticket is created
without a human approval that the ticketing server verifies cryptographically.

Start at `POST /api/v1/reviews`, then `GET /api/v1/reviews/pending-approvals`.
"""


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)
    settings.ensure_dirs()

    init_db()
    set_audit_sink(DatabaseAuditSink())

    # Overrides are set by create_app(); in production all three are None and
    # the real implementations are built here.
    overrides: dict = getattr(app.state, "overrides", {}) or {}

    broker = overrides.get("broker") or ToolBroker(settings)
    owns_broker = overrides.get("broker") is None
    if not broker.is_running:
        await broker.start()

    research_client = overrides.get("research_client") or ResearchAgentClient(settings=settings)
    model_client = overrides.get("model_client") or get_model_client()

    workflow = SupervisorWorkflow(
        model_client=model_client,
        broker=broker,
        research_client=research_client,
        settings=settings,
    )
    await workflow.start()

    app.state.settings = settings
    app.state.broker = broker
    app.state.research_client = research_client
    app.state.model_client = model_client
    app.state.workflow = workflow
    app.state.workflow_ready = True
    app.state.tickets = TicketRepository()
    app.state.service = ReviewService(workflow=workflow, tickets=app.state.tickets, settings=settings)

    log.info(
        "api.ready",
        version=__version__,
        provider=model_client.provider_name,
        model=model_client.model,
        research_agent=settings.research_agent_url,
    )
    try:
        yield
    finally:
        app.state.workflow_ready = False
        await workflow.aclose()
        if overrides.get("research_client") is None:
            await research_client.aclose()
        if owns_broker:
            await broker.aclose()
        if overrides.get("model_client") is None:
            await model_client.aclose()
            set_model_client(None)
        log.info("api.stopped")


def create_app(
    *,
    broker: ToolBroker | None = None,
    research_client: ResearchAgentClient | None = None,
    model_client=None,
) -> FastAPI:
    """Build the application.

    The three override parameters exist so tests can supply an already-started
    broker, an A2A client bound to an in-process transport, or a specific
    provider. Production passes none of them.
    """
    app = FastAPI(
        title="Agent Mesh - Compliance Review API",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    app.state.overrides = {
        "broker": broker,
        "research_client": research_client,
        "model_client": model_client,
    }

    @app.middleware("http")
    async def correlation_middleware(request: Request, call_next):
        """Attach a correlation id to every request and every log line under it."""
        correlation_id = request.headers.get("X-Correlation-ID") or new_correlation_id()
        request.state.correlation_id = correlation_id
        with log_context(correlation_id=correlation_id, path=request.url.path):
            response = await call_next(request)
        response.headers["X-Correlation-ID"] = correlation_id
        return response

    _install_error_handlers(app)

    app.include_router(health.router)
    app.include_router(reviews.router)
    app.include_router(tickets.router)

    @app.get("/", include_in_schema=False)
    async def root() -> dict:
        return {
            "service": "agent-mesh",
            "version": __version__,
            "docs": "/docs",
            "health": "/health",
        }

    return app


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AgentMeshError)
    async def _domain_error(request: Request, exc: AgentMeshError) -> JSONResponse:
        correlation_id = getattr(request.state, "correlation_id", None)
        logger = log.warning if exc.status_code < 500 else log.error
        logger(
            "api.error",
            code=exc.code,
            status=exc.status_code,
            path=request.url.path,
            detail=exc.detail,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorResponse(
                error=exc.code,
                message=exc.message,
                detail=exc.detail,
                correlation_id=correlation_id,
            ).model_dump(),
        )

    @app.exception_handler(RequestValidationError)
    async def _request_validation(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        issues = [
            {"field": ".".join(str(p) for p in e["loc"][1:]) or "body", "problem": e["msg"]}
            for e in exc.errors()
        ][:10]
        return JSONResponse(
            status_code=422,
            content=ErrorResponse(
                error="request_validation_failed",
                message="The request body did not validate",
                detail={"issues": issues},
                correlation_id=getattr(request.state, "correlation_id", None),
            ).model_dump(),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorResponse(
                error=f"http_{exc.status_code}",
                message=str(exc.detail),
                correlation_id=getattr(request.state, "correlation_id", None),
            ).model_dump(),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.error(
            "api.unhandled_error",
            error_type=type(exc).__name__,
            path=request.url.path,
            exc_info=exc,
        )
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(
                error="internal_error",
                message="An unexpected error occurred",
                detail={"error_type": type(exc).__name__},
                correlation_id=getattr(request.state, "correlation_id", None),
            ).model_dump(),
        )


app = create_app()


def run() -> None:
    import uvicorn

    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)
    uvicorn.run(
        "agentmesh.api.main:app",
        host=settings.api_host,
        port=settings.api_port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    run()
