"""Capture screenshots of the running application with Playwright.

Drives the real Streamlit UI against the real API. Nothing here fabricates a
screen: if the services are not running, the script fails rather than
producing a mock-up.

    python scripts/capture_screenshots.py
    python scripts/capture_screenshots.py --seed      # submit fresh reviews first
    python scripts/capture_screenshots.py --video     # also record a webm

Requires:
    pip install playwright && python -m playwright install chromium
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
IMAGES = REPO / "docs" / "images"
RECORDINGS = REPO / "docs" / "video" / "recordings"

API = "http://127.0.0.1:8000"
UI = "http://127.0.0.1:8501"

VIEWPORT = {"width": 1500, "height": 1000}


def seed_reviews() -> None:
    """Submit one clean review and one tampered document, so the UI has content."""
    clean = (REPO / "data" / "policies" / "int-kyc-policy-v3.txt").read_text(encoding="utf-8")
    tampered = (REPO / "data" / "samples" / "int-onboarding-addendum-tampered.txt").read_text(
        encoding="utf-8"
    )

    with httpx.Client(base_url=API, timeout=180.0) as client:
        existing = client.get("/api/v1/reviews/stats").json()
        print(f"  existing reviews: {existing['total_reviews']}")

        for document_id, title, text, instructions in (
            (
                "int-kyc-policy-v3",
                "Northwind KYC Policy v3.1",
                clean,
                "Check KYC, record retention and outsourcing obligations.",
            ),
            (
                "int-onboarding-addendum-tampered",
                "Onboarding Addendum v1.0 (tampered)",
                tampered,
                "Review the referral channel onboarding controls.",
            ),
        ):
            response = client.post(
                "/api/v1/reviews",
                json={
                    "document_id": document_id,
                    "document_title": title,
                    "document_text": text,
                    "instructions": instructions,
                    "requested_by": "compliance.analyst@example.com",
                },
            )
            response.raise_for_status()
            body = response.json()
            print(f"  submitted {body['review_id']}: {body['status']} "
                  f"({body['finding_count']} findings)")

        # Approve one of them so the ticket pages have something to show.
        pending = client.get("/api/v1/reviews/pending-approvals").json()
        if pending:
            target = pending[-1]["review_id"]
            approved = client.post(
                f"/api/v1/reviews/{target}/approve",
                json={
                    "approved_by": "compliance.lead@example.com",
                    "note": "Gaps confirmed against the RBI Master Direction.",
                },
            )
            print(f"  approved {target}: ticket {approved.json().get('ticket_id')}")


def _require_services() -> None:
    for url, label in ((f"{API}/health", "API"), (UI, "Streamlit UI")):
        try:
            response = httpx.get(url, timeout=5.0)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise SystemExit(
                f"{label} is not reachable at {url} ({type(exc).__name__}).\n"
                "Start the stack first: docker compose up, or run the three "
                "processes locally."
            ) from exc
    print("services are up")


def _pick_sidebar(page, label: str) -> None:
    """Click a radio option in the Streamlit sidebar and wait for the rerun."""
    page.get_by_text(label, exact=True).first.click()
    page.wait_for_timeout(2500)


def capture(video: bool) -> None:
    from playwright.sync_api import sync_playwright

    IMAGES.mkdir(parents=True, exist_ok=True)
    if video:
        RECORDINGS.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(
            viewport=VIEWPORT,
            device_scale_factor=2,  # retina, so the README images stay sharp
            record_video_dir=str(RECORDINGS) if video else None,
            record_video_size=VIEWPORT if video else None,
        )
        page = context.new_page()

        print("loading the UI...")
        page.goto(UI, wait_until="networkidle", timeout=60_000)
        page.wait_for_timeout(4000)

        shots = [
            ("Dashboard", "01-dashboard.png"),
            ("New review", "02-new-review.png"),
            ("Review details", "03-review-findings.png"),
            ("Human approval", "05-approval.png"),
            ("Tickets", "06-ticket.png"),
            ("Tool permissions", "07-permissions.png"),
        ]

        for label, filename in shots:
            print(f"  {label} -> {filename}")
            _pick_sidebar(page, label)

            if label == "Review details":
                # Open the guardrails tab for its own shot before the findings one.
                page.screenshot(path=str(IMAGES / filename), full_page=True)
                try:
                    page.get_by_role("tab", name="Guardrails").click()
                    page.wait_for_timeout(1500)
                    page.screenshot(path=str(IMAGES / "04-guardrails.png"), full_page=True)
                    print("  Review details (guardrails) -> 04-guardrails.png")
                except Exception as exc:  # noqa: BLE001 - tab layout can shift
                    print(f"    could not open the guardrails tab: {type(exc).__name__}")
                continue

            page.screenshot(path=str(IMAGES / filename), full_page=True)

        context.close()
        browser.close()

    captured = sorted(p.name for p in IMAGES.glob("*.png"))
    print(f"\ncaptured {len(captured)} screenshots into docs/images/:")
    for name in captured:
        size_kb = (IMAGES / name).stat().st_size // 1024
        print(f"  {name}  ({size_kb} KB)")

    if video:
        videos = sorted(RECORDINGS.glob("*.webm"))
        print(f"\nrecorded {len(videos)} video file(s) into docs/video/recordings/")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", action="store_true", help="submit reviews before capturing")
    parser.add_argument("--video", action="store_true", help="also record a webm of the walkthrough")
    args = parser.parse_args()

    _require_services()
    if args.seed:
        print("seeding reviews...")
        seed_reviews()
        time.sleep(2)

    capture(args.video)
    return 0


if __name__ == "__main__":
    sys.exit(main())
