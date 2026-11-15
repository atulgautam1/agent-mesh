"""Download the official RBI and SEBI documents the bundled summaries paraphrase.

The repository ships paraphrased summaries, not regulatory text, because the
redistribution terms for these documents are unclear and inventing clause text
would be worse. This script fetches the real ones into
``data/regulatory/official/`` (git-ignored), where the document MCP server
indexes them alongside the summaries and marks them ``provenance: official``.

    python scripts/fetch_regulatory_sources.py
    python scripts/fetch_regulatory_sources.py --list     # just print the sources
    python scripts/fetch_regulatory_sources.py --force    # re-download

Regulator sites change their URLs and sometimes block automated clients. A
failure here is expected and non-fatal: the application runs on the bundled
summaries either way, and the script tells you which ones to fetch by hand.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
MANIFEST = REPO / "data" / "regulatory" / "manifest.json"
TARGET = REPO / "data" / "regulatory" / "official"

# A plain client is refused by some regulator sites.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; agent-mesh/0.4; "
        "+https://github.com/agentmesh/agent-mesh)"
    ),
    "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
}


def load_sources() -> list[dict]:
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    return [d for d in data.get("documents", []) if d.get("source_url")]


def print_sources(sources: list[dict]) -> None:
    print(f"{len(sources)} official sources referenced by the bundled summaries:\n")
    for source in sources:
        print(f"  {source['document_id']}")
        print(f"    {source.get('official_title', source['title'])}")
        print(f"    {source['regulator']}  {source['source_url']}\n")


def _extension(response: httpx.Response) -> str:
    content_type = response.headers.get("content-type", "").lower()
    if "pdf" in content_type:
        return ".pdf"
    if "html" in content_type:
        return ".html"
    return ".txt"


def fetch(sources: list[dict], *, force: bool) -> tuple[int, int]:
    TARGET.mkdir(parents=True, exist_ok=True)
    ok = failed = 0

    with httpx.Client(headers=HEADERS, timeout=60.0, follow_redirects=True) as client:
        for source in sources:
            document_id = source["document_id"].replace("-summary", "-official")
            existing = list(TARGET.glob(f"{document_id}.*"))
            if existing and not force:
                print(f"  skip   {document_id} (already present)")
                ok += 1
                continue

            try:
                response = client.get(source["source_url"])
                response.raise_for_status()
            except httpx.HTTPError as exc:
                print(f"  FAIL   {document_id}: {type(exc).__name__}")
                print(f"         fetch manually from {source['source_url']}")
                failed += 1
                continue

            path = TARGET / f"{document_id}{_extension(response)}"
            path.write_bytes(response.content)
            size_kb = len(response.content) // 1024
            print(f"  ok     {document_id} -> {path.name} ({size_kb} KB)")
            ok += 1

    return ok, failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="print the sources and exit")
    parser.add_argument("--force", action="store_true", help="re-download existing files")
    args = parser.parse_args()

    sources = load_sources()
    if args.list:
        print_sources(sources)
        return 0

    print(f"fetching {len(sources)} official sources into {TARGET.relative_to(REPO)}/\n")
    ok, failed = fetch(sources, force=args.force)

    print(f"\n{ok} available, {failed} failed")
    if failed:
        print(
            "\nRegulator sites change URLs and sometimes block automated clients.\n"
            "The application runs on the bundled summaries regardless; fetch the\n"
            "failures by hand from the URLs above if you want official text.\n"
            "An HTML download is indexed as text and will include page chrome."
        )
    else:
        print("\nRestart the API so the document server reindexes the corpus.")

    # Always exit 0: a missing optional download must not fail a build step.
    return 0


if __name__ == "__main__":
    sys.exit(main())
