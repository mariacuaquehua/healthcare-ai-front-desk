"""
Phase 4 tests. They run entirely against `FakeEmbedder` and
`InMemoryPracticeBrainWriter` — no GCP credentials, network, or
google-genai / google-cloud-bigquery packages required (their imports
live inside the real classes' `__init__`, never at module level).
"""

from fastapi.testclient import TestClient

from front_desk_agent.config import get_writer
from src.app.config import get_settings
from src.app.main import app
from src.rag.chunker import chunk_text
from src.rag.embedder import EMBEDDING_DIM, FakeEmbedder
from src.rag.practice_brain import (
    InMemoryPracticeBrainWriter,
    ingest_document,
    promote_version,
)

client = TestClient(app)


def test_chunk_text_respects_overlap():
    """Consecutive chunks share the configured overlap."""
    text = " ".join(f"word{i}" for i in range(1000))
    chunks = chunk_text(text, chunk_size_tokens=512, overlap_tokens=50)
    assert len(chunks) >= 2
    # the end of the first chunk and the start of the second must
    # overlap
    first_tail = chunks[0].text.split()[-50:]
    second_head = chunks[1].text.split()[:50]
    assert first_tail == second_head


def test_chunk_text_empty_input_returns_no_chunks():
    """Empty text produces no chunks."""
    assert chunk_text("") == []


def test_fake_embedder_is_deterministic_and_right_dimension():
    """The offline embedder is repeatable and has the right size."""
    embedder = FakeEmbedder()
    v1 = embedder.embed(["hello world"])[0]
    v2 = embedder.embed(["hello world"])[0]
    assert v1 == v2
    assert len(v1) == EMBEDDING_DIM


def test_ingest_then_promote_then_query_roundtrip():
    """Content that is ingested and promoted can be searched."""
    writer = InMemoryPracticeBrainWriter()
    embedder = FakeEmbedder()

    rows = ingest_document(
        practice_id="practice-1",
        version_id="v1",
        source_uri="gs://bucket/approved/faq.txt",
        document_text="Our office is open Monday through Friday, 8am to 5pm.",
        embedder=embedder,
        writer=writer,
    )
    assert len(rows) > 0
    assert all(row.is_active is False for row in rows)

    # before promoting, there is no active version to search
    assert writer.search("practice-1", embedder.embed(["office hours"])[0], top_k=3) == []

    promote_version("practice-1", "v1", writer)
    hits = writer.search("practice-1", embedder.embed(["office hours"])[0], top_k=3)
    assert len(hits) > 0
    assert hits[0].source_uri == "gs://bucket/approved/faq.txt"


def test_get_writer_falls_back_to_in_memory_without_project_id(monkeypatch):
    """Without a GCP project, content is kept in memory."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    writer = get_writer(get_settings())
    assert isinstance(writer, InMemoryPracticeBrainWriter)


def test_ingest_query_promote_endpoints_roundtrip(monkeypatch):
    """The ingest, promote and query endpoints work together."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    ingest_response = client.post(
        "/rag/ingest",
        json={
            "practice_id": "practice-e2e",
            "version_id": "v1",
            "source_uri": "gs://bucket/approved/hours.txt",
            "document_text": "We accept Delta Dental and Cigna insurance plans.",
        },
    )
    assert ingest_response.status_code == 200
    assert ingest_response.json()["chunks_written"] == 1
    assert ingest_response.json()["embedder_backend"] == "FakeEmbedder"

    promote_response = client.post(
        "/rag/promote", json={"practice_id": "practice-e2e", "version_id": "v1"}
    )
    assert promote_response.status_code == 200

    query_response = client.post(
        "/rag/query",
        json={
            "practice_id": "practice-e2e",
            "query_text": "which insurance do you accept?",
            "top_k": 1,
        },
    )
    assert query_response.status_code == 200
    body = query_response.json()
    assert len(body["hits"]) == 1
    assert "Delta Dental" in body["hits"][0]["chunk_text"]
