"""Start the real services and drive one review from submission to ticket.

This is the check that the mesh actually runs, as opposed to the test suite's
in-process wiring: two uvicorn processes, three MCP subprocesses, a real A2A
hop over HTTP, and the LangGraph checkpointer on disk.

Usage:
    python scripts/smoke_test.py            # start both services, then exercise
    python scripts/smoke_test.py --attach   # use services that are already up

Exit code 0 means a document went in and an approved, evidence-backed ticket
came out.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
API = "http://127.0.0.1:8000"
RESEARCH = "http://127.0.0.1:8100"

DOCUMENT = REPO / "data" / "policies" / "int-kyc-policy-v3.txt"


def _environment() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(SRC) + os.pathsep + env.get("PYTHONPATH", ""),
            "PYTHONUNBUFFERED": "1",
            "AGENTMESH_MODEL_PROVIDER": env.get("AGENTMESH_MODEL_PROVIDER", "mock"),
            "AGENTMESH_APPROVAL_SIGNING_KEY": env.get(
                "AGENTMESH_APPROVAL_SIGNING_KEY", "smoke-test-key"
            ),
            "AGENTMESH_LOG_LEVEL": env.get("AGENTMESH_LOG_LEVEL", "WARNING"),
            "AGENTMESH_RESEARCH_AGENT_URL": f"{RESEARCH}/",
        }
    )
    return env


def _wait_for(url: str, label: str, timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=3.0)
            if response.status_code == 200:
                print(f"  {label} is up")
                return
            last = f"HTTP {response.status_code}"
        except httpx.HTTPError as exc:
            last = type(exc).__name__
        time.sleep(1.0)
    raise SystemExit(f"{label} did not become healthy within {timeout:.0f}s ({last})")


def _start(module: str, log_path: Path, env: dict[str, str]) -> subprocess.Popen:
    handle = log_path.open("w", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-m", module],
        cwd=REPO,
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
    )


def run_flow() -> None:
    text = DOCUMENT.read_text(encoding="utf-8")

    with httpx.Client(base_url=API, timeout=180.0) as client:
        health = client.get("/health").json()
        print(f"\nhealth: provider={health['model_provider']} "
              f"pii={health['pii_engine']} mcp={health['mcp_sessions']} "
              f"research={health['research_agent_reachable']}")
        assert health["mcp_sessions"], "MCP sessions are not open"
        assert health["research_agent_reachable"], "the research agent is unreachable"

        print("\nsubmitting the review...")
        created = client.post(
            "/api/v1/reviews",
            json={
                "document_id": "int-kyc-policy-v3",
                "document_title": "Northwind KYC Policy v3.1",
                "document_text": text,
                "instructions": "Check KYC, record retention and outsourcing obligations.",
                "requested_by": "smoke-test@example.com",
            },
        )
        created.raise_for_status()
        accepted = created.json()
        review_id = accepted["review_id"]
        print(f"  review {review_id}: status={accepted['status']} "
              f"findings={accepted['finding_count']} "
              f"severity={accepted['highest_severity']}")
        assert accepted["awaiting_approval"], "the workflow did not pause for approval"

        detail = client.get(f"/api/v1/reviews/{review_id}").json()
        print(f"  nodes executed: {len(detail['timeline'])}")
        print(f"  pii engine: {detail['pii_summary'].get('engine')} "
              f"entities={detail['pii_summary'].get('entities')}")
        print(f"  research degraded: {detail['research']['degraded']}")
        for finding in detail["report"]["findings"]:
            citations = ", ".join(
                e["document_id"] + (f" cl.{e['clause']}" if e.get("clause") else "")
                for e in finding["evidence"]
            )
            print(f"    [{finding['severity']}] {finding['finding_id']}: {citations}")
            assert finding["evidence"], "a finding arrived with no evidence"

        pending = client.get("/api/v1/reviews/pending-approvals").json()
        assert review_id in {p["review_id"] for p in pending}
        print(f"  pending approvals: {len(pending)}")

        print("\napproving...")
        decision = client.post(
            f"/api/v1/reviews/{review_id}/approve",
            json={"approved_by": "smoke-test-approver@example.com", "note": "Smoke test."},
        )
        decision.raise_for_status()
        ticket_id = decision.json()["ticket_id"]
        assert ticket_id, f"no ticket was created: {decision.json()}"
        print(f"  ticket: {ticket_id}")

        ticket = client.get(f"/api/v1/tickets/{ticket_id}").json()
        print(f"  severity={ticket['severity']} findings={len(ticket['findings'])} "
              f"approved_by={ticket['approved_by']}")
        assert ticket["evidence_citations"], "the ticket carries no citations"

        print("\nchecking that a duplicate approval is refused...")
        duplicate = client.post(
            f"/api/v1/reviews/{review_id}/approve",
            json={"approved_by": "someone.else@example.com"},
        )
        assert duplicate.status_code == 409, f"expected 409, got {duplicate.status_code}"
        print(f"  refused with {duplicate.status_code}: {duplicate.json()['message']}")

        events = client.get(f"/api/v1/reviews/{review_id}/audit").json()
        actions = {e["action"] for e in events}
        required = {
            "review.submitted",
            "pii.redacted",
            "injection.screened",
            "research.delegated",
            "approval.granted",
            "ticket.created",
        }
        missing = required - actions
        assert not missing, f"audit trail is missing {missing}"
        print(f"\naudit trail: {len(events)} events, all required actions present")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--attach",
        action="store_true",
        help="use services that are already running instead of starting them",
    )
    args = parser.parse_args()

    env = _environment()
    logs = REPO / "var" / "smoke"
    logs.mkdir(parents=True, exist_ok=True)
    processes: list[subprocess.Popen] = []

    try:
        if not args.attach:
            print("starting the research agent...")
            processes.append(
                _start("agentmesh.agents.research.a2a_server", logs / "research.log", env)
            )
            _wait_for(f"{RESEARCH}/health", "research agent")

            print("starting the API...")
            processes.append(_start("agentmesh.api.main", logs / "api.log", env))
            _wait_for(f"{API}/health", "API")
        else:
            _wait_for(f"{RESEARCH}/health", "research agent", timeout=10)
            _wait_for(f"{API}/health", "API", timeout=10)

        run_flow()
        print("\nSMOKE TEST PASSED")
        return 0

    except AssertionError as exc:
        print(f"\nSMOKE TEST FAILED: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"\nSMOKE TEST ERROR: {type(exc).__name__}: {exc}")
        for log in sorted(logs.glob("*.log")):
            print(f"\n--- {log.name} (tail) ---")
            print("\n".join(log.read_text(encoding="utf-8").splitlines()[-25:]))
        return 1
    finally:
        for process in reversed(processes):
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    raise SystemExit(main())
