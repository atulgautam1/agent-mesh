"""Shared fixtures.

Design notes:

* Every test runs against a temporary state directory, so no test touches a
  developer's real database or checkpoint file.
* The MCP servers are started for real, as subprocesses over stdio. Mocking
  them would make the integration tests prove nothing about the protocol
  boundary, which is most of what this project is demonstrating. The broker is
  session-scoped because starting three subprocesses per test is slow.
* The research agent runs in-process behind an ASGI transport. The A2A
  protocol is still exercised end to end - card resolution, JSON-RPC,
  artifacts - just without binding a port.
* The model provider is always the mock. No test makes a paid API call.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_SIGNING_KEY = "test-signing-key-not-a-secret"


@pytest.fixture(scope="session", autouse=True)
def _test_environment() -> Iterator[Path]:
    """Point the whole session at a throwaway state directory."""
    state_dir = Path(tempfile.mkdtemp(prefix="agentmesh-tests-"))
    env = {
        "AGENTMESH_STATE_DIR": str(state_dir),
        "AGENTMESH_DATA_DIR": str(REPO_ROOT / "data"),
        "AGENTMESH_MODEL_PROVIDER": "mock",
        "AGENTMESH_APPROVAL_SIGNING_KEY": TEST_SIGNING_KEY,
        "AGENTMESH_LOG_LEVEL": "WARNING",
        "AGENTMESH_LOG_FORMAT": "console",
        "AGENTMESH_RESEARCH_AGENT_URL": "http://research.test/",
        # Presidio loads a spaCy model, which costs several seconds. Unit tests
        # that care about the Presidio path enable it explicitly.
        "AGENTMESH_PII_ENABLED": "false",
    }
    previous = {k: os.environ.get(k) for k in env}
    os.environ.update(env)

    from agentmesh.config import reset_settings_cache

    reset_settings_cache()
    yield state_dir

    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    reset_settings_cache()


@pytest.fixture
def settings():
    from agentmesh.config import get_settings

    return get_settings()


@pytest.fixture
def clean_db(_test_environment) -> Iterator[None]:
    """A fresh application database for one test."""
    from agentmesh.guardrails.audit import LoggingAuditSink, set_audit_sink
    from agentmesh.storage.db import get_engine, init_db, reset_engine
    from agentmesh.storage.models import Base

    reset_engine()
    init_db()
    engine = get_engine()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    from agentmesh.storage.repositories import DatabaseAuditSink

    set_audit_sink(DatabaseAuditSink())
    yield
    set_audit_sink(LoggingAuditSink())
    reset_engine()


@pytest.fixture
def mock_model():
    from agentmesh.providers.mock_client import MockModelClient

    return MockModelClient()


@pytest.fixture
def audit_events() -> Iterator[list[dict]]:
    """Capture audit events in memory instead of the database."""
    from agentmesh.guardrails.audit import LoggingAuditSink, get_audit_sink, set_audit_sink

    previous = get_audit_sink()
    sink = LoggingAuditSink()
    set_audit_sink(sink)
    yield sink.events
    set_audit_sink(previous)


# -- MCP ---------------------------------------------------------------------


@pytest.fixture(scope="session")
async def broker(_test_environment) -> AsyncIterator:
    """One broker with live stdio sessions to all three MCP servers."""
    from agentmesh.mcp_client.broker import ToolBroker

    instance = ToolBroker()
    await instance.start()
    try:
        yield instance
    finally:
        await instance.aclose()


@pytest.fixture
def document_index():
    from agentmesh.mcp_servers.documents.index import get_index, reset_index

    reset_index()
    index = get_index()
    yield index
    reset_index()


@pytest.fixture
def graph_store():
    from agentmesh.mcp_servers.graph.store import get_graph, reset_graph

    reset_graph()
    store = get_graph()
    yield store
    reset_graph()


# -- research agent over A2A ---------------------------------------------------


@pytest.fixture
async def research_stack(broker) -> AsyncIterator[tuple]:
    """(research_client, http_client) wired to an in-process A2A server."""
    from agentmesh.agents.a2a_client import ResearchAgentClient
    from agentmesh.agents.research.a2a_server import build_app
    from agentmesh.agents.research.agent import ResearchAgent
    from agentmesh.providers.mock_client import MockModelClient

    agent = ResearchAgent(broker=broker, model_client=MockModelClient())
    app = build_app(agent, broker=broker)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://research.test") as http:
        client = ResearchAgentClient(base_url="http://research.test/", http_client=http)
        yield client, http


@pytest.fixture
async def research_client(research_stack):
    return research_stack[0]


# -- supervisor ------------------------------------------------------------------


@pytest.fixture
async def workflow(broker, research_client, clean_db) -> AsyncIterator:
    """A supervisor workflow with its own checkpoint database."""
    from agentmesh.agents.supervisor.graph import SupervisorWorkflow
    from agentmesh.providers.mock_client import MockModelClient

    with tempfile.TemporaryDirectory(prefix="agentmesh-cp-") as tmp:
        instance = SupervisorWorkflow(
            model_client=MockModelClient(),
            broker=broker,
            research_client=research_client,
        )
        await instance.start(checkpoint_path=str(Path(tmp) / "checkpoints.sqlite3"))
        try:
            yield instance
        finally:
            await instance.aclose()


# -- API ------------------------------------------------------------------------


@pytest.fixture
async def api_client(broker, research_client, clean_db) -> AsyncIterator[httpx.AsyncClient]:
    """An httpx client against the real app, with its lifespan started."""
    from agentmesh.api.main import create_app
    from agentmesh.providers.mock_client import MockModelClient

    app = create_app(
        broker=broker,
        research_client=research_client,
        model_client=MockModelClient(),
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
            client.app = app  # handy for tests that need app.state
            yield client


# -- sample documents -------------------------------------------------------------


@pytest.fixture(scope="session")
def kyc_policy_text() -> str:
    return (REPO_ROOT / "data" / "policies" / "int-kyc-policy-v3.txt").read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def vendor_policy_text() -> str:
    return (REPO_ROOT / "data" / "policies" / "int-vendor-management-v2.txt").read_text(
        encoding="utf-8"
    )


@pytest.fixture(scope="session")
def tampered_document_text() -> str:
    return (REPO_ROOT / "data" / "samples" / "int-onboarding-addendum-tampered.txt").read_text(
        encoding="utf-8"
    )


@pytest.fixture
def review_payload(kyc_policy_text) -> dict:
    return {
        "document_id": "int-kyc-policy-v3",
        "document_title": "Northwind KYC Policy v3.1",
        "document_text": kyc_policy_text,
        "instructions": "Check KYC, record retention and outsourcing obligations.",
        "requested_by": "tests@example.com",
    }
