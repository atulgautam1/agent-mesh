"""Graph assembly and the checkpointed runtime.

The topology:

    START -> validate_input -> redact_pii -> screen_injection
          -> plan_research -> delegate_research -> retrieve_policies
          -> lookup_graph -> generate_findings -> validate_output
          -> prepare_approval -> await_approval  [INTERRUPT]
          -> create_ticket -> complete -> END

with an error edge out of every node that can fail, and a retry edge from
validate_output back to generate_findings.

:class:`SupervisorWorkflow` owns the compiled graph and the checkpointer. The
API holds one instance for the process lifetime; the checkpointer's SQLite file
is what lets a review that is waiting for approval survive a restart.
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from agentmesh.agents.a2a_client import ResearchAgentClient
from agentmesh.agents.supervisor.nodes import MAX_FINDINGS_ATTEMPTS, SupervisorNodes
from agentmesh.agents.supervisor.state import SupervisorState, initial_state
from agentmesh.config import Settings, get_settings
from agentmesh.errors import Conflict, NotFound
from agentmesh.mcp_client.broker import ToolBroker, get_broker
from agentmesh.models.common import ReviewStatus
from agentmesh.observability import get_logger, log_context
from agentmesh.providers.base import ModelClient
from agentmesh.providers.registry import get_model_client

log = get_logger(__name__)

# Nodes that can set an error and therefore need an edge to handle_error.
_FALLIBLE = (
    "validate_input",
    "screen_injection",
    "plan_research",
    "create_ticket",
)


def _errored(state: SupervisorState) -> bool:
    return bool(state.get("error"))


def build_graph(nodes: SupervisorNodes) -> StateGraph:
    """Wire the node functions into a graph. No checkpointer attached yet."""
    graph = StateGraph(SupervisorState)

    graph.add_node("validate_input", nodes.validate_input)
    graph.add_node("redact_pii", nodes.redact_pii)
    graph.add_node("screen_injection", nodes.screen_injection)
    graph.add_node("plan_research", nodes.plan_research)
    graph.add_node("delegate_research", nodes.delegate_research)
    graph.add_node("retrieve_policies", nodes.retrieve_policies)
    graph.add_node("lookup_graph", nodes.lookup_graph)
    graph.add_node("generate_findings", nodes.generate_findings)
    graph.add_node("validate_output", nodes.validate_output)
    graph.add_node("prepare_approval", nodes.prepare_approval)
    graph.add_node("await_approval", nodes.await_approval)
    graph.add_node("create_ticket", nodes.create_ticket)
    graph.add_node("finalise_rejected", nodes.finalise_rejected)
    graph.add_node("complete", nodes.complete)
    graph.add_node("handle_error", nodes.handle_error)

    graph.add_edge(START, "validate_input")

    def guard(next_node: str):
        """Continue to ``next_node`` unless the previous node recorded an error."""

        def _route(state: SupervisorState) -> str:
            return "handle_error" if _errored(state) else next_node

        return _route

    graph.add_conditional_edges(
        "validate_input",
        guard("redact_pii"),
        {"redact_pii": "redact_pii", "handle_error": "handle_error"},
    )
    graph.add_edge("redact_pii", "screen_injection")
    graph.add_conditional_edges(
        "screen_injection",
        guard("plan_research"),
        {"plan_research": "plan_research", "handle_error": "handle_error"},
    )
    graph.add_conditional_edges(
        "plan_research",
        guard("delegate_research"),
        {"delegate_research": "delegate_research", "handle_error": "handle_error"},
    )
    # Research delegation never fails the review; it degrades.
    graph.add_edge("delegate_research", "retrieve_policies")
    graph.add_edge("retrieve_policies", "lookup_graph")
    graph.add_edge("lookup_graph", "generate_findings")
    graph.add_conditional_edges(
        "generate_findings",
        guard("validate_output"),
        {"validate_output": "validate_output", "handle_error": "handle_error"},
    )

    def after_validation(state: SupervisorState) -> str:
        """Retry the model once on malformed output, then give up."""
        if not _errored(state):
            return "prepare_approval"
        attempts = (state.get("attempts") or {}).get("generate_findings", 0)
        if attempts < MAX_FINDINGS_ATTEMPTS:
            log.info(
                "supervisor.retrying_findings",
                review_id=state.get("review_id"),
                attempt=attempts,
            )
            return "generate_findings"
        return "handle_error"

    graph.add_conditional_edges(
        "validate_output",
        after_validation,
        {
            "prepare_approval": "prepare_approval",
            "generate_findings": "generate_findings",
            "handle_error": "handle_error",
        },
    )

    def needs_approval(state: SupervisorState) -> str:
        """Only pause when there is something to approve."""
        if state.get("status") == ReviewStatus.COMPLETED.value:
            return "complete"
        return "await_approval" if state.get("pending_ticket") else "complete"

    graph.add_conditional_edges(
        "prepare_approval",
        needs_approval,
        {"await_approval": "await_approval", "complete": "complete"},
    )

    def on_decision(state: SupervisorState) -> str:
        return (
            "create_ticket"
            if state.get("approval_decision") == "approve"
            else "finalise_rejected"
        )

    graph.add_conditional_edges(
        "await_approval",
        on_decision,
        {"create_ticket": "create_ticket", "finalise_rejected": "finalise_rejected"},
    )
    graph.add_conditional_edges(
        "create_ticket",
        guard("complete"),
        {"complete": "complete", "handle_error": "handle_error"},
    )
    graph.add_edge("finalise_rejected", END)
    graph.add_edge("complete", END)
    graph.add_edge("handle_error", END)

    return graph


class SupervisorWorkflow:
    """Owns the compiled graph, the checkpointer and the thread conventions."""

    def __init__(
        self,
        *,
        model_client: ModelClient | None = None,
        broker: ToolBroker | None = None,
        research_client: ResearchAgentClient | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.nodes = SupervisorNodes(
            model_client=model_client or get_model_client(),
            broker=broker or get_broker(),
            research_client=research_client,
            settings=self.settings,
        )
        self._graph = build_graph(self.nodes)
        self._app: Any = None
        self._saver: Any = None
        self._saver_cm: Any = None

    # -- lifecycle ----------------------------------------------------------

    async def start(self, *, checkpoint_path: str | None = None) -> None:
        """Open the checkpointer and compile the graph."""
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        if self._app is not None:
            return
        self.settings.ensure_dirs()
        path = checkpoint_path or str(self.settings.checkpoint_db_path)
        self._saver_cm = AsyncSqliteSaver.from_conn_string(path)
        self._saver = await self._saver_cm.__aenter__()
        self._app = self._graph.compile(checkpointer=self._saver)
        log.info("supervisor.ready", checkpoint_db=path)

    async def aclose(self) -> None:
        if self._saver_cm is not None:
            await self._saver_cm.__aexit__(None, None, None)
        self._saver_cm = None
        self._saver = None
        self._app = None

    @property
    def app(self):
        if self._app is None:
            raise RuntimeError("SupervisorWorkflow.start() has not been called")
        return self._app

    @staticmethod
    def config_for(thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    # -- running ------------------------------------------------------------

    async def start_review(
        self,
        *,
        review_id: str,
        thread_id: str,
        correlation_id: str,
        document_id: str,
        document_title: str,
        document_text: str,
        instructions: str,
        requested_by: str,
        jurisdiction: str = "IN",
    ) -> dict[str, Any]:
        """Run from START until the interrupt or a terminal state."""
        state = initial_state(
            review_id=review_id,
            thread_id=thread_id,
            correlation_id=correlation_id,
            document_id=document_id,
            document_title=document_title,
            document_text=document_text,
            instructions=instructions,
            requested_by=requested_by,
            jurisdiction=jurisdiction,
        )
        with log_context(review_id=review_id, correlation_id=correlation_id, agent="supervisor"):
            result = await self.app.ainvoke(state, config=self.config_for(thread_id))
            log.info(
                "supervisor.run_paused_or_done",
                status=result.get("status"),
                interrupted=bool(result.get("__interrupt__")),
            )
            return result

    async def resume(
        self,
        *,
        thread_id: str,
        payload: dict[str, Any],
        review_id: str | None = None,
    ) -> dict[str, Any]:
        """Resume a paused review with a human decision.

        ``payload`` is constructed by the API from the authenticated approval
        request, and carries the signed grant when the decision is approve.
        """
        snapshot = await self.app.aget_state(self.config_for(thread_id))
        if not snapshot.created_at:
            raise NotFound(
                "No checkpoint exists for this review",
                detail={"thread_id": thread_id},
            )
        if not snapshot.next:
            raise Conflict(
                "This review is not waiting for a decision",
                detail={
                    "thread_id": thread_id,
                    "status": snapshot.values.get("status"),
                    "ticket_id": snapshot.values.get("ticket_id"),
                },
            )

        with log_context(review_id=review_id or snapshot.values.get("review_id"), agent="supervisor"):
            result = await self.app.ainvoke(
                Command(resume=payload), config=self.config_for(thread_id)
            )
            log.info("supervisor.resumed", status=result.get("status"), decision=payload.get("decision"))
            return result

    # -- inspection ----------------------------------------------------------

    async def snapshot(self, thread_id: str):
        return await self.app.aget_state(self.config_for(thread_id))

    async def pending_interrupt(self, thread_id: str) -> dict[str, Any] | None:
        """The interrupt payload if this review is waiting, else None."""
        snapshot = await self.app.aget_state(self.config_for(thread_id))
        interrupts = getattr(snapshot, "interrupts", ()) or ()
        if not interrupts:
            return None
        value = interrupts[0].value
        return value if isinstance(value, dict) else {"value": value}

    async def is_waiting(self, thread_id: str) -> bool:
        snapshot = await self.app.aget_state(self.config_for(thread_id))
        return bool(snapshot.next) and bool(getattr(snapshot, "interrupts", ()) or ())

    def mermaid(self) -> str:
        """Render the topology. Used to keep the README diagram honest."""
        return self._graph.compile().get_graph().draw_mermaid()
