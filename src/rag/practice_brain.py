"""
Phase 4 — Practice Brain pipeline: ingestion, version promotion, and
vector search.

Same Fake/Real pattern as the rest of src/guards/ and
src/rag/embedder.py: `PracticeBrainWriter` is the interface;
`InMemoryPracticeBrainWriter` (no network, used in tests and local runs)
implements it here. On GCP it is Vertex AI Search
(`VertexSearchKnowledgeBase`,
front_desk_agent/utils/providers/gcp_adapter.py), which replaced
BigQuery Vector Search. Answers read either one through `KnowledgeBase`.

Versioning (from the blueprint): every chunk is written with
`practice_id` + `version_id` and `is_active=False`. `promote_version()`
activates the new version and deactivates the others for the same
practice_id in a single operation — rollback is simply promoting the
previous version again, never deleting rows.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

from src.rag.chunker import chunk_text
from src.rag.embedder import Embedder

logger = logging.getLogger("healthcare_ai_front_desk.rag")


@dataclass(frozen=True)
class PracticeBrainRow:
    """One chunk of one version, ready to store."""

    chunk_id: str
    practice_id: str
    version_id: str
    is_active: bool
    source_uri: str
    chunk_text: str
    chunk_index: int
    token_count: int
    embedding: list[float]
    embedding_model: str
    created_at: str


@dataclass(frozen=True)
class SearchHit:
    """One chunk that matched a question."""

    chunk_id: str
    chunk_text: str
    source_uri: str
    distance: float


class PracticeBrainWriter(Protocol):
    """Stores versions and says which one is live."""

    def write_rows(self, rows: list[PracticeBrainRow]) -> None:
        """Store a version's chunks, not live yet."""
        ...

    def set_active_version(self, practice_id: str, version_id: str) -> None:
        """Make one version the only live one."""
        ...

    def version_states(self) -> dict[tuple[str, str], bool]:
        """Return which stored versions are live."""
        ...


class KnowledgeBase(Protocol):
    """Search over the ACTIVE approved content of one practice."""

    def retrieve(self, practice_id: str, query_text: str, top_k: int) -> list[SearchHit]:
        """The best matching passages, best first; empty if none."""
        ...


def _cosine_distance(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 1.0
    return 1.0 - (dot / (norm_a * norm_b))


@dataclass
class InMemoryPracticeBrainWriter:
    """Keeps rows in an in-process dictionary — lost on restart, and not
    shared across Cloud Run instances. Only for tests and this phase's
    local runs; never for production."""

    _rows: list[PracticeBrainRow] = field(default_factory=list)

    def write_rows(self, rows: list[PracticeBrainRow]) -> None:
        """Add the chunks to memory."""
        self._rows.extend(rows)

    def set_active_version(self, practice_id: str, version_id: str) -> None:
        """Make one version the only live one."""
        updated = []
        for row in self._rows:
            if row.practice_id == practice_id:
                row = PracticeBrainRow(**{
                    **row.__dict__,
                    "is_active": row.version_id == version_id,
                })
            updated.append(row)
        self._rows = updated

    def search(
        self, practice_id: str, query_embedding: list[float], top_k: int
    ) -> list[SearchHit]:
        """Return the live chunks closest to the vector."""
        candidates = [r for r in self._rows if r.practice_id == practice_id and r.is_active]
        scored = sorted(
            (
                SearchHit(
                    chunk_id=r.chunk_id,
                    chunk_text=r.chunk_text,
                    source_uri=r.source_uri,
                    distance=_cosine_distance(query_embedding, r.embedding),
                )
                for r in candidates
            ),
            key=lambda hit: hit.distance,
        )
        return scored[:top_k]

    def version_states(self) -> dict[tuple[str, str], bool]:
        """{(practice_id, version_id): is_active} for every ingested
        version."""
        states: dict[tuple[str, str], bool] = {}
        for r in self._rows:
            key = (r.practice_id, r.version_id)
            states[key] = states.get(key, False) or r.is_active
        return states


class EmbeddingKnowledgeBase:
    """KnowledgeBase over a store that is searched by vector: embeds the
    question first."""

    def __init__(self, embedder: Embedder, store: InMemoryPracticeBrainWriter) -> None:
        self._embedder = embedder
        self._store = store

    def retrieve(self, practice_id: str, query_text: str, top_k: int) -> list[SearchHit]:
        """Embed the question and search with it."""
        [query_embedding] = self._embedder.embed([query_text])
        return self._store.search(practice_id, query_embedding, top_k)


def as_knowledge_base(embedder: Embedder, writer) -> KnowledgeBase:
    """The store itself when it searches by text, otherwise with
    `embedder`."""
    return writer if hasattr(writer, "retrieve") else EmbeddingKnowledgeBase(embedder, writer)


def ingest_document(
    *,
    practice_id: str,
    version_id: str,
    source_uri: str,
    document_text: str,
    embedder: Embedder,
    writer: PracticeBrainWriter,
    embedding_model: str = "text-embedding-005",
) -> list[PracticeBrainRow]:
    """Chunking → embeddings → write, with is_active=False (promotion is
    a separate, explicit step — see `promote_version`)."""
    chunks = chunk_text(document_text)
    if not chunks:
        return []

    if getattr(writer, "needs_embeddings", True):
        vectors = embedder.embed([c.text for c in chunks])
    else:
        vectors, embedding_model = [[] for _ in chunks], "managed"
    now = datetime.now(timezone.utc).isoformat()
    rows = [
        PracticeBrainRow(
            chunk_id=str(uuid.uuid4()),
            practice_id=practice_id,
            version_id=version_id,
            is_active=False,
            source_uri=source_uri,
            chunk_text=chunk.text,
            chunk_index=chunk.chunk_index,
            token_count=chunk.token_count,
            embedding=vector,
            embedding_model=embedding_model,
            created_at=now,
        )
        for chunk, vector in zip(chunks, vectors)
    ]
    writer.write_rows(rows)
    logger.info(
        "Ingested %d chunks for practice_id=%s version_id=%s", len(rows), practice_id, version_id
    )
    return rows


def promote_version(practice_id: str, version_id: str, writer: PracticeBrainWriter) -> None:
    """Activates `version_id` and deactivates every other version of the
    same `practice_id`. Rollback is calling this again with the previous
    version — a row is never deleted."""
    writer.set_active_version(practice_id, version_id)
