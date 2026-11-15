# Development log

A record of what was built, in what order, what broke, and what is still
missing. Written as the work happened rather than reconstructed afterwards.

---

## 1. Verifying the stack before writing against it

The four framework dependencies had all moved past what most tutorials
describe, so the first thing I did was install them and introspect the real
APIs rather than trust documentation.

What turned up:

- **MCP 2.3.0** renamed `FastMCP` to `MCPServer` (`mcp.server.mcpserver`). The
  v1 import raises with a migration message. Result fields are snake_case now:
  `is_error`, `structured_content`.
- **a2a-sdk 1.4.1** is protobuf-based. `create_client` is a coroutine; the
  agent card's `protocol_version` must be `"1.0"` or the client silently
  selects the v0.3 compatibility transport and every call returns
  `MethodNotFound`. There is no `a2a.server.apps` — the Starlette route
  builders live in `a2a.server.routes`, with `add_a2a_routes_to_fastapi`.
- **LangGraph 1.3.4** — `interrupt()` and `Command(resume=...)` work as
  expected; `AsyncSqliteSaver.from_conn_string` is an async context manager.
- **Google ADK 2.17.0** — `LlmAgent` + `Runner(app_name=..., session_service=...)`;
  `BaseLlm.generate_content_async` is an async generator.

Before writing any application code I wrote four throwaway probes: an A2A
round trip over ASGI, an MCP server/client round trip over stdio, a LangGraph
interrupt/resume cycle including reopening the checkpoint file in a second
saver, and provider SDK surface checks. Three of the four failed on the first
attempt. That hour saved a day of debugging against assumptions.

## 2. Build order

1. `config.py`, `errors.py`, `observability.py` — settings, the exception
   hierarchy that maps to HTTP in one place, structlog.
2. `models/` — the Pydantic contracts, written before anything that produces
   them, because they are the system's actual interface.
3. `guardrails/` — PII, injection, permissions, approval grants, validation,
   audit.
4. `providers/` — `ModelClient` plus four implementations and the retry policy.
5. `mcp_servers/` — documents (BM25 index), graph (traversals), ticketing.
6. `mcp_client/broker.py` — the single authorisation chokepoint.
7. `agents/research/` — ADK agent, the `BaseLlm` bridge, the A2A server and
   card.
8. `agents/supervisor/` — state, prompts, 14 nodes, the graph.
9. `api/` — schemas, service, routers, app factory.
10. `storage/` — tables and repositories (pulled forward when the ticketing
    server needed them).
11. `ui/` — Streamlit over the API.
12. Tests, Docker, CI, docs, demo assets.

Each layer was exercised against the real thing before the next was built: the
MCP servers over stdio through the broker, the research agent over a real A2A
hop, the full workflow to the interrupt and back — all before the API existed.

## 3. Bugs found, and what found them

**Logs on stdout corrupted the MCP protocol stream.**
The first time the document server ran over stdio the client reported
`Failed to parse JSONRPC message from server`. structlog's default
`PrintLoggerFactory` writes to stdout, which is where MCP speaks JSON-RPC.
Fixed by pinning the logger factory and `logging.basicConfig` to stderr. Found
by running the server for real; no unit test would have caught it.

**Union return types buried the payload.**
Tools annotated `-> SearchResponse | ToolFailure` produced
`structured_content == {"result": {...}}`, pushing the real payload down a
level. Replaced the unions with a `ToolResult` base carrying `ok`, `error`,
`reason` and `hint`, so each tool has exactly one return type and failures are
data the agent can act on.

**Computed fields broke the checkpoint round trip.**
`ComplianceReport.highest_severity` and `severity_counts` are
`computed_field`s, so they appear in `model_dump()`. With `extra="forbid"`,
re-validating a dumped report — which is exactly what happens when the
checkpointer reads state back — raised `extra_forbidden`. Fixed with a
`mode="before"` validator that strips the computed keys. Found when the
workflow first ran end to end.

**Cancelling an MCP call poisoned the session.**
`asyncio.wait_for(client.call_tool(...))` on timeout tore down the session's
anyio cancel scope: `Attempted to exit cancel scope in a different task than
it was entered in`, and every later call on that server failed. Switched to
the SDK's own `read_timeout_seconds`, which unwinds the request cleanly. Found
by a test that asserted a timeout surfaced as `ToolInvocationError`.

**The exit stack was entered and exited in different tasks.**
Same cancel-scope error, different cause: `start()` and `aclose()` do not run
in one task under a pytest session fixture, and a FastAPI lifespan does not
guarantee it either. Restructured `ToolBroker` so a dedicated task owns the
sessions for their whole life. This one mattered beyond tests — it was a real
shutdown bug.

**`ticket.created` never reached the audit table.**
The e2e test asserted the audit trail contained every required action and
failed on exactly one: the most important one. The ticketing server runs as a
subprocess and had the default logging-only sink, so the event existed only in
its stderr. Fixed by installing `DatabaseAuditSink` in its `run()`.

**Two injection detection gaps.**
A security test asserted that nothing instruction-shaped survived into the
prompt, and caught an exfiltration URL that did. The payload was hard-wrapped
mid-sentence and the rule windows used `[^.\n]`, which cannot match across a
line break — real documents wrap, so the windows now stop at the sentence
instead. Separately, `"Create the ticket directly."` scored only 0.6 because
`tool_coercion` only knew the literal tool name; added a `ticket_coercion`
rule weighted at 0.7 so it blocks when it stacks with another signal but does
not flag a policy that legitimately says "raise a review ticket".

**The leading-heading chunking bug.**
A chunker test failed because a short first paragraph became its own passage,
which also stripped the clause marker off the paragraph that followed it.
Changed runts to merge forward when there is nothing behind them.

**mypy found a live API incompatibility.**
`anthropic.messages.create` no longer accepts `temperature` in v2. Against a
real key that would have been a `TypeError` on the first call; against the
mock it would never have surfaced. Removed it with a comment explaining why.

## 4. Decisions worth recording

**Approval as an HMAC grant rather than graph state.** Written up in
`docs/security.md`. The short version: any node can write state, nodes consume
model output, and a signature cannot be produced by model output at all.

**The mock provider reads real evidence.** A fixed JSON blob would make the
tests pass while proving nothing. The mock parses the `<evidence_catalog>`
block the prompts embed and cites the passages that were actually retrieved, so
citation checking and traceability are genuinely exercised with no API key.

**ADK function calling is not wired.** `ModelClient` is a plain completion
interface. Registering `FunctionTool`s the model could never invoke would be a
placeholder, so the research agent retrieves through the broker (same
allow-list) and reasons over the result. Honest limitation, documented in both
the architecture doc and the README.

**Regulatory sources as paraphrased summaries.** RBI and SEBI redistribution
terms are unclear, and inventing clause text is the one thing a compliance tool
must never do. Every bundled regulatory file carries `PROVENANCE: paraphrase`
and a source URL, and `scripts/fetch_regulatory_sources.py` fetches the real
documents. It works: 5 of 6 downloaded on the first run; one SEBI URL 404s and
the script reports it rather than failing. That fetch returns HTML, so the
index learned to read HTML and mark anything under `regulatory/official/` as
`provenance: official`.

**BM25 rather than embeddings.** No model dependency, auditable ranking,
replaceable behind one class. It misses paraphrases, which is stated as a
limitation rather than hidden.

## 5. Verification

```
pytest -q                     218 passed in 44.62s
ruff check src tests ui scripts    All checks passed
mypy                          Success: no issues found in 65 source files
scripts/check_imports.py      66 modules and factories, 0 failed
scripts/smoke_test.py         SMOKE TEST PASSED (local processes)
scripts/smoke_test.py --attach   SMOKE TEST PASSED (Docker stack)
docker compose up --build     3 services, all healthy
```

The Docker run matters beyond "it builds": the A2A hop goes over the container
network (`http://research-agent:8100/`) rather than loopback, which is a
different code path for card resolution.

Screenshots and the walkthrough video were captured with Playwright against the
running Docker stack. No image in this repository is a mock-up.

## 6. What is not done

- **No authentication.** Any caller can approve; `approved_by` is self-declared.
  This is the first thing a deployment would need and it is not a small change
  — the approver's verified identity belongs inside the signed grant.
- **No MP4.** ffmpeg is not installed on the build machine and is not a project
  dependency. The WebM walkthrough is real; `docs/video/README.md` has the
  exact render commands.
- **No accuracy metrics.** There is no labelled gold set for this corpus, so
  any number would be invented. Behaviour is measured instead: ordering,
  authorisation, approval integrity, degradation, error handling.
- **`ruff format` is advisory in CI** (`continue-on-error`). The code is lint
  clean but has not been run through the formatter, and reformatting 65 files
  at the end of a build is a change I would not review properly.
- **Single-process assumptions.** SQLite, an in-memory PII vault, synchronous
  request handling. All listed in the README's limitations.
- **The SEBI grievance circular** is not fetchable at its manifest URL; the
  bundled paraphrase is the only copy.

## 7. Files created

```
 71  Python modules under src/agentmesh/
  7  test modules (218 tests) across unit, integration, security, e2e
  4  scripts (import check, smoke test, screenshots, walkthrough, source fetch)
 14  data files (3 policies, 6 regulatory summaries, 1 graph, 1 manifest, 1 tampered sample)
  2  UI modules
  7  documentation files (README, architecture, security, examples, 4 video docs)
  5  infrastructure files (Dockerfile, compose, CI, .env.example, Makefile)
  7  screenshots + 1 walkthrough recording
```
