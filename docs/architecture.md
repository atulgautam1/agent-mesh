# Architecture

## What the system is

A compliance review takes a document, works out which regulations apply, finds
the obligations in a corpus, compares them against the document, and proposes a
remediation ticket that a human signs off. Agent Mesh does that with two agents
and three tool servers, each separated by a real process boundary.

The separations are the point. A single process calling three Python functions
would behave the same on the happy path, and would prove nothing about how a
multi-agent system actually fails.

```mermaid
flowchart LR
    subgraph client["Clients"]
        UI["Streamlit UI<br/>:8501"]
        HTTP["HTTP clients<br/>curl, integrators"]
    end

    subgraph api_process["API process :8000"]
        API["FastAPI<br/>routers + error mapping"]
        SVC["ReviewService<br/>approval orchestration"]
        SUP["LangGraph supervisor<br/>14 nodes, 1 interrupt"]
        CP[("Checkpoints<br/>SQLite")]
    end

    subgraph research_process["Research process :8100"]
        A2A["A2A server<br/>agent card + JSON-RPC"]
        ADK["Google ADK LlmAgent"]
    end

    subgraph mcp["MCP servers (stdio subprocesses)"]
        DOC["documents"]
        GRAPH["graph"]
        TICK["ticketing"]
    end

    subgraph data["Data"]
        CORPUS[("Policies +<br/>regulatory summaries")]
        KG[("Control graph<br/>JSON")]
        DB[("Tickets, approvals,<br/>audit SQLite")]
    end

    PROV["Model provider<br/>mock / OpenAI / Gemini / Claude"]

    UI --> API
    HTTP --> API
    API --> SVC --> SUP
    SUP <--> CP
    SUP -->|"A2A over HTTP"| A2A
    A2A --> ADK
    SUP -->|"MCP"| DOC
    SUP -->|"MCP"| GRAPH
    SUP -->|"MCP"| TICK
    ADK -->|"MCP (read only)"| DOC
    DOC --> CORPUS
    GRAPH --> KG
    TICK --> DB
    SUP -.-> PROV
    ADK -.-> PROV
```

## Processes and why each one is separate

| Process | Transport | Why it is its own process |
|---|---|---|
| API | HTTP | Holds the checkpointer and is the only place that mints approval grants. |
| Research agent | A2A (JSON-RPC over HTTP) | Forces the supervisor to discover and call it as a peer rather than importing it. A2A capability discovery is a real step: the supervisor fetches the agent card and refuses to proceed if the `regulatory_research` skill is not advertised. |
| documents MCP | MCP over stdio | Tool access crosses a process boundary, so an agent cannot reach around the tool contract into the index. |
| graph MCP | MCP over stdio | Same, and keeps the Neo4j swap behind one interface. |
| ticketing MCP | MCP over stdio | The only writer in the system. Isolating it means the approval check has exactly one place to live. |

The MCP servers are stdio subprocesses rather than containers because that is
how MCP's stdio transport works: the client spawns the server. The broker opens
one long-lived session per server at startup and reuses it; spawning a
subprocess per tool call would dominate review latency.

## The supervisor workflow

```mermaid
stateDiagram-v2
    [*] --> validate_input
    validate_input --> redact_pii
    validate_input --> handle_error: invalid
    redact_pii --> screen_injection
    screen_injection --> plan_research
    screen_injection --> handle_error: instruction blocked
    plan_research --> delegate_research
    plan_research --> handle_error: provider failed
    delegate_research --> retrieve_policies
    retrieve_policies --> lookup_graph
    lookup_graph --> generate_findings
    generate_findings --> validate_output
    generate_findings --> handle_error: provider failed
    validate_output --> prepare_approval: valid
    validate_output --> generate_findings: malformed, retry once
    validate_output --> handle_error: still malformed
    prepare_approval --> await_approval: findings exist
    prepare_approval --> complete: nothing to raise
    await_approval --> create_ticket: approve + signed grant
    await_approval --> finalise_rejected: reject
    create_ticket --> complete
    create_ticket --> handle_error: grant refused
    complete --> [*]
    finalise_rejected --> [*]
    handle_error --> [*]

    note right of await_approval
        interrupt(): the graph stops here and
        the checkpoint is written. Execution
        resumes only when the API calls back,
        which may be after a restart.
    end note
```

Node ordering is load-bearing. Validation, PII redaction and injection
screening all complete before the first prompt is assembled, so no unredacted
text and no unscreened instruction can reach a provider. There is a test that
asserts this against what the mock provider actually received
(`test_redaction_happens_before_any_model_call`).

### State

`SupervisorState` is a `TypedDict` with reducers on the append-only fields
(`timeline`, `guardrail_events`) and a merge reducer on `attempts`. Everything
in it is JSON-serialisable because the checkpointer writes it to SQLite and a
different process reads it back.

What is deliberately *not* in state: a boolean saying the review was approved.
Any node can write state. A field there would be a flag that model-influenced
code could set. Authorisation travels instead as a signed grant in the resume
payload and is verified inside the ticketing server. See
[security.md](security.md).

## Agent-to-agent communication

The supervisor delegates research over A2A:

1. `GET /.well-known/agent-card.json` — resolve the card, check the advertised
   skills. An agent that does not advertise `regulatory_research` is refused.
2. `message/send` (JSON-RPC) with a `ResearchRequest` serialised as JSON text.
3. The executor validates the payload against `ResearchRequest` *before* the
   agent runs, and emits a `research_error` artifact on a bad request.
4. The agent returns a `research_result` artifact: `ResearchResult` as JSON
   text.
5. The supervisor screens the response for injection, validates it against the
   schema, and overwrites `review_id` with its own. A remote agent does not get
   to claim it answered a different review.

Two implementation notes worth recording:

- **JSON text, not a protobuf data part.** `Part(data=...)` goes through a
  protobuf `Struct`, which coerces integers to floats. Round-tripping through
  our Pydantic schemas should be lossless, so the payload travels as text.
- **Failure degrades, it does not abort.** If the A2A hop fails, the supervisor
  records a `degraded` research result and continues with its own retrieval.
  The degradation is surfaced in the report and on the approval screen, so a
  human sees that the review was thinner than usual rather than being shown a
  confident answer built on less evidence.

## The research agent and the ADK bridge

The research agent is a Google ADK `LlmAgent` driven by a `Runner`. ADK expects
a `BaseLlm`; `ModelClientLlm` adapts our `ModelClient` to that interface, which
is what lets the same agent definition run on OpenAI, Gemini, Claude or the mock
provider.

**Where the bridge stops, and why.** `ModelClient` is a plain completion
interface — text in, text out — so ADK's function-calling loop is not wired
through it. Registering `FunctionTool`s that the model could never actually
invoke would be a placeholder, so the agent does not have any. Instead:

- the agent retrieves evidence through the MCP broker under the `research`
  role, which permits `search_policies`, `read_policy` and `list_policies` and
  nothing else;
- the retrieved passages are screened, fenced as untrusted data and placed in
  the prompt;
- the ADK agent reasons over that evidence and returns structured findings.

The allow-list is enforced identically either way, since the broker is the only
path to a tool. The trade-off is that the model cannot choose to run a
follow-up search mid-reasoning. Wiring tool calling properly would mean
extending `ModelClient` with a tool interface and implementing it per provider;
that is the natural next step, and it is listed under future work.

## Retrieval

`DocumentIndex` splits documents into paragraph-sized passages, detects clause
markers (`Clause 3.1`, `2.3`, `Section 7`), and scores with Okapi BM25.

Keyword scoring rather than embeddings is a deliberate choice for this build:

- it has no model dependency, so retrieval works with the mock provider and in
  CI;
- it is auditable — when a finding cites a passage you can see exactly why that
  passage ranked;
- it is replaceable. The index is a separate module from the server, so moving
  to embeddings or a vector store means replacing one class, not rewriting the
  tool handlers.

The limitation is real: BM25 misses paraphrases. A document that says "retain
for sixty months" will not match a query for "five years". That is listed as a
known limitation, not papered over.

## Evidence and traceability

Every finding must cite at least one source, and that is enforced in three
places rather than asked for in a prompt:

1. `ComplianceFinding.evidence` has `min_length=1`, so a finding without
   evidence fails schema validation.
2. The findings prompt is built from an explicit `<evidence_catalog>` — the
   union of what the research agent cited and what the supervisor retrieved.
3. `validate_output` checks every citation against that catalogue and drops any
   finding citing a document that was never retrieved, recording the drop as a
   caveat on the report and an audit event.

Point 3 is what stops a confident-looking fabrication from reaching a human.
`test_findings_citing_unretrieved_documents_are_dropped` feeds the model a
report containing one genuine finding and one that cites
`rbi-imaginary-circular-2027`, and asserts the fabricated one does not survive.

## The control graph

A property graph over synthetic relationships:

```
Regulation --HAS_REQUIREMENT--> Requirement --COVERED_BY--> Control --OWNED_BY--> Owner
```

`GraphStore` is an adjacency-list implementation with real traversals, not a
lookup table, so the tool contract reflects what a graph backend would return.
Swapping in Neo4j means implementing the three query methods against a driver;
the agents see only the MCP tools, so no agent code changes.

The dataset deliberately contains gaps (`CTL-VND-003` vendor exit runbook,
`CTL-SEC-001` 24x7 monitoring) so that `find_related_controls` has something
real to report.

## Persistence

| Store | Contents | Why |
|---|---|---|
| `var/checkpoints.sqlite3` | LangGraph checkpoints | Authoritative workflow state. A review waiting at the interrupt resumes from here after a restart. |
| `var/agentmesh.sqlite3` | reviews, approvals, tickets, audit_events | Queryable read model, plus the durable audit trail. |

`reviews` is a read model, not the source of truth — which is why
`pending-approvals` is built by asking the checkpointer whether each thread is
actually parked at an interrupt, rather than trusting the `status` column. A
stale row logs `review.status_drift` and is skipped instead of being offered as
approvable.

Both databases run in WAL mode with a busy timeout, because the API process and
the ticketing MCP subprocess write the same file.

## Observability

Structured logs via structlog, with `review_id` and `correlation_id` bound as
context variables so one review can be traced by grepping a single id.
`X-Correlation-ID` is accepted on the way in and echoed on the way out.

Logs go to **stderr**, not stdout. The MCP servers speak JSON-RPC over stdout,
and a log line written there corrupts the protocol stream — this was an actual
bug during development, found the first time a server was driven over stdio.

Nothing logged contains raw document text, PII or secrets. Callers pass counts,
rule ids, fingerprints and latencies. `ModelResponse.log_fields()` exists so a
provider response can be logged without its text.

## Error handling

| Failure | Behaviour |
|---|---|
| Provider unavailable | Bounded retry with exponential backoff and full jitter; only timeouts, 429s and 5xx are retried. A 400 surfaces immediately. |
| A2A hop fails | Research degrades; the review continues and the degradation is shown to the approver. |
| MCP server unavailable or a tool errors | `ToolInvocationError`; the affected step is skipped where it is additive (policy search, graph lookup), fatal where it is not (ticket creation). |
| Malformed model output | Retried once, then the review fails with the validation issues recorded. |
| Invalid or scanned PDF | 422 with a specific message, before any workflow starts. |
| Approval grant invalid | Ticket creation refused, audit event written, review ends failed. Fails closed. |
| Duplicate approval | 409 from the API; and if a grant is replayed at the tool, the UNIQUE constraint on `approval_nonce` rejects it. |

One subtlety worth stating: a tool timeout is handed to the MCP session's own
read timeout rather than wrapped in `asyncio.wait_for`. Cancelling an in-flight
MCP call from the outside tears down the session's anyio cancel scope and
breaks every subsequent call on that server. That was also found by a test.
