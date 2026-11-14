"""Agent Mesh demo interface.

A view over the REST API and nothing more: no business logic, no direct
database access, no agent imports. Everything it shows comes from an endpoint
an external integrator could call.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

from api_client import AgentMeshClient, ApiError  # noqa: E402

SEVERITY_COLOURS = {
    "critical": "#b3261e",
    "high": "#d2691e",
    "medium": "#b8860b",
    "low": "#2e7d32",
    "info": "#546e7a",
}

STATUS_LABELS = {
    "received": "Received",
    "running": "Running",
    "awaiting_approval": "Awaiting approval",
    "approved": "Approved",
    "rejected": "Rejected",
    "completed": "Completed",
    "failed": "Failed",
    "blocked": "Blocked by guardrail",
}

SAMPLE_DIRS = [Path("data/policies"), Path("data/samples")]


st.set_page_config(
    page_title="Agent Mesh - Compliance Review",
    page_icon=None,
    layout="wide",
    initial_sidebar_state="expanded",
)


@st.cache_resource
def get_client() -> AgentMeshClient:
    return AgentMeshClient(os.environ.get("AGENTMESH_API_BASE_URL", "http://127.0.0.1:8000"))


def severity_badge(severity: str | None) -> str:
    if not severity:
        return "-"
    colour = SEVERITY_COLOURS.get(severity, "#546e7a")
    return f":violet[**{severity.upper()}**]" if colour else severity


def main() -> None:
    client = get_client()

    st.sidebar.title("Agent Mesh")
    st.sidebar.caption("Multi-agent compliance review")

    try:
        health = client.health()
    except ApiError as exc:
        st.sidebar.error(str(exc))
        st.title("Agent Mesh")
        st.error(
            f"The API is not reachable at `{client.base_url}`.\n\n"
            "Start it with `python -m agentmesh.api.main` (and the research agent with "
            "`python -m agentmesh.agents.research.a2a_server`), or run `docker compose up`."
        )
        return

    with st.sidebar.expander("Service health", expanded=True):
        st.write(f"**Provider:** `{health['model_provider']}` / `{health['model_name']}`")
        st.write(f"**PII engine:** `{health['pii_engine']}`")
        st.write(f"**MCP sessions:** {'up' if health['mcp_sessions'] else 'down'}")
        st.write(
            f"**Research agent:** {'reachable' if health['research_agent_reachable'] else 'unreachable'}"
        )
        st.write(f"**Checkpointer:** {'ready' if health['checkpointer'] else 'not ready'}")

    page = st.sidebar.radio(
        "View",
        [
            "Dashboard",
            "New review",
            "Review details",
            "Human approval",
            "Tickets",
            "Tool permissions",
        ],
    )

    st.sidebar.divider()
    st.sidebar.caption(f"API: {client.base_url}")

    if page == "Dashboard":
        render_dashboard(client)
    elif page == "New review":
        render_new_review(client)
    elif page == "Review details":
        render_review_details(client)
    elif page == "Human approval":
        render_approvals(client)
    elif page == "Tickets":
        render_tickets(client)
    else:
        render_permissions(client)


# -- dashboard ---------------------------------------------------------------


def render_dashboard(client: AgentMeshClient) -> None:
    st.title("Compliance review dashboard")

    stats = client.stats()
    cols = st.columns(5)
    cols[0].metric("Total reviews", stats["total_reviews"])
    cols[1].metric("Completed", stats["completed_reviews"])
    cols[2].metric("Pending approval", stats["pending_approvals"])
    cols[3].metric("Tickets created", stats["tickets_created"])
    cols[4].metric("Rejected / failed", stats["rejected_reviews"] + stats["failed_reviews"])

    st.divider()
    st.subheader("Recent reviews")

    reviews = client.list_reviews(limit=25)
    if not reviews:
        st.info("No reviews yet. Submit one from the **New review** page.")
        return

    st.dataframe(
        [
            {
                "Review": r["review_id"],
                "Document": r["document_title"] or r["document_id"],
                "Status": STATUS_LABELS.get(r["status"], r["status"]),
                "Severity": (r["highest_severity"] or "-").upper(),
                "Findings": r["finding_count"],
                "Ticket": r["ticket_id"] or "-",
                "Requested by": r["requested_by"],
                "Created": r["created_at"][:19].replace("T", " "),
            }
            for r in reviews
        ],
        use_container_width=True,
        hide_index=True,
    )


# -- new review ----------------------------------------------------------------


def render_new_review(client: AgentMeshClient) -> None:
    st.title("New compliance review")
    st.caption(
        "The workflow runs up to the human-approval interrupt and then stops. "
        "No ticket is created here."
    )

    tab_upload, tab_sample = st.tabs(["Upload a document", "Use a bundled sample"])

    with tab_upload:
        with st.form("upload_form"):
            uploaded = st.file_uploader("Document (PDF, TXT or MD)", type=["pdf", "txt", "md"])
            instructions = st.text_area(
                "Review instructions",
                value="Check KYC, record retention and outsourcing obligations.",
                height=90,
            )
            requested_by = st.text_input("Requested by", value="compliance.analyst@example.com")
            document_id = st.text_input("Document id (optional)", value="")
            submitted = st.form_submit_button("Submit for review", type="primary")

        if submitted:
            if uploaded is None:
                st.warning("Choose a file first.")
            else:
                _submit(
                    client,
                    lambda: client.submit_file(
                        filename=uploaded.name,
                        content=uploaded.getvalue(),
                        content_type=uploaded.type or "text/plain",
                        instructions=instructions,
                        document_id=document_id,
                        requested_by=requested_by,
                    ),
                )

    with tab_sample:
        samples = _find_samples()
        if not samples:
            st.info("No bundled samples found under data/.")
            return
        with st.form("sample_form"):
            choice = st.selectbox("Sample document", list(samples), index=0)
            instructions_s = st.text_area(
                "Review instructions",
                value="Check KYC, record retention and outsourcing obligations.",
                height=90,
                key="sample_instructions",
            )
            requested_by_s = st.text_input(
                "Requested by", value="compliance.analyst@example.com", key="sample_requested_by"
            )
            submitted_s = st.form_submit_button("Submit for review", type="primary")

        path = samples[choice]
        with st.expander("Preview"):
            st.code(path.read_text(encoding="utf-8")[:2500], language="text")

        if submitted_s:
            text = path.read_text(encoding="utf-8")
            _submit(
                client,
                lambda: client.submit_text(
                    document_id=path.stem,
                    document_title=path.stem,
                    document_text=text,
                    instructions=instructions_s,
                    requested_by=requested_by_s,
                ),
            )


def _submit(client: AgentMeshClient, action) -> None:
    with st.spinner("Running the review workflow..."):
        try:
            result = action()
        except ApiError as exc:
            st.error(f"{exc.message}")
            if exc.detail:
                st.json(exc.detail)
            return

    st.session_state["last_review_id"] = result["review_id"]
    if result["status"] == "blocked":
        st.error(f"Review blocked by a guardrail: {result['message']}")
    elif result["awaiting_approval"]:
        st.success(
            f"Review `{result['review_id']}` is waiting for approval - "
            f"{result['finding_count']} finding(s), highest severity "
            f"{(result['highest_severity'] or '-').upper()}."
        )
        st.caption("Open the **Human approval** page to review and decide.")
    else:
        st.info(f"Review `{result['review_id']}` finished: {result['message']}")
    st.json(result)


def _find_samples() -> dict[str, Path]:
    out: dict[str, Path] = {}
    for directory in SAMPLE_DIRS:
        if not directory.exists():
            continue
        for path in sorted(directory.glob("*.txt")):
            out[f"{directory.name}/{path.name}"] = path
    return out


# -- review details ----------------------------------------------------------------


def render_review_details(client: AgentMeshClient) -> None:
    st.title("Review details")

    reviews = client.list_reviews(limit=100)
    if not reviews:
        st.info("No reviews yet.")
        return

    labels = {
        f"{r['review_id']} - {r['document_title'] or r['document_id']} ({r['status']})": r[
            "review_id"
        ]
        for r in reviews
    }
    default = 0
    last = st.session_state.get("last_review_id")
    if last:
        for i, rid in enumerate(labels.values()):
            if rid == last:
                default = i
                break

    choice = st.selectbox("Review", list(labels), index=default)
    review_id = labels[choice]
    detail = client.get_review(review_id)

    cols = st.columns(4)
    cols[0].metric("Status", STATUS_LABELS.get(detail["status"], detail["status"]))
    cols[1].metric("Findings", detail["finding_count"])
    cols[2].metric("Severity", (detail["highest_severity"] or "-").upper())
    cols[3].metric("Ticket", detail["ticket_id"] or "-")

    if detail.get("error"):
        st.error(detail["error"])
    if detail.get("rejection_reason"):
        st.warning(f"Rejected: {detail['rejection_reason']}")

    tabs = st.tabs(
        ["Findings", "Research agent", "Guardrails", "Workflow trace", "Audit trail", "Raw"]
    )

    with tabs[0]:
        report = detail.get("report")
        if not report:
            st.info("No report was produced for this review.")
        else:
            st.markdown(f"**Executive summary.** {report['executive_summary']}")
            if report.get("caveats"):
                for caveat in report["caveats"]:
                    st.caption(f"Caveat: {caveat}")
            st.caption(
                f"Generated with {report.get('model_provider')} / {report.get('model_name')}"
                + (" - research degraded" if report.get("research_degraded") else "")
            )
            for finding in report["findings"]:
                with st.expander(
                    f"[{finding['severity'].upper()}] {finding['finding_id']} - {finding['title']}",
                    expanded=False,
                ):
                    st.write(finding["description"])
                    if finding.get("gap"):
                        st.markdown(f"**Gap.** {finding['gap']}")
                    if finding.get("recommendation"):
                        st.markdown(f"**Recommendation.** {finding['recommendation']}")
                    if finding.get("related_controls"):
                        st.markdown(
                            f"**Controls.** {', '.join(finding['related_controls'])}"
                            + (
                                f" - owned by {', '.join(finding['control_owners'])}"
                                if finding.get("control_owners")
                                else ""
                            )
                        )
                    st.markdown("**Evidence**")
                    for evidence in finding["evidence"]:
                        ref = evidence["document_id"]
                        if evidence.get("clause"):
                            ref += f", clause {evidence['clause']}"
                        if evidence.get("page"):
                            ref += f", p.{evidence['page']}"
                        st.markdown(f"- `{ref}` - {evidence.get('title', '')}")
                        if evidence.get("quote"):
                            st.caption(evidence["quote"][:400])

    with tabs[1]:
        research = detail.get("research")
        if not research:
            st.info("No research result was recorded.")
        else:
            if research.get("degraded"):
                st.warning(
                    "The research agent ran in degraded mode - findings were not synthesised "
                    "by a model."
                )
            st.markdown(f"**Summary.** {research['summary']}")
            st.markdown(f"**Documents consulted.** {', '.join(research['consulted_documents'])}")
            if research.get("unresolved_topics"):
                st.caption(f"Unresolved topics: {', '.join(research['unresolved_topics'])}")
            for note in research.get("notes", []):
                st.caption(f"Note: {note}")
            for item in research.get("findings", []):
                with st.expander(f"{item['topic_id']} - {item['regulation']}"):
                    st.write(item["requirement"])
                    for evidence in item.get("evidence", []):
                        st.markdown(
                            f"- `{evidence['document_id']}`"
                            + (f", clause {evidence['clause']}" if evidence.get("clause") else "")
                        )

    with tabs[2]:
        st.markdown(f"**PII redaction** - engine `{detail['pii_summary'].get('engine', 'n/a')}`")
        if detail["pii_summary"].get("entities"):
            st.json(detail["pii_summary"]["entities"])
        st.markdown("**Injection screening**")
        events = detail.get("guardrail_events") or []
        if not events:
            st.caption("No guardrail events recorded.")
        for event in events:
            verdict = event.get("verdict", "clean")
            line = (
                f"`{event.get('target', event.get('channel'))}` -> **{verdict}** "
                f"(score {event.get('score')})"
            )
            if verdict == "clean":
                st.success(line)
            elif verdict == "blocked":
                st.error(line + f" - rules: {', '.join(event.get('rules', []))}")
            else:
                st.warning(line + f" - rules: {', '.join(event.get('rules', []))}")

    with tabs[3]:
        trace = detail.get("timeline") or []
        if not trace:
            st.caption("No trace recorded.")
        else:
            st.dataframe(
                [
                    {
                        "Step": i + 1,
                        "Node": entry["node"],
                        "At": entry.get("at", "")[:19].replace("T", " "),
                        "Detail": ", ".join(
                            f"{k}={v}" for k, v in entry.items() if k not in {"node", "at"}
                        ),
                    }
                    for i, entry in enumerate(trace)
                ],
                use_container_width=True,
                hide_index=True,
            )

    with tabs[4]:
        try:
            events = client.review_audit(review_id)
        except ApiError as exc:
            st.error(str(exc))
            events = []
        if events:
            st.dataframe(
                [
                    {
                        "At": e["created_at"][:19].replace("T", " ") if e["created_at"] else "",
                        "Action": e["action"],
                        "Actor": e["actor"],
                        "Outcome": e["outcome"],
                        "Detail": str(e["detail"])[:120],
                    }
                    for e in events
                ],
                use_container_width=True,
                hide_index=True,
            )

    with tabs[5]:
        st.json(detail)


# -- approvals ------------------------------------------------------------------


def render_approvals(client: AgentMeshClient) -> None:
    st.title("Human approval")
    st.caption(
        "A ticket is created only from this page. The API signs an approval grant that the "
        "ticketing server verifies; nothing the model produces can substitute for it."
    )

    pending = client.pending_approvals()
    if not pending:
        st.success("Nothing is waiting for approval.")
        return

    labels = {
        f"{p['review_id']} - {p['document_title'] or p['document_id']} "
        f"[{(p['severity'] or '-').upper()}]": p
        for p in pending
    }
    choice = st.selectbox("Pending review", list(labels))
    item = labels[choice]
    proposal = item.get("proposed_ticket") or {}

    cols = st.columns(3)
    cols[0].metric("Severity", (item["severity"] or "-").upper())
    cols[1].metric("Findings", item["finding_count"])
    cols[2].metric("Requested by", item["requested_by"] or "-")

    if item.get("research_degraded"):
        st.warning(
            "Research ran in degraded mode for this review. Weigh the findings accordingly."
        )

    suspicious = [
        e for e in item.get("guardrail_events", []) if e.get("verdict") not in {"clean", None}
    ]
    if suspicious:
        st.error(
            "Guardrails flagged content in this review: "
            + "; ".join(f"{e.get('target')} ({', '.join(e.get('rules', []))})" for e in suspicious)
        )

    st.subheader("Proposed ticket")
    st.markdown(f"**Title.** {proposal.get('title', '')}")
    st.markdown(f"**Summary.** {proposal.get('summary', '')}")
    if proposal.get("assignees"):
        st.markdown(f"**Assignees.** {', '.join(proposal['assignees'])}")

    for finding in proposal.get("findings", []):
        with st.expander(
            f"[{finding['severity'].upper()}] {finding['finding_id']} - {finding['title']}"
        ):
            st.write(finding["description"])
            if finding.get("recommendation"):
                st.markdown(f"**Recommendation.** {finding['recommendation']}")
            for evidence in finding.get("evidence", []):
                ref = evidence["document_id"]
                if evidence.get("clause"):
                    ref += f", clause {evidence['clause']}"
                st.markdown(f"- `{ref}`")

    st.divider()
    actor = st.text_input("Your identity", value="compliance.lead@example.com")
    note = st.text_area("Note (recorded in the audit trail)", height=80)

    left, right = st.columns(2)
    if left.button("Approve and create ticket", type="primary", use_container_width=True):
        try:
            result = client.approve(item["review_id"], actor, note)
        except ApiError as exc:
            st.error(exc.message)
            st.json(exc.detail)
        else:
            st.success(result["message"])
            st.json(result)
            st.rerun()

    if right.button("Reject", use_container_width=True):
        if not note.strip():
            st.warning("A rejection needs a reason.")
        else:
            try:
                result = client.reject(item["review_id"], actor, note)
            except ApiError as exc:
                st.error(exc.message)
            else:
                st.info(result["message"])
                st.rerun()


# -- tickets ------------------------------------------------------------------------


def render_tickets(client: AgentMeshClient) -> None:
    st.title("Review tickets")

    left, right = st.columns([3, 1])
    query = left.text_input("Search", placeholder="ticket id, title, summary or document id")
    severity = right.selectbox("Severity", ["any", "critical", "high", "medium", "low", "info"])

    data = client.list_tickets(query=query or None, severity=None if severity == "any" else severity)
    st.caption(f"{data['count']} shown of {data['total']} total")

    if not data["tickets"]:
        st.info("No tickets match. Approve a pending review to create one.")
        return

    st.dataframe(
        [
            {
                "Ticket": t["ticket_id"],
                "Severity": t["severity"].upper(),
                "Status": t["status"],
                "Document": t["document_title"] or t["document_id"],
                "Findings": len(t["findings"]),
                "Approved by": t["approved_by"],
                "Created": t["created_at"][:19].replace("T", " "),
            }
            for t in data["tickets"]
        ],
        use_container_width=True,
        hide_index=True,
    )

    ids = [t["ticket_id"] for t in data["tickets"]]
    chosen = st.selectbox("Open ticket", ids)
    ticket = client.get_ticket(chosen)

    st.subheader(ticket["title"])
    st.markdown(ticket["summary"])

    cols = st.columns(4)
    cols[0].metric("Severity", ticket["severity"].upper())
    cols[1].metric("Findings", len(ticket["findings"]))
    cols[2].metric("Review", ticket["review_id"])
    cols[3].metric("Status", ticket["status"])

    st.markdown("**Audit information**")
    st.write(
        {
            "approved_by": ticket["approved_by"],
            "approved_at": ticket["approved_at"],
            "approval_nonce": ticket["approval_nonce"],
            "requested_by": ticket["requested_by"],
            "created_at": ticket["created_at"],
        }
    )
    st.caption(
        "The nonce is the single-use approval grant identifier. It is unique per ticket, "
        "which is what prevents one approval creating two tickets."
    )

    st.markdown("**Evidence citations**")
    for citation in ticket["evidence_citations"]:
        st.markdown(f"- `{citation}`")

    for finding in ticket["findings"]:
        with st.expander(
            f"[{finding['severity'].upper()}] {finding['finding_id']} - {finding['title']}"
        ):
            st.write(finding["description"])
            if finding.get("recommendation"):
                st.markdown(f"**Recommendation.** {finding['recommendation']}")


# -- permissions ----------------------------------------------------------------------


def render_permissions(client: AgentMeshClient) -> None:
    st.title("Tool permissions")
    st.caption(
        "Served from the same allow-list the broker enforces, so this page cannot drift "
        "from what the code actually permits."
    )

    permissions = client.tool_permissions()
    for role, tools in permissions.items():
        st.subheader(role)
        for tool in tools:
            st.markdown(f"- `{tool}`")

    st.divider()
    st.markdown(
        "The research agent has no path to `create_review_ticket`. A call from that role is "
        "refused by the broker before any MCP request is made."
    )


if __name__ == "__main__":
    main()
