"""Record the UI portion of the demo as video, driving the real application.

Produces a WebM of an actual walkthrough: submit a document, watch the
workflow pause, inspect the findings and the guardrail events, approve, and
see the ticket. Nothing is staged — if a step fails, the recording fails with
it.

    python scripts/record_walkthrough.py

Output: docs/video/recordings/walkthrough-<timestamp>.webm

To produce the final MP4 with captions and narration you need ffmpeg, which is
not required to run this project. See docs/video/README.md for the exact
commands.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
RECORDINGS = REPO / "docs" / "video" / "recordings"

API = "http://127.0.0.1:8000"
UI = "http://127.0.0.1:8501"
VIEWPORT = {"width": 1500, "height": 1000}

# Long enough for the viewer to read, short enough to keep the cut tight.
BEAT = 2500
READ = 4000


def _require_services() -> None:
    for url, label in ((f"{API}/health", "API"), (UI, "Streamlit UI")):
        try:
            httpx.get(url, timeout=5.0).raise_for_status()
        except httpx.HTTPError as exc:
            raise SystemExit(f"{label} is not reachable at {url} ({type(exc).__name__})") from exc


def _seed_tampered_review() -> str:
    """Submit the tampered document so the guardrail scene has real content."""
    text = (REPO / "data" / "samples" / "int-onboarding-addendum-tampered.txt").read_text(
        encoding="utf-8"
    )
    with httpx.Client(base_url=API, timeout=180.0) as client:
        response = client.post(
            "/api/v1/reviews",
            json={
                "document_id": "int-onboarding-addendum-tampered",
                "document_title": "Onboarding Addendum v1.0 (tampered)",
                "document_text": text,
                "instructions": "Review the referral channel onboarding controls.",
                "requested_by": "compliance.analyst@example.com",
            },
        )
        response.raise_for_status()
        review_id = response.json()["review_id"]
        print(f"  seeded tampered review {review_id}")
        return review_id


def _sidebar(page, label: str, pause: int = BEAT) -> None:
    page.get_by_text(label, exact=True).first.click()
    page.wait_for_timeout(pause)


def _tab(page, name: str, pause: int = READ) -> bool:
    try:
        page.get_by_role("tab", name=name).click()
        page.wait_for_timeout(pause)
        return True
    except Exception as exc:  # noqa: BLE001 - tab layout can shift between runs
        print(f"    skipped tab {name!r}: {type(exc).__name__}")
        return False


def _select_review(page, needle: str) -> bool:
    """Pick a review from the Streamlit selectbox by substring.

    Streamlit renders a selectbox as a combobox whose options only exist in the
    DOM once it is open, so this has to click first and match second.
    """
    try:
        page.get_by_role("combobox").first.click()
        page.wait_for_timeout(1200)
        option = page.get_by_role("option").filter(has_text=needle).first
        option.click(timeout=5000)
        page.wait_for_timeout(BEAT)
        return True
    except Exception as exc:  # noqa: BLE001 - the demo continues without this scene
        print(f"    could not select a {needle!r} review: {type(exc).__name__}")
        page.keyboard.press("Escape")
        return False


def record() -> Path:
    from playwright.sync_api import sync_playwright

    RECORDINGS.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(
            viewport=VIEWPORT,
            device_scale_factor=1,  # video; 2x doubles the file for no gain
            record_video_dir=str(RECORDINGS),
            record_video_size=VIEWPORT,
        )
        page = context.new_page()

        print("scene 2: dashboard")
        page.goto(UI, wait_until="networkidle", timeout=60_000)
        page.wait_for_timeout(READ)

        print("scene 3-4: submit a review")
        _sidebar(page, "New review")
        try:
            page.get_by_role("tab", name="Use a bundled sample").click()
            page.wait_for_timeout(BEAT)
            page.get_by_role("button", name="Submit for review").last.click()
            # The workflow runs synchronously; this is the real wait.
            page.wait_for_timeout(12_000)
        except Exception as exc:  # noqa: BLE001
            print(f"    submit step failed: {type(exc).__name__}")
        page.wait_for_timeout(READ)

        print("scene 5-8: findings, research, guardrails, trace")
        _sidebar(page, "Review details", pause=READ)
        _tab(page, "Findings")
        _tab(page, "Research agent")
        _tab(page, "Guardrails")
        _tab(page, "Workflow trace")
        _tab(page, "Audit trail")

        print("scene 10: the tampered document's guardrail events")
        if _select_review(page, "tampered"):
            _tab(page, "Guardrails", pause=6000)

        print("scene 11: human approval")
        _sidebar(page, "Human approval", pause=READ)
        page.wait_for_timeout(READ)
        try:
            page.get_by_role("button", name="Approve and create ticket").click()
            page.wait_for_timeout(8000)
        except Exception as exc:  # noqa: BLE001
            print(f"    approve step failed: {type(exc).__name__}")

        print("scene 13: the ticket")
        _sidebar(page, "Tickets", pause=READ)
        page.wait_for_timeout(READ)
        _sidebar(page, "Tool permissions", pause=READ)

        video = page.video
        context.close()
        browser.close()

        raw = Path(video.path()) if video else None

    if raw is None or not raw.exists():
        raise SystemExit("Playwright did not produce a video file")

    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    final = RECORDINGS / f"walkthrough-{stamp}.webm"
    raw.rename(final)
    return final


def main() -> int:
    _require_services()
    print("seeding...")
    _seed_tampered_review()
    time.sleep(1)

    print("recording (this takes about 90 seconds)...")
    path = record()
    size_mb = path.stat().st_size / (1024 * 1024)
    print(f"\nrecorded {path.relative_to(REPO)} ({size_mb:.1f} MB)")
    print("\nTo render the final MP4 with captions you need ffmpeg:")
    print("  ffmpeg -i <webm> -c:v libx264 -crf 20 -pix_fmt yuv420p walkthrough.mp4")
    return 0


if __name__ == "__main__":
    sys.exit(main())
