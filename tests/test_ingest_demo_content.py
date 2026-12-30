"""
Runs for real (stdlib + Fakes only, like test_eval_harness.py): confirms
that the approved content in content/approved/ still parses, chunks and
writes without errors, and that it covers what the FAQ says it covers —
not that semantic search works (that needs a real embedder, see the
scripts/ingest_demo_content.py docstring).
"""

from pathlib import Path

from scripts.ingest_demo_content import discover_documents
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter, ingest_document, promote_version

_DEMO_FAQ_PATH = Path(__file__).parent.parent / "content" / "approved" / "demo-practice" / "v1.md"


def test_demo_faq_file_exists_and_is_nonempty():
    """The demo FAQ is in the repository and has content."""
    assert _DEMO_FAQ_PATH.exists()
    assert len(_DEMO_FAQ_PATH.read_text(encoding="utf-8")) > 500


def test_demo_faq_ingests_and_promotes_without_error():
    """The demo FAQ can be ingested and made live."""
    embedder = FakeEmbedder()
    writer = InMemoryPracticeBrainWriter()
    document_text = _DEMO_FAQ_PATH.read_text(encoding="utf-8")

    rows = ingest_document(
        practice_id="demo-practice",
        version_id="v1",
        source_uri="content/approved/demo-practice/v1.md",
        document_text=document_text,
        embedder=embedder,
        writer=writer,
    )
    assert len(rows) >= 1

    promote_version("demo-practice", "v1", writer)
    hits = writer.search(
        practice_id="demo-practice", query_embedding=embedder.embed(["anything"])[0], top_k=10
    )
    assert len(hits) == len(rows)  # everything written is active and searchable after the promote


def test_demo_faq_stays_within_product_scope():
    """
    A content guardrail, not a code one: the approved FAQ must never
    promise to verify insurance coverage (out of the product's scope) or
    to take payments over the phone (also out of scope) — if someone
    edits v1.md and crosses that line by accident, this test must fail.
    """
    text = " ".join(
        _DEMO_FAQ_PATH.read_text(encoding="utf-8").lower().split()
    )  # normalize line breaks

    insurance_section = text.split("insurance we accept")[1].split("## services")[0]
    assert "not able to confirm" in insurance_section or "cannot verify" in insurance_section

    payment_section = text.split("## payment")[1].split("## if you have a dental emergency")[0]
    assert "not able to take a payment over the phone" in payment_section

    assert "card number" not in text


# --- Content discovery (scripts/ingest_demo_content.py) ---


def _make_content_tree(root, files):
    for rel in files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("content", encoding="utf-8")


def test_discover_picks_latest_version_per_practice_with_natural_sort(tmp_path):
    """The latest version is chosen by number, not alphabetically."""
    _make_content_tree(tmp_path, ["a/v1.md", "a/v2.md", "a/v10.md", "b/v1.md"])
    docs = discover_documents(root=tmp_path)
    assert set(docs) == {("a", "v10"), ("b", "v1")}


def test_discover_ignores_non_version_files(tmp_path):
    """Files that are not versions are ignored."""
    _make_content_tree(tmp_path, ["a/v1.md", "a/notes.md", "a/v2-draft.md", "a/v3.txt"])
    assert set(discover_documents(root=tmp_path)) == {("a", "v1")}


def test_discover_filters_by_practice_and_version(tmp_path):
    """The search can be limited to one practice and version."""
    _make_content_tree(tmp_path, ["a/v1.md", "a/v2.md", "b/v1.md"])
    assert set(discover_documents(root=tmp_path, practice="a", version="v1")) == {("a", "v1")}
    assert set(discover_documents(root=tmp_path, version="v1")) == {("a", "v1"), ("b", "v1")}
    assert discover_documents(root=tmp_path, practice="a", version="v9") == {}


def test_discover_finds_the_real_demo_content():
    """The repository's own demo content is found."""
    assert ("demo-practice", "v1") in discover_documents()
