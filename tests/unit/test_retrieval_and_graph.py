"""Document index and regulatory graph internals."""

from __future__ import annotations

import json

from agentmesh.mcp_servers.documents.index import (
    DocumentIndex,
    _detect_clause,
    _html_to_text,
    _split_headers,
    _split_paragraphs,
    tokenize,
)
from agentmesh.mcp_servers.graph.store import GraphStore

# -- tokenisation and chunking ------------------------------------------------


def test_tokenize_drops_stopwords_and_short_tokens():
    tokens = tokenize("The entity must maintain a board-approved KYC policy at all times")
    assert "entity" in tokens
    assert "maintain" in tokens
    assert "the" not in tokens
    assert "at" not in tokens


def test_headers_are_split_from_the_body():
    raw = "DOCUMENT_ID: abc\nTITLE: A Title\n\nFirst paragraph of the body."
    headers, body = _split_headers(raw)
    assert headers["DOCUMENT_ID"] == "abc"
    assert headers["TITLE"] == "A Title"
    assert body.strip().startswith("First paragraph")


def test_long_blocks_are_split_on_sentence_boundaries():
    block = ". ".join(f"Sentence number {i} about retention of records" for i in range(80))
    chunks = _split_paragraphs(block, max_chars=400)
    assert len(chunks) > 1
    assert all(len(c) <= 500 for c in chunks)
    assert not any(c.endswith("Senten") for c in chunks)


def test_short_runt_paragraphs_are_merged():
    chunks = _split_paragraphs("Heading\n\n" + "A sufficiently long paragraph. " * 5)
    assert len(chunks) == 1


def test_clause_detection():
    assert _detect_clause("Clause 3.1 - Officially valid documents") == "3.1"
    assert _detect_clause("Section 7 Reporting") == "7"
    assert _detect_clause("2.3 Products are not offered") == "2.3"
    assert _detect_clause("This paragraph has no clause marker") is None


# -- index ----------------------------------------------------------------------


def test_index_loads_the_bundled_corpus(document_index):
    ids = {d["document_id"] for d in document_index.list_documents()}
    assert "rbi-kyc-md-2016-summary" in ids
    assert "int-kyc-policy-v3" in ids
    assert document_index.passage_count > 50


def test_index_records_provenance_and_source_url(document_index):
    doc = document_index.get("rbi-kyc-md-2016-summary")
    assert doc is not None
    assert doc.provenance == "paraphrase"
    assert doc.source_url.startswith("https://www.rbi.org.in")
    assert doc.regulator == "RBI"


def test_internal_policies_are_marked_synthetic(document_index):
    doc = document_index.get("int-kyc-policy-v3")
    assert doc.provenance == "synthetic"
    assert doc.collection == "policies"


def test_search_ranks_the_relevant_clause_first(document_index):
    hits = document_index.search("retention period transaction records five years", limit=3)
    assert hits
    assert hits[0].document_id == "rbi-record-retention-summary"
    assert hits[0].clause in {"2", "3"}
    assert hits[0].score > 0


def test_search_scores_descend(document_index):
    hits = document_index.search("cyber incident reporting timeline", limit=5)
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)


def test_search_can_be_scoped_to_a_collection(document_index):
    hits = document_index.search("policy", limit=10, collection="policies")
    assert hits
    assert all(document_index.get(h.document_id).collection == "policies" for h in hits)


def test_search_can_be_scoped_to_documents(document_index):
    hits = document_index.search("records", limit=5, document_ids=["rbi-record-retention-summary"])
    assert hits
    assert {h.document_id for h in hits} == {"rbi-record-retention-summary"}


def test_search_with_only_stopwords_returns_nothing(document_index):
    assert document_index.search("the and of", limit=5) == []


def test_missing_document_returns_none(document_index):
    assert document_index.get("no-such-document") is None


def test_index_survives_a_missing_directory(tmp_path):
    index = DocumentIndex(roots={"policies": tmp_path / "does-not-exist"})
    assert index.list_documents() == []
    assert index.search("anything") == []


def test_index_skips_unreadable_files(tmp_path):
    """One corrupt file must not take out the whole index."""
    (tmp_path / "good.txt").write_text(
        "DOCUMENT_ID: good\nTITLE: Good\n\nA readable paragraph about retention of records.",
        encoding="utf-8",
    )
    (tmp_path / "broken.pdf").write_bytes(b"this is not a pdf")

    index = DocumentIndex(roots={"policies": tmp_path})
    assert {d["document_id"] for d in index.list_documents()} == {"good"}


def test_html_is_stripped_to_readable_text():
    """Regulator sites serve circulars as web pages as often as PDFs."""
    html = (
        "<html><head><style>.x{color:red}</style><script>var a=1;</script></head>"
        "<body><nav>Home | About</nav>"
        "<p>Clause 3 requires verification using officially valid documents.</p>"
        "<p>Records must be kept for five &amp; a half years.</p>"
        "<footer>Copyright</footer></body></html>"
    )
    text = _html_to_text(html)

    assert "Clause 3 requires verification" in text
    assert "five & a half years" in text
    for noise in ("color:red", "var a=1", "Home | About", "Copyright", "<p>"):
        assert noise not in text, f"{noise!r} survived the strip"


def test_fetched_official_html_is_indexed_and_marked(tmp_path):
    """Files under regulatory/official/ are the genuine article, not a paraphrase."""
    official = tmp_path / "official"
    official.mkdir()
    (official / "rbi-kyc-md-2016-official.html").write_text(
        "<html><body><p>Clause 3 - Customer identification procedure. "
        "The entity must verify identity using reliable independent documents.</p>"
        "<p>Clause 7 - Records must be retained for at least five years.</p>"
        "</body></html>",
        encoding="utf-8",
    )

    index = DocumentIndex(roots={"regulatory": tmp_path})
    documents = index.list_documents()
    assert len(documents) == 1
    assert documents[0]["document_id"] == "rbi-kyc-md-2016-official"
    assert documents[0]["provenance"] == "official"

    hits = index.search("retained five years records", limit=2)
    assert hits
    assert hits[0].provenance == "official"


# -- graph ------------------------------------------------------------------------


def test_graph_loads_all_node_types(graph_store):
    stats = graph_store.stats()
    assert stats["Regulation"] >= 6
    assert stats["Requirement"] >= 15
    assert stats["Control"] >= 15
    assert stats["Owner"] >= 6
    assert stats["edges"] > 40


def test_full_chain_from_regulation_to_owner(graph_store):
    rows = graph_store.paths_from_regulation("REG-RBI-KYC")
    assert rows
    covered = [r for r in rows if r["control"]]
    assert covered
    assert any(r["owners"] for r in covered)


def test_resolution_by_id_name_topic_and_document(graph_store):
    assert graph_store.resolve("REG-RBI-KYC")[0].id == "REG-RBI-KYC"
    assert graph_store.resolve("rbi-kyc-md-2016-summary")[0].type == "Regulation"
    assert graph_store.resolve("record-retention")[0].type == "Requirement"
    assert graph_store.resolve("CTL-VND-003")[0].type == "Control"


def test_resolution_of_an_unknown_term_is_empty(graph_store):
    assert graph_store.resolve("zzzz-nonexistent-term") == []
    assert graph_store.resolve("") == []


def test_uncovered_and_gap_controls_are_discoverable(graph_store):
    rows = graph_store.paths_from_regulation("REG-RBI-OUTSRC")
    gaps = [r for r in rows if r["coverage"] == "gap"]
    assert gaps, "the synthetic graph should contain at least one gap to find"
    assert gaps[0]["requirement"]["id"] == "REQ-OUT-EXIT"


def test_reverse_traversal_from_owner(graph_store):
    controls = graph_store.controls_for_owner("OWN-CISO")
    assert {c.id for c in controls} >= {"CTL-SEC-001", "CTL-SEC-002"}


def test_every_control_has_an_owner(graph_store):
    """A control nobody owns cannot be assigned, so the dataset should not have one."""
    orphans = [c.id for c in graph_store.nodes_of_type("Control") if not graph_store.owners_for(c.id)]
    assert orphans == []


def test_every_requirement_belongs_to_a_regulation(graph_store):
    orphans = [
        r.id
        for r in graph_store.nodes_of_type("Requirement")
        if not graph_store.regulations_for_requirement(r.id)
    ]
    assert orphans == []


def test_dangling_edges_are_dropped(tmp_path):
    path = tmp_path / "graph.json"
    path.write_text(
        json.dumps(
            {
                "nodes": [{"id": "A", "type": "Regulation", "name": "A"}],
                "edges": [{"from": "A", "type": "HAS_REQUIREMENT", "to": "MISSING"}],
            }
        ),
        encoding="utf-8",
    )
    store = GraphStore(path=path)
    assert store.node("A") is not None
    assert store.requirements_for("A") == []


def test_missing_graph_file_yields_an_empty_store(tmp_path):
    store = GraphStore(path=tmp_path / "nope.json")
    assert store.nodes == {}
    assert store.resolve("anything") == []
