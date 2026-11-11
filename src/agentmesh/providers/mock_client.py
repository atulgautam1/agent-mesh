"""Deterministic provider used by the test suite and by the default local run.

This is not a stub that returns a fixed blob. It reads the structured blocks
the prompts embed (``<evidence_catalog>`` and ``<topics>``) and builds a
schema-valid response from the material that was actually retrieved, so:

* every citation in a mock run points at a document the MCP server really
  returned, rather than an invented clause;
* the full workflow - planning, delegation, findings, validation, approval -
  exercises the same code paths it would with a real provider;
* tests are deterministic without being vacuous.

Tests that need a specific payload can push one with :meth:`queue_response`,
and failure handling is exercised with :meth:`queue_failure`.
"""

from __future__ import annotations

import json
import re
import time
from collections import deque
from typing import Any

from agentmesh.observability import get_logger
from agentmesh.providers.base import ModelClient, ModelRequest, ModelResponse

log = get_logger(__name__)

CATALOG_RE = re.compile(r"<evidence_catalog>\s*(.*?)\s*</evidence_catalog>", re.DOTALL)
TOPICS_RE = re.compile(r"<topics>\s*(.*?)\s*</topics>", re.DOTALL)
REVIEW_RE = re.compile(r"<review_id>\s*(.*?)\s*</review_id>")
DOCUMENT_RE = re.compile(r"<document_id>\s*(.*?)\s*</document_id>")

# Keyword -> (topic id, question, regulator) used by the planning response.
TOPIC_SEEDS: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (
        ("kyc", "know your customer", "customer identification", "cdd"),
        "kyc-onboarding",
        "What customer identification and due diligence steps are mandatory at onboarding?",
        "RBI",
    ),
    (
        ("aml", "money laundering", "suspicious transaction", "str"),
        "aml-monitoring",
        "What transaction monitoring and suspicious transaction reporting duties apply?",
        "RBI",
    ),
    (
        ("retention", "record keeping", "records", "archive"),
        "record-retention",
        "How long must customer records and transaction records be retained?",
        "RBI",
    ),
    (
        ("outsourc", "third party", "vendor", "service provider"),
        "outsourcing-governance",
        "What governance applies to outsourced activities and service providers?",
        "RBI",
    ),
    (
        ("cyber", "security", "incident", "breach", "data protection"),
        "cyber-incident-reporting",
        "What are the cyber incident reporting timelines and security baselines?",
        "SEBI",
    ),
    (
        ("grievance", "complaint", "investor", "redressal"),
        "investor-grievance",
        "What investor grievance handling and escalation requirements apply?",
        "SEBI",
    ),
)


class MockModelClient(ModelClient):
    provider_name = "mock"

    def __init__(self, model: str = "mock-compliance-v1", **_: Any) -> None:
        super().__init__(model, timeout=5.0, max_retries=1)
        self._queued: deque[str | BaseException] = deque()
        self.calls: list[ModelRequest] = []

    # -- test hooks ---------------------------------------------------------

    def queue_response(self, payload: str | dict) -> None:
        """Force the next call to return this exact payload."""
        self._queued.append(payload if isinstance(payload, str) else json.dumps(payload))

    def queue_failure(self, exc: BaseException) -> None:
        """Force the next call to raise."""
        self._queued.append(exc)

    # -- provider -----------------------------------------------------------

    async def _invoke(self, request: ModelRequest) -> ModelResponse:
        started = time.perf_counter()
        self.calls.append(request)

        if self._queued:
            nxt = self._queued.popleft()
            if isinstance(nxt, BaseException):
                raise nxt
            text = nxt
        else:
            text = self._synthesise(request)

        return ModelResponse(
            text=text,
            provider=self.provider_name,
            model=self.model,
            finish_reason="stop",
            input_tokens=len(request.system) // 4 + len(request.user) // 4,
            output_tokens=len(text) // 4,
            latency_ms=(time.perf_counter() - started) * 1000,
            metadata={"schema": request.schema_name},
        )

    def _synthesise(self, request: ModelRequest) -> str:
        handler = {
            "research_plan": self._plan,
            "research_result": self._research,
            "compliance_report": self._report,
        }.get(request.schema_name)

        if handler is None:
            return json.dumps({"note": "mock provider has no template for this request"})
        return json.dumps(handler(request), indent=2)

    # -- templates ----------------------------------------------------------

    def _plan(self, request: ModelRequest) -> dict:
        text = request.user.lower()
        topics: list[dict] = []
        for keywords, topic_id, question, regulator in TOPIC_SEEDS:
            if any(k in text for k in keywords):
                topics.append(
                    {
                        "topic_id": topic_id,
                        "question": question,
                        "keywords": [k for k in keywords if k in text][:5],
                        "regulator_hint": regulator,
                    }
                )
        if not topics:
            # Every document gets at least one topic, otherwise the plan schema
            # (min_length=1) fails and the review stalls for no good reason.
            topics.append(
                {
                    "topic_id": "general-compliance",
                    "question": "Which regulatory obligations apply to this document?",
                    "keywords": ["compliance"],
                    "regulator_hint": None,
                }
            )
        return {
            "summary": (
                f"Identified {len(topics)} regulatory topic(s) from the document text. "
                "Research will be delegated to the regulatory research agent."
            ),
            "topics": topics[:8],
            "graph_entities": [t["topic_id"] for t in topics[:4]],
        }

    def _research(self, request: ModelRequest) -> dict:
        review_id = _first(REVIEW_RE, request.user, "unknown-review")
        catalog = _catalog(request.user)
        topics = _topics(request.user)

        by_topic: dict[str, list[dict]] = {}
        for item in catalog:
            by_topic.setdefault(str(item.get("topic_id", "")), []).append(item)

        findings = []
        for idx, topic in enumerate(topics or [{"topic_id": "general-compliance"}]):
            topic_id = str(topic.get("topic_id", f"topic-{idx}"))
            # Prefer passages that were retrieved for this topic; fall back to the
            # best-scoring passage overall so a finding still carries real evidence.
            pool = by_topic.get(topic_id) or catalog
            source = max(pool, key=lambda i: i.get("score", 0.0)) if pool else None
            evidence = [_evidence(s, "search_policies") for s in (pool or [])[:3]]
            findings.append(
                {
                    "topic_id": topic_id,
                    "regulation": (source or {}).get("title") or "Applicable regulation",
                    "requirement": (
                        (source or {}).get("quote")
                        or "The regulator requires documented controls for this area."
                    )[:1800],
                    "obligation_level": "mandatory",
                    "suggested_severity": "high" if idx == 0 else "medium",
                    "evidence": evidence,
                }
            )

        return {
            "review_id": review_id,
            "agent": "regulatory-research-agent",
            "summary": (
                f"Reviewed {len(catalog)} retrieved passage(s) against "
                f"{len(findings)} topic(s)."
            ),
            "findings": findings,
            "consulted_documents": sorted({c["document_id"] for c in catalog}),
            "unresolved_topics": [
                str(t.get("topic_id", ""))
                for t in topics
                if t.get("topic_id") and not by_topic.get(str(t["topic_id"]))
            ][:20],
            "degraded": False,
            "notes": [],
        }

    def _report(self, request: ModelRequest) -> dict:
        review_id = _first(REVIEW_RE, request.user, "unknown-review")
        document_id = _first(DOCUMENT_RE, request.user, "unknown-document")
        catalog = _catalog(request.user)

        findings = []
        for idx, source in enumerate(catalog[:4], start=1):
            severity = source.get("suggested_severity") or ("high" if idx == 1 else "medium")
            findings.append(
                {
                    "finding_id": f"F-{idx:03d}",
                    "title": (
                        f"Document does not evidence compliance with "
                        f"{source.get('title') or source['document_id']}"
                    )[:230],
                    "description": (
                        "The reviewed document does not contain language addressing the "
                        "obligation cited below. The retrieved source sets out the "
                        "requirement; the document under review is silent on it."
                    ),
                    "severity": severity,
                    "regulation": (source.get("title") or source["document_id"])[:200],
                    "requirement_summary": (source.get("quote") or "")[:1800],
                    "gap": "No corresponding clause found in the submitted document.",
                    "recommendation": (
                        "Add an explicit clause covering this obligation and map it to a "
                        "named control owner."
                    ),
                    "related_controls": source.get("related_controls", [])[:15],
                    "control_owners": source.get("control_owners", [])[:15],
                    "evidence": [_evidence(source, source.get("retrieved_by", "search_policies"))],
                }
            )

        return {
            "review_id": review_id,
            "document_id": document_id,
            "executive_summary": (
                f"{len(findings)} potential compliance gap(s) identified against "
                f"{len({f['regulation'] for f in findings})} regulatory source(s). "
                "Each finding cites the retrieved passage it is based on."
            )
            if findings
            else (
                "No retrieved regulatory material was available for this document, so no "
                "evidence-backed findings could be raised."
            ),
            "findings": findings,
            "model_provider": self.provider_name,
            "model_name": self.model,
            "research_degraded": False,
            "caveats": [
                "Generated by the deterministic mock provider; not a legal opinion.",
            ],
        }


def _first(pattern: re.Pattern[str], text: str, default: str) -> str:
    m = pattern.search(text)
    return (m.group(1).strip() if m else "") or default


def _catalog(text: str) -> list[dict]:
    """Parse the ``<evidence_catalog>`` block the prompts embed."""
    m = CATALOG_RE.search(text)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        log.warning("mock.catalog_unparseable")
        return []
    items = data if isinstance(data, list) else data.get("items", [])
    return [i for i in items if isinstance(i, dict) and i.get("document_id")]


def _topics(text: str) -> list[dict]:
    m = TOPICS_RE.search(text)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []
    return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else []


def _evidence(source: dict | None, retrieved_by: str) -> dict:
    source = source or {}
    return {
        "source_kind": source.get("source_kind", "regulation"),
        "document_id": source.get("document_id", "unknown"),
        "title": (source.get("title") or "")[:300],
        "clause": source.get("clause"),
        "page": source.get("page"),
        "quote": (source.get("quote") or "")[:1200],
        "retrieved_by": retrieved_by[:80],
    }
