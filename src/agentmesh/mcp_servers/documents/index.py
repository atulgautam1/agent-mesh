"""Local document index behind the document MCP server.

Retrieval is a transparent BM25-ish keyword score over paragraph-sized
passages. That is a deliberate choice for a portfolio build: it has no model
dependency, it is fast, and - most importantly - it is auditable, so when a
finding cites a passage you can see exactly why that passage was returned.

The index is intentionally separated from the server module so that swapping
in embeddings or a vector store later means replacing one class, not rewriting
the tool handlers.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from agentmesh.config import get_settings
from agentmesh.observability import get_logger

log = get_logger(__name__)

HEADER_RE = re.compile(r"^([A-Z_]+):\s*(.*)$")
CLAUSE_RE = re.compile(r"^(?:Clause|Section|Para(?:graph)?)\s+([0-9]+(?:\.[0-9]+)*)", re.IGNORECASE)
NUMBERED_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)*)\s+\S")
TOKEN_RE = re.compile(r"[a-z0-9]+")

# .html is here for documents pulled by scripts/fetch_regulatory_sources.py:
# regulator sites serve circulars as web pages as often as PDFs.
SUPPORTED_SUFFIXES = frozenset({".txt", ".md", ".pdf", ".html", ".htm"})

SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|head|nav|footer)\b.*?</\1>", re.IGNORECASE | re.DOTALL
)
TAG_RE = re.compile(r"<[^>]+>")
BLOCK_END_RE = re.compile(r"</(p|div|tr|li|h[1-6]|table|section)>", re.IGNORECASE)

STOPWORDS = frozenset(
    # Function words plus the modal verbs that saturate regulatory prose
    # ("must", "shall", "should"); keeping them would make every passage
    # look similar to every query.
    """
    a an and are as at be but by for from has have in is it its not of on or
    that the their this to was were which with within each any all where when
    who whom whose than then they them there these those such per also
    must shall should may
    """.split()
)


def tokenize(text: str) -> list[str]:
    return [t for t in TOKEN_RE.findall(text.lower()) if t not in STOPWORDS and len(t) > 2]


@dataclass
class Passage:
    document_id: str
    passage_id: str
    text: str
    clause: str | None = None
    page: int | None = None
    position: int = 0
    tokens: Counter[str] = field(default_factory=Counter, repr=False)

    @property
    def length(self) -> int:
        return sum(self.tokens.values())


@dataclass
class Document:
    document_id: str
    title: str
    path: Path
    regulator: str = ""
    provenance: str = "unknown"
    source_url: str = ""
    collection: str = "policies"
    passages: list[Passage] = field(default_factory=list)

    @property
    def char_count(self) -> int:
        return sum(len(p.text) for p in self.passages)

    def metadata(self) -> dict:
        return {
            "document_id": self.document_id,
            "title": self.title,
            "regulator": self.regulator,
            "provenance": self.provenance,
            "source_url": self.source_url,
            "collection": self.collection,
            "passage_count": len(self.passages),
            "char_count": self.char_count,
        }


@dataclass
class SearchHit:
    document_id: str
    title: str
    passage_id: str
    clause: str | None
    page: int | None
    score: float
    snippet: str
    provenance: str
    source_url: str
    regulator: str


class DocumentIndex:
    """Loads .txt/.md/.pdf from the configured directories and scores passages."""

    def __init__(self, roots: dict[str, Path] | None = None) -> None:
        settings = get_settings()
        self.roots = roots or {
            "policies": settings.policy_dir,
            "regulatory": settings.regulatory_dir,
        }
        self.documents: dict[str, Document] = {}
        self._df: Counter[str] = Counter()
        self._avg_len: float = 1.0
        self._load()

    # -- loading ------------------------------------------------------------

    def _load(self) -> None:
        manifests = self._read_manifests()
        for collection, root in self.roots.items():
            if not root.exists():
                log.warning("documents.root_missing", collection=collection, path=str(root))
                continue
            for path in sorted(root.rglob("*")):
                if path.suffix.lower() not in SUPPORTED_SUFFIXES or not path.is_file():
                    continue
                try:
                    doc = self._load_document(path, collection, manifests)
                except Exception as exc:  # noqa: BLE001 - one bad file must not kill the index
                    log.warning("documents.load_failed", path=path.name, error=type(exc).__name__)
                    continue
                if doc.passages:
                    self.documents[doc.document_id] = doc

        self._build_statistics()
        log.info(
            "documents.index_ready",
            documents=len(self.documents),
            passages=sum(len(d.passages) for d in self.documents.values()),
        )

    def _read_manifests(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for root in self.roots.values():
            manifest = root / "manifest.json"
            if not manifest.exists():
                continue
            try:
                import json

                data = json.loads(manifest.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                log.warning("documents.manifest_unreadable", error=type(exc).__name__)
                continue
            for entry in data.get("documents", []):
                if entry.get("document_id"):
                    out[entry["document_id"]] = entry
        return out

    def _load_document(self, path: Path, collection: str, manifests: dict[str, dict]) -> Document:
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            headers: dict[str, str] = {}
            body_pages = _read_pdf(path)
        elif suffix in {".html", ".htm"}:
            headers = {}
            body_pages = [_html_to_text(path.read_text(encoding="utf-8", errors="replace"))]
        else:
            raw = path.read_text(encoding="utf-8", errors="replace")
            headers, body = _split_headers(raw)
            body_pages = [body]

        document_id = headers.get("DOCUMENT_ID") or path.stem
        # Anything fetched into regulatory/official/ is the genuine article.
        default_provenance = "official" if path.parent.name == "official" else "unknown"
        manifest = manifests.get(document_id, {})
        doc = Document(
            document_id=document_id,
            title=headers.get("TITLE") or manifest.get("title") or path.stem,
            path=path,
            regulator=headers.get("REGULATOR") or manifest.get("regulator", ""),
            provenance=headers.get("PROVENANCE") or manifest.get("provenance", default_provenance),
            source_url=headers.get("SOURCE_URL") or manifest.get("source_url", ""),
            collection=collection,
        )

        position = 0
        for page_no, page_text in enumerate(body_pages, start=1):
            page = page_no if path.suffix.lower() == ".pdf" else None
            for block in _split_paragraphs(page_text):
                clause = _detect_clause(block)
                passage = Passage(
                    document_id=doc.document_id,
                    passage_id=f"{doc.document_id}#p{position}",
                    text=block,
                    clause=clause,
                    page=page,
                    position=position,
                    tokens=Counter(tokenize(block)),
                )
                doc.passages.append(passage)
                position += 1
        return doc

    def _build_statistics(self) -> None:
        self._df = Counter()
        lengths: list[int] = []
        for doc in self.documents.values():
            for passage in doc.passages:
                lengths.append(passage.length)
                for term in passage.tokens:
                    self._df[term] += 1
        self._avg_len = (sum(lengths) / len(lengths)) if lengths else 1.0

    # -- query --------------------------------------------------------------

    @property
    def passage_count(self) -> int:
        return sum(len(d.passages) for d in self.documents.values())

    def list_documents(self, collection: str | None = None) -> list[dict]:
        docs = list(self.documents.values())
        if collection:
            docs = [d for d in docs if d.collection == collection]
        return [d.metadata() for d in sorted(docs, key=lambda d: d.document_id)]

    def get(self, document_id: str) -> Document | None:
        return self.documents.get(document_id)

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        collection: str | None = None,
        document_ids: list[str] | None = None,
    ) -> list[SearchHit]:
        terms = tokenize(query)
        if not terms:
            return []

        total_passages = max(self.passage_count, 1)
        wanted = set(document_ids) if document_ids else None
        scored: list[tuple[float, Document, Passage]] = []

        for doc in self.documents.values():
            if collection and doc.collection != collection:
                continue
            if wanted and doc.document_id not in wanted:
                continue
            for passage in doc.passages:
                score = self._score(terms, passage, total_passages)
                if score > 0:
                    scored.append((score, doc, passage))

        scored.sort(key=lambda row: (-row[0], row[1].document_id, row[2].position))
        return [
            SearchHit(
                document_id=doc.document_id,
                title=doc.title,
                passage_id=passage.passage_id,
                clause=passage.clause,
                page=passage.page,
                score=round(score, 4),
                snippet=_snippet(passage.text),
                provenance=doc.provenance,
                source_url=doc.source_url,
                regulator=doc.regulator,
            )
            for score, doc, passage in scored[: max(1, limit)]
        ]

    def _score(self, terms: list[str], passage: Passage, total_passages: int) -> float:
        """Okapi BM25 with the usual k1/b constants."""
        if not passage.tokens:
            return 0.0
        k1, b = 1.5, 0.75
        score = 0.0
        for term in set(terms):
            tf = passage.tokens.get(term, 0)
            if not tf:
                continue
            df = self._df.get(term, 0) or 1
            idf = math.log(1 + (total_passages - df + 0.5) / (df + 0.5))
            denom = tf + k1 * (1 - b + b * passage.length / max(self._avg_len, 1e-6))
            score += idf * (tf * (k1 + 1)) / denom
        return score


def _split_headers(raw: str) -> tuple[dict[str, str], str]:
    """Pull the ``KEY: value`` block off the top of a demo document."""
    headers: dict[str, str] = {}
    lines = raw.splitlines()
    cursor = 0
    for line in lines:
        if not line.strip():
            cursor += 1
            continue
        m = HEADER_RE.match(line.strip())
        if not m:
            break
        headers[m.group(1)] = m.group(2).strip()
        cursor += 1
    return headers, "\n".join(lines[cursor:])


def _split_paragraphs(text: str, *, min_chars: int = 60, max_chars: int = 1600) -> list[str]:
    """Blank-line separated blocks, with runts merged and giants split."""
    blocks: list[str] = []
    for raw_block in re.split(r"\n\s*\n", text):
        block = " ".join(raw_block.split())
        if not block:
            continue
        if len(block) <= max_chars:
            blocks.append(block)
            continue
        # Split long blocks on sentence boundaries rather than mid-word.
        sentences = re.split(r"(?<=[.;])\s+", block)
        current = ""
        for sentence in sentences:
            if len(current) + len(sentence) + 1 > max_chars and current:
                blocks.append(current.strip())
                current = sentence
            else:
                current = f"{current} {sentence}".strip()
        if current:
            blocks.append(current.strip())

    # Fold short blocks into a neighbour. A runt is usually a heading, and a
    # heading on its own is a useless passage - worse, it strips the clause
    # marker off the paragraph that follows it. Leading runts therefore merge
    # forward, everything else merges back.
    merged: list[str] = []
    pending = ""
    for block in blocks:
        if pending:
            block = f"{pending} {block}"
            pending = ""
        if len(block) < min_chars:
            if merged:
                merged[-1] = f"{merged[-1]} {block}"
            else:
                pending = block
            continue
        merged.append(block)
    if pending:
        merged.append(pending)
    return merged


def _detect_clause(block: str) -> str | None:
    m = CLAUSE_RE.match(block)
    if m:
        return m.group(1)
    m = NUMBERED_RE.match(block)
    return m.group(1) if m else None


def _snippet(text: str, limit: int = 600) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _html_to_text(raw: str) -> str:
    """Strip tags from a fetched regulator page.

    Deliberately minimal - no parser dependency, and the goal is passages a
    reviewer can read, not a faithful DOM. Page chrome survives in places,
    which is why these documents are marked provenance=official and kept out
    of the bundled corpus.
    """
    text = SCRIPT_STYLE_RE.sub(" ", raw)
    text = BLOCK_END_RE.sub("\n\n", text)
    text = TAG_RE.sub(" ", text)
    for entity, char in (
        ("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"),
        ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'"),
    ):
        text = text.replace(entity, char)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n\n".join(line for line in lines if line)


def _read_pdf(path: Path) -> list[str]:
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover
        log.warning("documents.pypdf_missing", path=path.name)
        return []
    try:
        reader = PdfReader(str(path))
    except Exception as exc:  # noqa: BLE001 - corrupt or encrypted PDF
        log.warning("documents.pdf_unreadable", path=path.name, error=type(exc).__name__)
        return []
    pages: list[str] = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:  # noqa: BLE001
            pages.append("")
    return pages


@lru_cache(maxsize=1)
def get_index() -> DocumentIndex:
    return DocumentIndex()


def reset_index() -> None:
    get_index.cache_clear()
