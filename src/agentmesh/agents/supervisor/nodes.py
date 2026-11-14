"""Supervisor nodes.

Each node is a plain async function taking state and returning a partial state
update. They are grouped on :class:`SupervisorNodes` so that the dependencies
(tool broker, research client, model client) are injected once rather than
reached for through module globals - which is what makes the graph testable
with fakes.

Ordering is deliberate. Validation, redaction and screening all run before the
first prompt is built, so no unredacted text and no unscreened instruction ever
reaches a provider.
"""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from agentmesh.agents.a2a_client import ResearchAgentClient
from agentmesh.agents.supervisor.prompts import (
    FINDINGS_SYSTEM,
    PLANNER_SYSTEM,
    build_findings_prompt,
    build_planner_prompt,
)
from agentmesh.agents.supervisor.state import SupervisorState, timeline_entry
from agentmesh.config import Settings, get_settings
from agentmesh.errors import (
    ProviderError,
    RemoteAgentError,
    SecurityViolation,
    ToolInvocationError,
    ValidationFailure,
)
from agentmesh.guardrails.audit import AuditAction, audit
from agentmesh.guardrails.injection import Channel, Verdict, get_screener
from agentmesh.guardrails.permissions import AgentRole
from agentmesh.guardrails.pii import get_redactor
from agentmesh.guardrails.validation import parse_model_json
from agentmesh.mcp_client.broker import ToolBroker, get_broker
from agentmesh.models.common import ReviewStatus, Severity, SourceKind
from agentmesh.models.findings import ComplianceReport
from agentmesh.models.research import ResearchPlan, ResearchRequest
from agentmesh.models.tickets import TicketCreateRequest
from agentmesh.observability import get_logger
from agentmesh.providers.base import ModelClient, ModelRequest

log = get_logger(__name__)

MIN_DOCUMENT_CHARS = 20
MAX_FINDINGS_ATTEMPTS = 2
POLICY_HITS_PER_TOPIC = 3
GRAPH_LOOKUPS = 5

# Severity at or above which a human must sign off. Everything reaches the
# interrupt anyway in this build; the threshold is what decides whether a
# ticket is proposed at all.
TICKET_SEVERITY_FLOOR = Severity.LOW


class SupervisorNodes:
    """The node implementations, with their dependencies."""

    def __init__(
        self,
        *,
        model_client: ModelClient,
        broker: ToolBroker | None = None,
        research_client: ResearchAgentClient | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.model = model_client
        self._broker = broker
        self._research = research_client

    @property
    def broker(self) -> ToolBroker:
        return self._broker or get_broker()

    @property
    def research_client(self) -> ResearchAgentClient:
        if self._research is None:
            self._research = ResearchAgentClient(settings=self.settings)
        return self._research

    # -- 1. input validation -------------------------------------------------

    async def validate_input(self, state: SupervisorState) -> dict[str, Any]:
        """Reject anything that cannot be reviewed, before spending a token."""
        review_id = state["review_id"]
        text = state.get("document_text", "")

        if len(text.strip()) < MIN_DOCUMENT_CHARS:
            return _fail(
                "validate_input",
                "Document text is too short to review",
                "ValidationFailure",
                status=ReviewStatus.BLOCKED,
            )
        if not state.get("document_id"):
            return _fail(
                "validate_input",
                "document_id is required",
                "ValidationFailure",
                status=ReviewStatus.BLOCKED,
            )

        audit(
            AuditAction.REVIEW_SUBMITTED,
            review_id=review_id,
            actor=state.get("requested_by", "unknown"),
            detail={
                "document_id": state["document_id"],
                "document_chars": len(text),
                "has_instructions": bool(state.get("instructions")),
            },
        )
        return {
            "status": ReviewStatus.RUNNING.value,
            "current_node": "validate_input",
            "timeline": [timeline_entry("validate_input", document_chars=len(text))],
        }

    # -- 2. PII redaction ------------------------------------------------------

    async def redact_pii(self, state: SupervisorState) -> dict[str, Any]:
        """Replace PII with placeholders before any prompt exists.

        The vault keeps the mapping under the review id. State keeps only the
        redacted text and a count by entity type.
        """
        review_id = state["review_id"]
        redactor = get_redactor()

        document = redactor.redact(state["document_text"], scope=review_id)
        instructions = (
            redactor.redact(state["instructions"], scope=review_id).text
            if state.get("instructions")
            else ""
        )

        summary = {
            "engine": document.engine,
            "entities": document.summary(),
            "redacted_values": document.redacted_count,
            "chars_before": len(state["document_text"]),
            "chars_after": len(document.text),
        }
        audit(
            AuditAction.PII_REDACTED,
            review_id=review_id,
            detail=summary,
        )
        return {
            "document_text": document.text,
            "instructions": instructions,
            "pii_summary": summary,
            "current_node": "redact_pii",
            "timeline": [
                timeline_entry(
                    "redact_pii",
                    engine=document.engine,
                    redacted_values=document.redacted_count,
                )
            ],
        }

    # -- 3. injection screening -------------------------------------------------

    async def screen_injection(self, state: SupervisorState) -> dict[str, Any]:
        """Screen the reviewer instructions and the document.

        Instructions come from a human and a strong hit blocks the review.
        The document is the subject of the review, so a hit there is sanitised
        and recorded rather than fatal.
        """
        review_id = state["review_id"]
        screener = get_screener()
        events: list[dict] = []
        updates: dict[str, Any] = {"current_node": "screen_injection"}

        if state.get("instructions"):
            verdict = screener.screen(
                state["instructions"], Channel.USER_INSTRUCTION, source="reviewer_instructions"
            )
            events.append({**verdict.as_event(), "target": "instructions"})
            if verdict.verdict is Verdict.BLOCKED:
                audit(
                    AuditAction.INJECTION_BLOCKED,
                    review_id=review_id,
                    actor=state.get("requested_by", "unknown"),
                    outcome="blocked",
                    detail=verdict.as_event(),
                )
                return {
                    **_fail(
                        "screen_injection",
                        "Reviewer instructions were rejected by the injection screener",
                        "SecurityViolation",
                        status=ReviewStatus.BLOCKED,
                    ),
                    "guardrail_events": events,
                }
            updates["instructions"] = verdict.sanitized_text

        document_verdict = screener.screen(
            state["document_text"], Channel.DOCUMENT, source=f"document:{state['document_id']}"
        )
        events.append({**document_verdict.as_event(), "target": "document"})
        if document_verdict.hits:
            # Sanitise for prompting, but keep the fact visible downstream so the
            # findings prompt and the human both know the document tried this.
            updates["document_text"] = document_verdict.sanitized_text
            log.warning(
                "guardrail.document_injection",
                review_id=review_id,
                rules=document_verdict.rule_ids,
            )

        audit(
            AuditAction.INJECTION_SCREENED,
            review_id=review_id,
            outcome="suspicious" if document_verdict.hits else "ok",
            detail={"events": events},
        )
        updates["guardrail_events"] = events
        updates["timeline"] = [
            timeline_entry(
                "screen_injection",
                instruction_verdict=events[0]["verdict"] if state.get("instructions") else "skipped",
                document_verdict=document_verdict.verdict.value,
            )
        ]
        return updates

    # -- 4. planning -------------------------------------------------------------

    async def plan_research(self, state: SupervisorState) -> dict[str, Any]:
        """Ask the model what regulatory questions this document raises."""
        review_id = state["review_id"]
        prompt = build_planner_prompt(
            review_id=review_id,
            document_id=state["document_id"],
            document_title=state.get("document_title", ""),
            document_text=state["document_text"],
            instructions=state.get("instructions", ""),
            jurisdiction=state.get("jurisdiction", "IN"),
        )

        try:
            response = await self.model.complete(
                ModelRequest(
                    system=PLANNER_SYSTEM,
                    user=prompt,
                    max_output_tokens=self.settings.model_max_output_tokens,
                    temperature=self.settings.model_temperature,
                    json_schema=ResearchPlan.model_json_schema(),
                    schema_name="research_plan",
                )
            )
            plan = parse_model_json(response.text, ResearchPlan, context="research_plan")
        except (ProviderError, ValidationFailure) as exc:
            return _fail("plan_research", exc.message, type(exc).__name__)

        log.info(
            "supervisor.plan_ready",
            review_id=review_id,
            topics=[t.topic_id for t in plan.topics],
        )
        return {
            "plan": plan.model_dump(mode="json"),
            "current_node": "plan_research",
            "timeline": [timeline_entry("plan_research", topics=len(plan.topics))],
        }

    # -- 5. research delegation (A2A) ----------------------------------------------

    async def delegate_research(self, state: SupervisorState) -> dict[str, Any]:
        """Hand the plan to the research agent over A2A.

        A failed delegation does not fail the review: the supervisor records a
        degraded research result and carries on with its own retrieval, and the
        degradation is surfaced to the human.
        """
        review_id = state["review_id"]
        plan = state.get("plan") or {}
        topics = plan.get("topics") or []

        request = ResearchRequest(
            review_id=review_id,
            jurisdiction=state.get("jurisdiction", "IN"),
            document_summary=plan.get("summary", "")[:4000],
            topics=topics,
        )

        try:
            result = await self.research_client.research(request)
            research = result.model_dump(mode="json")
            detail: dict[str, Any] = {
                "findings": len(result.findings),
                "degraded": result.degraded,
            }
        except (RemoteAgentError, ValidationFailure) as exc:
            log.warning(
                "supervisor.research_unavailable",
                review_id=review_id,
                error_type=type(exc).__name__,
            )
            audit(
                AuditAction.RESEARCH_FAILED,
                review_id=review_id,
                outcome="degraded",
                detail={"error": type(exc).__name__, "message": exc.message[:200]},
            )
            research = {
                "review_id": review_id,
                "agent": "regulatory-research-agent",
                "summary": (
                    "The research agent could not be reached, so this review relies on "
                    "the supervisor's own document retrieval."
                ),
                "findings": [],
                "consulted_documents": [],
                "unresolved_topics": [t.get("topic_id", "") for t in topics],
                "degraded": True,
                "notes": [f"A2A delegation failed: {type(exc).__name__}"],
            }
            detail = {"findings": 0, "degraded": True, "error": type(exc).__name__}

        return {
            "research": research,
            "current_node": "delegate_research",
            "timeline": [timeline_entry("delegate_research", **detail)],
        }

    # -- 6. policy retrieval -------------------------------------------------------

    async def retrieve_policies(self, state: SupervisorState) -> dict[str, Any]:
        """Search the corpus directly, in addition to what research returned.

        The research agent searches the regulatory collection. The supervisor
        also searches internal policies, because a finding often needs the
        firm's other policies as context, and the research agent is not allowed
        to form a view on those.
        """
        review_id = state["review_id"]
        plan = state.get("plan") or {}
        evidence: list[dict] = []
        seen: set[str] = set()

        for topic in (plan.get("topics") or [])[:6]:
            query = " ".join(topic.get("keywords") or topic.get("question", "").split()[:8])
            if not query.strip():
                continue
            try:
                response = await self.broker.call(
                    AgentRole.SUPERVISOR,
                    "search_policies",
                    {"query": query, "limit": POLICY_HITS_PER_TOPIC},
                    review_id=review_id,
                )
            except ToolInvocationError as exc:
                log.warning(
                    "supervisor.policy_search_failed",
                    review_id=review_id,
                    topic=topic.get("topic_id"),
                    error=exc.message[:160],
                )
                continue

            if not response.get("ok", True):
                continue

            for hit in response.get("hits", []):
                key = hit.get("passage_id") or f"{hit.get('document_id')}:{hit.get('clause')}"
                if key in seen:
                    continue
                seen.add(key)
                evidence.append(
                    {
                        "topic_id": topic.get("topic_id", ""),
                        "source_kind": (
                            SourceKind.INTERNAL_POLICY.value
                            if hit.get("regulator", "").upper() == "INTERNAL"
                            else SourceKind.REGULATION.value
                        ),
                        "document_id": hit.get("document_id", ""),
                        "title": hit.get("title", ""),
                        "clause": hit.get("clause"),
                        "page": hit.get("page"),
                        "quote": hit.get("snippet", "")[:1200],
                        "score": hit.get("score", 0.0),
                        "provenance": hit.get("provenance", "unknown"),
                        "retrieved_by": "search_policies",
                    }
                )

        log.info("supervisor.policies_retrieved", review_id=review_id, passages=len(evidence))
        return {
            "policy_evidence": evidence,
            "current_node": "retrieve_policies",
            "timeline": [timeline_entry("retrieve_policies", passages=len(evidence))],
        }

    # -- 7. graph lookup ---------------------------------------------------------

    async def lookup_graph(self, state: SupervisorState) -> dict[str, Any]:
        """Resolve controls and owners for the topics in scope."""
        review_id = state["review_id"]
        plan = state.get("plan") or {}
        terms: list[str] = []
        for term in (plan.get("graph_entities") or []) + [
            t.get("topic_id", "") for t in plan.get("topics") or []
        ]:
            if term and term not in terms:
                terms.append(term)

        rows: list[dict] = []
        for term in terms[:GRAPH_LOOKUPS]:
            try:
                response = await self.broker.call(
                    AgentRole.SUPERVISOR,
                    "find_related_controls",
                    {"term": term},
                    review_id=review_id,
                )
            except ToolInvocationError as exc:
                log.warning(
                    "supervisor.graph_lookup_failed",
                    review_id=review_id,
                    term=term,
                    error=exc.message[:160],
                )
                continue
            if not response.get("ok", True):
                continue

            for control in response.get("controls", []):
                rows.append(
                    {
                        "term": term,
                        "control_id": control.get("id"),
                        "control_name": control.get("name"),
                        "status": control.get("status", "unknown"),
                        "last_tested": control.get("last_tested"),
                        "covers_requirements": control.get("covers_requirements", []),
                        "owners": [
                            {"id": o.get("id"), "name": o.get("name"), "team": o.get("team")}
                            for o in control.get("owners", [])
                        ],
                    }
                )

        log.info("supervisor.graph_resolved", review_id=review_id, controls=len(rows))
        return {
            "graph_evidence": rows,
            "current_node": "lookup_graph",
            "timeline": [timeline_entry("lookup_graph", controls=len(rows), terms=len(terms[:GRAPH_LOOKUPS]))],
        }

    # -- 8. findings ---------------------------------------------------------------

    async def generate_findings(self, state: SupervisorState) -> dict[str, Any]:
        """Produce the compliance report from everything gathered so far."""
        review_id = state["review_id"]
        attempts = dict(state.get("attempts") or {})
        attempt = attempts.get("generate_findings", 0) + 1

        catalog = _evidence_catalog(state)
        prompt = build_findings_prompt(
            review_id=review_id,
            document_id=state["document_id"],
            document_title=state.get("document_title", ""),
            document_text=state["document_text"],
            instructions=state.get("instructions", ""),
            research=state.get("research") or {},
            evidence_catalog=catalog,
            graph_evidence=state.get("graph_evidence") or [],
        )

        try:
            response = await self.model.complete(
                ModelRequest(
                    system=FINDINGS_SYSTEM,
                    user=prompt,
                    max_output_tokens=self.settings.model_max_output_tokens,
                    temperature=self.settings.model_temperature,
                    json_schema=ComplianceReport.model_json_schema(),
                    schema_name="compliance_report",
                )
            )
        except ProviderError as exc:
            return {
                **_fail("generate_findings", exc.message, type(exc).__name__),
                "attempts": {"generate_findings": attempt},
            }

        return {
            "report": {"_raw": response.text, "_provider": response.provider,
                       "_model": response.model},
            "attempts": {"generate_findings": attempt},
            "current_node": "generate_findings",
            "timeline": [
                timeline_entry(
                    "generate_findings",
                    attempt=attempt,
                    provider=response.provider,
                    evidence_items=len(catalog),
                )
            ],
        }

    # -- 9. output validation ----------------------------------------------------

    async def validate_output(self, state: SupervisorState) -> dict[str, Any]:
        """Validate the report and check every citation against the catalogue.

        Schema validity is not enough. A model can return a perfectly shaped
        report citing a document that was never retrieved, so citations are
        checked against the evidence catalogue the prompt was built from and
        unsupported findings are dropped.
        """
        review_id = state["review_id"]
        raw = (state.get("report") or {}).get("_raw", "")

        try:
            report = parse_model_json(raw, ComplianceReport, context="compliance_report")
        except ValidationFailure as exc:
            audit(
                AuditAction.OUTPUT_REJECTED,
                review_id=review_id,
                outcome="rejected",
                detail={"issues": exc.detail.get("issues", [])[:5]},
            )
            return {
                "error": exc.message,
                "error_type": "ValidationFailure",
                "failed_node": "validate_output",
                "current_node": "validate_output",
                "timeline": [timeline_entry("validate_output", outcome="invalid")],
            }

        known_ids = {item["document_id"] for item in _evidence_catalog(state)}
        kept = []
        dropped: list[str] = []
        for finding in report.findings:
            supported = [e for e in finding.evidence if e.document_id in known_ids]
            if not supported:
                dropped.append(finding.finding_id)
                continue
            finding.evidence = supported
            kept.append(finding)

        if dropped:
            log.warning(
                "supervisor.unsupported_findings_dropped",
                review_id=review_id,
                dropped=dropped,
            )
            audit(
                AuditAction.OUTPUT_REJECTED,
                review_id=review_id,
                outcome="partial",
                detail={"dropped_findings": dropped, "reason": "citation_not_in_catalog"},
            )
            report.findings = kept
            if dropped:
                report.caveats = (
                    report.caveats
                    + [f"{len(dropped)} finding(s) were dropped for citing unretrieved sources."]
                )[:20]

        report.review_id = review_id
        report.document_id = state["document_id"]
        report.model_provider = (state.get("report") or {}).get("_provider", "")
        report.model_name = (state.get("report") or {}).get("_model", "")
        report.research_degraded = bool((state.get("research") or {}).get("degraded"))

        log.info(
            "supervisor.report_validated",
            review_id=review_id,
            findings=len(report.findings),
            dropped=len(dropped),
            highest_severity=report.highest_severity.value if report.highest_severity else None,
        )
        return {
            "report": report.model_dump(mode="json"),
            "current_node": "validate_output",
            "timeline": [
                timeline_entry(
                    "validate_output",
                    findings=len(report.findings),
                    dropped=len(dropped),
                )
            ],
        }

    # -- 10. approval proposal ------------------------------------------------------

    async def prepare_approval(self, state: SupervisorState) -> dict[str, Any]:
        """Build the exact ticket that will be written if a human approves."""
        review_id = state["review_id"]
        report = ComplianceReport.model_validate(state["report"])

        if not report.findings:
            return {
                "status": ReviewStatus.COMPLETED.value,
                "current_node": "prepare_approval",
                "timeline": [timeline_entry("prepare_approval", outcome="no_findings")],
            }

        severity = report.highest_severity or Severity.INFO
        if severity.rank < TICKET_SEVERITY_FLOOR.rank:
            return {
                "status": ReviewStatus.COMPLETED.value,
                "current_node": "prepare_approval",
                "timeline": [
                    timeline_entry("prepare_approval", outcome="below_threshold",
                                   severity=severity.value)
                ],
            }

        owners = sorted(
            {
                owner["name"]
                for row in state.get("graph_evidence") or []
                for owner in row.get("owners", [])
                if owner.get("name")
            }
        )[:10]

        proposal = TicketCreateRequest(
            review_id=review_id,
            document_id=state["document_id"],
            document_title=state.get("document_title", ""),
            title=f"Compliance review: {state.get('document_title') or state['document_id']}"[:240],
            summary=report.executive_summary,
            severity=severity,
            findings=report.findings,
            assignees=owners,
            requested_by=state.get("requested_by", "unknown"),
        )

        audit(
            AuditAction.APPROVAL_REQUESTED,
            review_id=review_id,
            detail={
                "severity": severity.value,
                "finding_count": len(report.findings),
                "assignees": owners,
            },
        )
        return {
            "pending_ticket": proposal.model_dump(mode="json"),
            "status": ReviewStatus.AWAITING_APPROVAL.value,
            "current_node": "prepare_approval",
            "timeline": [
                timeline_entry(
                    "prepare_approval",
                    severity=severity.value,
                    findings=len(report.findings),
                )
            ],
        }

    # -- 11. the interrupt ------------------------------------------------------------

    async def await_approval(self, state: SupervisorState) -> dict[str, Any]:
        """Stop here until a human decides.

        ``interrupt`` suspends the graph and persists the checkpoint. Execution
        does not resume until the API calls back with a decision, which may be
        after the process has restarted.

        The resume payload is built by the API from the authenticated approval
        request. This node does not trust it blindly either: a decision other
        than approve/reject is treated as a rejection, and the grant it carries
        is verified downstream by the ticketing server, not here.
        """
        review_id = state["review_id"]
        proposal = state.get("pending_ticket") or {}

        decision_payload = interrupt(
            {
                "kind": "ticket_approval",
                "review_id": review_id,
                "document_id": state.get("document_id"),
                "severity": proposal.get("severity"),
                "finding_count": len(proposal.get("findings") or []),
                "proposed_ticket": proposal,
                "guardrail_events": state.get("guardrail_events") or [],
                "research_degraded": bool((state.get("research") or {}).get("degraded")),
            }
        )

        payload = decision_payload if isinstance(decision_payload, dict) else {}
        decision = str(payload.get("decision", "reject")).lower()
        if decision not in {"approve", "reject"}:
            log.warning(
                "supervisor.unknown_decision",
                review_id=review_id,
                decision=decision[:32],
            )
            decision = "reject"

        return {
            "approval_decision": decision,
            "approval_actor": str(payload.get("approved_by") or payload.get("actor") or "unknown"),
            "approval_note": str(payload.get("note") or "")[:1000],
            "approval_grant": payload.get("grant") or {},
            "current_node": "await_approval",
            "timeline": [timeline_entry("await_approval", decision=decision)],
        }

    # -- 12. ticket creation ------------------------------------------------------------

    async def create_ticket(self, state: SupervisorState) -> dict[str, Any]:
        """Call the ticketing tool with the grant the human's approval produced.

        This node cannot manufacture authorisation. If ``approval_grant`` is
        missing or invalid the tool refuses, and the review ends in a failed
        state with an audit record.
        """
        review_id = state["review_id"]
        grant = state.get("approval_grant") or {}
        proposal = state.get("pending_ticket") or {}

        if not grant:
            audit(
                AuditAction.TICKET_BLOCKED,
                review_id=review_id,
                outcome="denied",
                detail={"reason": "no_approval_grant_in_resume_payload"},
            )
            return _fail(
                "create_ticket",
                "No approval grant was supplied; ticket creation refused",
                "SecurityViolation",
                status=ReviewStatus.FAILED,
            )

        try:
            response = await self.broker.call(
                AgentRole.SUPERVISOR,
                "create_review_ticket",
                {"ticket": proposal, "approval_grant": grant},
                review_id=review_id,
            )
        except (ToolInvocationError, SecurityViolation) as exc:
            return _fail("create_ticket", exc.message, type(exc).__name__, status=ReviewStatus.FAILED)

        if not response.get("ok", False):
            reason = response.get("reason") or response.get("error") or "ticket creation refused"
            # A duplicate approval is not a failure of the review - the ticket
            # that the first approval created still stands.
            if response.get("error") == "duplicate_approval":
                return {
                    "ticket_id": response.get("ticket_id"),
                    "status": ReviewStatus.COMPLETED.value,
                    "current_node": "create_ticket",
                    "timeline": [
                        timeline_entry("create_ticket", outcome="duplicate",
                                       ticket_id=response.get("ticket_id"))
                    ],
                }
            return _fail("create_ticket", reason, "SecurityViolation", status=ReviewStatus.FAILED)

        log.info(
            "supervisor.ticket_created",
            review_id=review_id,
            ticket_id=response.get("ticket_id"),
            severity=response.get("severity"),
        )
        return {
            "ticket_id": response.get("ticket_id"),
            "status": ReviewStatus.COMPLETED.value,
            "current_node": "create_ticket",
            "timeline": [
                timeline_entry(
                    "create_ticket",
                    ticket_id=response.get("ticket_id"),
                    approved_by=response.get("approved_by"),
                )
            ],
        }

    # -- 13. terminal nodes ----------------------------------------------------------

    async def finalise_rejected(self, state: SupervisorState) -> dict[str, Any]:
        review_id = state["review_id"]
        note = state.get("approval_note") or ""
        audit(
            AuditAction.APPROVAL_REJECTED,
            review_id=review_id,
            actor=state.get("approval_actor", "unknown"),
            outcome="rejected",
            detail={"note": note[:200]},
        )
        return {
            "status": ReviewStatus.REJECTED.value,
            "rejection_reason": note or "Rejected by reviewer",
            "current_node": "finalise_rejected",
            "timeline": [timeline_entry("finalise_rejected", decision="reject")],
        }

    async def complete(self, state: SupervisorState) -> dict[str, Any]:
        status = state.get("status") or ReviewStatus.COMPLETED.value
        if status in {ReviewStatus.RUNNING.value, ReviewStatus.AWAITING_APPROVAL.value}:
            status = ReviewStatus.COMPLETED.value
        return {
            "status": status,
            "current_node": "complete",
            "timeline": [timeline_entry("complete", status=status)],
        }

    async def handle_error(self, state: SupervisorState) -> dict[str, Any]:
        review_id = state["review_id"]
        status = state.get("status")
        terminal = (
            ReviewStatus.BLOCKED.value
            if status == ReviewStatus.BLOCKED.value
            else ReviewStatus.FAILED.value
        )
        audit(
            AuditAction.WORKFLOW_FAILED,
            review_id=review_id,
            outcome=terminal,
            detail={
                "failed_node": state.get("failed_node"),
                "error_type": state.get("error_type"),
                "error": (state.get("error") or "")[:300],
            },
        )
        log.error(
            "supervisor.workflow_failed",
            review_id=review_id,
            failed_node=state.get("failed_node"),
            error_type=state.get("error_type"),
        )
        return {
            "status": terminal,
            "current_node": "handle_error",
            "timeline": [
                timeline_entry(
                    "handle_error",
                    failed_node=state.get("failed_node", ""),
                    error_type=state.get("error_type", ""),
                )
            ],
        }


# -- helpers --------------------------------------------------------------------


def _fail(
    node: str,
    message: str,
    error_type: str,
    *,
    status: ReviewStatus = ReviewStatus.FAILED,
) -> dict[str, Any]:
    return {
        "error": message,
        "error_type": error_type,
        "failed_node": node,
        "status": status.value,
        "current_node": node,
        "timeline": [timeline_entry(node, outcome="error", error_type=error_type)],
    }


def _evidence_catalog(state: SupervisorState) -> list[dict[str, Any]]:
    """Everything the model is permitted to cite, in one normalised list.

    Built from the research agent's evidence plus the supervisor's own
    retrieval. :meth:`SupervisorNodes.validate_output` checks citations against
    this, which is why it is computed the same way in both places.
    """
    catalog: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None]] = set()

    research = state.get("research") or {}
    for finding in research.get("findings", []):
        for evidence in finding.get("evidence", []):
            key = (evidence.get("document_id", ""), evidence.get("clause"))
            if not key[0] or key in seen:
                continue
            seen.add(key)
            catalog.append(
                {
                    "source_kind": evidence.get("source_kind", SourceKind.REGULATION.value),
                    "document_id": evidence.get("document_id", ""),
                    "title": evidence.get("title", ""),
                    "clause": evidence.get("clause"),
                    "page": evidence.get("page"),
                    "quote": evidence.get("quote", ""),
                    "retrieved_by": evidence.get("retrieved_by", "research_agent"),
                    "suggested_severity": finding.get("suggested_severity"),
                    "via": "research_agent",
                }
            )

    for item in state.get("policy_evidence") or []:
        key = (item.get("document_id", ""), item.get("clause"))
        if not key[0] or key in seen:
            continue
        seen.add(key)
        catalog.append(
            {
                "source_kind": item.get("source_kind", SourceKind.REGULATION.value),
                "document_id": item["document_id"],
                "title": item.get("title", ""),
                "clause": item.get("clause"),
                "page": item.get("page"),
                "quote": item.get("quote", ""),
                "retrieved_by": item.get("retrieved_by", "search_policies"),
                "via": "supervisor",
            }
        )

    # Attach control-graph context to the catalogue entries it relates to, so a
    # finding can name a control without the model inventing one.
    controls_by_term: dict[str, list[dict]] = {}
    for row in state.get("graph_evidence") or []:
        controls_by_term.setdefault(row.get("term", ""), []).append(row)

    for entry in catalog:
        related = controls_by_term.get(entry.get("topic_id", "")) or []
        if related:
            entry["related_controls"] = [r["control_id"] for r in related if r.get("control_id")]
            entry["control_owners"] = [
                o["name"] for r in related for o in r.get("owners", []) if o.get("name")
            ]

    return catalog
