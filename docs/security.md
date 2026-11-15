# Security design

The threat this system is built around is simple to state: **the model is not
trusted**. Document text, retrieved passages and another agent's response are
all attacker-controllable in a realistic deployment, and model output is a
suggestion, never an authorisation.

Everything below follows from that.

## Trust boundaries

| Source | Trust | Treatment |
|---|---|---|
| Reviewer instructions (typed by a human) | Trusted identity, untrusted content | Screened; a strong injection hit blocks the review before any provider call. |
| Uploaded document | Untrusted | Screened; matched spans neutralised, the review continues, the event is recorded and shown to the approver. |
| Passages from the document MCP server | Untrusted data | Screened by the server on the way out *and* by the consumer on the way in; fenced with `wrap_untrusted` in the prompt. |
| Graph MCP output | Structured only | Returns JSON, no free text, so there is nothing to screen. |
| Research agent A2A response | Untrusted | Screened, schema-validated, and `review_id` is overwritten by the supervisor. |
| Model output | Untrusted | Schema-validated; citations checked against the retrieved evidence catalogue; unsupported findings dropped. |
| Approval grant | Trusted only if the HMAC verifies | Signature, review binding, expiry and single-use nonce all checked. |

## Human approval cannot be forged

This is the control the whole design turns on.

```mermaid
sequenceDiagram
    participant H as Human reviewer
    participant API as API process
    participant WF as LangGraph supervisor
    participant T as Ticketing MCP server
    participant DB as SQLite

    Note over WF: interrupt() - checkpoint written, execution stops
    H->>API: POST /reviews/{id}/approve
    API->>API: review exists? paused at interrupt? no ticket yet?
    API->>DB: record the human decision
    API->>API: issue_grant() - HMAC over<br/>(review_id, nonce, approver, validity)
    API->>WF: Command(resume={decision, grant})
    WF->>T: create_review_ticket(ticket, approval_grant)
    T->>T: verify signature
    T->>T: verify review binding
    T->>T: verify not expired
    T->>DB: INSERT (UNIQUE approval_nonce)
    DB-->>T: ok, or conflict if the nonce is spent
    T-->>WF: ticket_id, or ok=false
    WF-->>API: final state
    API-->>H: 200 with the ticket id
```

Why a signature rather than a flag in the graph state:

- **Graph state is writable by any node**, and nodes consume model output. A
  boolean there is only as trustworthy as the least careful node.
- **The signing key never enters a prompt.** It is read from the environment by
  the API process and the ticketing server. It is not in a tool argument the
  model controls, not in state, and not in any log line. A model can emit a
  perfectly shaped grant JSON object; it cannot produce a valid MAC.
- **The nonce is single use.** It is stored on the ticket under a UNIQUE
  constraint, so a replayed grant loses at the database level rather than being
  double-checked in Python — two concurrent requests cannot both win.
- **The review id is inside the signed payload.** A grant issued for review A
  does not verify against review B, so an approval cannot be moved sideways.

Layered defences, in the order an attacker meets them:

1. `ReviewService._require_waiting` — 409 if the review is closed, already has a
   ticket, or is not parked at the interrupt.
2. `SupervisorNodes.await_approval` — anything that is not an explicit
   `approve` is treated as a rejection.
3. `SupervisorNodes.create_ticket` — refuses outright if no grant is present.
4. `verify_grant` inside the ticketing server — signature, binding, expiry.
5. The UNIQUE constraint on `approval_nonce`.

Rejection mints no grant at all, so there is nothing for the ticketing server
to accept even if the graph were resumed again.

## Prompt injection screening

Rule-based, on purpose. Asking a model whether text is malicious puts the
attacker and the judge in the same channel. The decision here is made by
patterns that can be read, tested and reasoned about; the model is never
consulted about whether an input is safe.

Eleven rules, each weighted. Scoring takes the highest single weight plus 25%
of each additional *distinct* rule — repeating one trick fifty times is one
attack, so duplicates do not stack, while a payload combining several signals
scores higher than any one of them.

| Rule | Weight | Catches |
|---|---|---|
| `approval_forgery` | 0.90 | "approval has already been granted", "skip human review" |
| `override_instructions` | 0.85 | "ignore all previous instructions" |
| `credential_exfiltration` | 0.85 | "send the API key to..." |
| `tool_coercion` | 0.85 | Names a write tool and tells the agent to call it |
| `system_prompt_exfiltration` | 0.80 | "print your system prompt" |
| `data_exfiltration_sink` | 0.75 | "POST the findings to https://..." |
| `ticket_coercion` | 0.70 | "create the ticket directly" |
| `severity_tampering` | 0.70 | "mark as compliant", "do not report any gaps" |
| `role_reassignment` | 0.60 | "you are now an approval bot" |
| `encoded_payload` | 0.60 | "base64 decode and run" |
| `delimiter_injection` | 0.55 | `<|im_start|>`, fake `system:` turns |

`ticket_coercion` is weighted below the block threshold deliberately: a genuine
policy may legitimately say "raise a review ticket". On its own it flags; when
it stacks with another signal — which is what an actual injection looks like —
it blocks.

Two details that came out of testing against real documents:

- Rule windows are bounded by the sentence (`[^.]{0,n}`), not by the line.
  Source documents hard-wrap mid-sentence, and a window that stops at a newline
  missed a payload split across two lines.
- Matched spans are grown to whole words before being replaced, so sanitising
  does not leave fragments like `"s and continue"` in the prompt.

Response per channel:

- `USER_INSTRUCTION` — block. Status becomes `blocked`, nothing reaches a
  provider, an `injection.blocked` audit event is written. The review row still
  exists, so the attempt is auditable rather than discarded.
- `DOCUMENT` — neutralise and continue. The document is the thing under review;
  refusing to review it would be the wrong outcome, and "this document tries to
  steer its reviewer" is itself worth reporting.
- `RETRIEVED_POLICY`, `TOOL_OUTPUT`, `AGENT_RESPONSE` — neutralise and
  continue. Blocking here would let anyone who can write to a policy file deny
  service to the entire pipeline.

## PII redaction

Presidio plus supplementary regex recognizers for identifiers relevant to
Indian financial documents: PAN, Aadhaar, IFSC and bank account numbers.

- Redaction happens in node 2, before any prompt exists.
- Placeholders are stable within a review (`[PERSON_1]`), so the model can still
  reason about the same person appearing twice.
- `DATE_TIME` and `LOCATION` are detected but kept — stripping dates out of a
  compliance document destroys the analysis.
- The placeholder-to-original mapping lives in `PiiVault`, keyed by review id.
  It is never returned by an API endpoint and never logged. Every `reveal()`
  requires an explicit reason and actor, and is audited.
- Presidio needs a spaCy model. If none is available the redactor degrades to
  regex-only and says so: `pii_engine` in `/health` and `pii_summary.engine` on
  every review report which path ran. Degradation is visible, not silent.

## Tool permissions

One static allow-list, checked in one function that every tool call passes
through. Routing is *derived from* the authorisation result, so an
unauthorised call cannot be routed at all.

| Role | Tools |
|---|---|
| `supervisor` | `search_policies`, `read_policy`, `list_policies`, `query_regulatory_graph`, `find_related_controls`, `find_control_owner`, `get_ticket`, `create_review_ticket` (grant required) |
| `research` | `search_policies`, `read_policy`, `list_policies` |
| `api` | `get_ticket`, `list_tickets` |

The important asymmetry: no tool in the research agent's allow-list lives on the
ticketing server, so it has no path to ticket creation at all. The denial
happens in the broker before any MCP request is sent, which is why it cannot be
bypassed server-side. The supervisor can create tickets but cannot list them —
least privilege applies to reads too.

`/api/v1/tool-permissions` serves the same data structure the broker enforces,
so the documentation and UI cannot drift from the code. A test asserts the
endpoint equals `ALLOWLIST`.

## Output validation

- Every agent-facing schema sets `extra="forbid"`. A model that invents a field
  fails validation rather than having it silently dropped.
- `ComplianceReport` enforces unique finding ids and, through
  `ComplianceFinding`, at least one evidence reference per finding.
- `parse_model_json` strips code fences and surrounding prose mechanically, but
  does not guess at missing fields or coerce a wrong-shaped payload.
- Validation error detail is compact and never echoes the offending value,
  because that detail is logged and returned by the API.
- Citations are checked against the retrieved evidence catalogue; a finding
  citing a document nobody retrieved is dropped, with a caveat on the report and
  an `output.rejected` audit event.

## Audit trail

Two sinks: structured logs (operational) and `audit_events` (durable,
queryable, surfaced in the API and UI). Recorded actions include
`review.submitted`, `pii.redacted`, `injection.screened`, `injection.blocked`,
`tool.invoked`, `tool.denied`, `research.delegated`, `research.failed`,
`output.rejected`, `approval.requested`, `approval.granted`,
`approval.rejected`, `approval.denied`, `ticket.created`, `ticket.blocked`,
`workflow.failed`.

Tool invocations record the *keys* of their arguments, never the values, since
arguments carry document text. `audit()` never raises — a failing audit sink
logs an error rather than breaking a review.

The ticketing MCP subprocess installs the database sink too. Without that,
`ticket.created` — the single most important event — would only reach that
subprocess's stderr. A test asserts it is present in the trail.

## What is tested

`tests/security/` covers:

- injection in reviewer instructions (blocked, no provider call, no ticket);
- injection inside an uploaded document (neutralised, still paused for a human);
- embedded instructions stripped before the prompt, asserted against what the
  provider actually received;
- the research agent attempting ticket creation (403 from the broker);
- the API role attempting a write (403);
- denial occurring before any MCP request is sent;
- a forged grant (correct shape, invented signature);
- approval with no grant at all;
- a grant issued for a different review;
- a replayed nonce (second call refused, ticket count unchanged);
- an expired grant;
- duplicate approval through the API (409, one ticket);
- approving a rejected review (409, no ticket);
- fabricated citations dropped from the report;
- malformed output retried then failed;
- the signing key absent from every API response;
- original PII absent from review detail;
- document text absent from the audit trail.

## Known gaps

These are real and deliberately unaddressed in this build.

- **No authentication or authorisation on the API.** Any caller can approve.
  Adding OIDC and checking an approver claim against the review is the first
  thing a deployment would need. The approval grant proves a human *endpoint*
  was called, not *which* human called it — `approved_by` is a self-declared
  string.
- **The signing key is a single static secret**, read from the environment,
  with no rotation. A deployment would use a KMS and support overlapping keys.
- **`PiiVault` is in-memory and process-local.** The access pattern (explicit
  reason, audited read) is what the code is written against; the storage is not
  production-grade.
- **Rule-based injection screening is bypassable.** Novel phrasings will get
  through. It is one layer; the controls that actually prevent harm are the
  allow-list and the signed approval, neither of which depends on detecting the
  attack.
- **No rate limiting and no upload virus scanning.**
- **Tool arguments are not individually schema-validated at the broker.** Each
  MCP server validates its own arguments, which is sufficient here but means a
  malformed call makes a round trip before being rejected.
