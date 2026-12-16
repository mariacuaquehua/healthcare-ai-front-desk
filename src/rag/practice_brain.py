"""
Phase 4 — Practice Brain pipeline: ingestion, version promotion, and vector
search.

Same Fake/Real pattern as the rest of src/guards/ and src/rag/embedder.py:
`PracticeBrainWriter` is the interface; `InMemoryPracticeBrainWriter` (no
network, used in tests and in the validation endpoint) and
`BigQueryPracticeBrainWriter` (real, against the `practice_brain_embeddings`
table in infra/bigquery.tf) implement it.

Versioning (from the blueprint): every chunk is written with `practice_id` +
`version_id` and `is_active=False`. `promote_version()` activates the new
version and deactivates the others for the same practice_id in a single
operation — rollback is simply promoting the previous version again, never
deleting rows.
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
    chunk_id: str
    chunk_text: str
    source_uri: str
    distance: float


class PracticeBrainWriter(Protocol):
    def write_rows(self, rows: list[PracticeBrainRow]) -> None: ...
    def set_active_version(self, practice_id: str, version_id: str) -> None: ...
    def search(self, practice_id: str, query_embedding: list[float], top_k: int) -> list[SearchHit]: ...
    def version_states(self) -> dict[tuple[str, str], bool]: ...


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
    validation endpoint; never for production (see
    BigQueryPracticeBrainWriter)."""

    _rows: list[PracticeBrainRow] = field(default_factory=list)

    def write_rows(self, rows: list[PracticeBrainRow]) -> None:
        self._rows.extend(rows)

    def set_active_version(self, practice_id: str, version_id: str) -> None:
        updated = []
        for row in self._rows:
            if row.practice_id == practice_id:
                row = PracticeBrainRow(**{**row.__dict__, "is_active": row.version_id == version_id})
            updated.append(row)
        self._rows = updated

    def search(self, practice_id: str, query_embedding: list[float], top_k: int) -> list[SearchHit]:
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
        """{(practice_id, version_id): is_active} for every ingested version."""
        states: dict[tuple[str, str], bool] = {}
        for r in self._rows:
            key = (r.practice_id, r.version_id)
            states[key] = states.get(key, False) or r.is_active
        return states


class BigQueryPracticeBrainWriter:
    """Writes to / queries the real `practice_brain_embeddings` table
    (infra/bigquery.tf). Uses `VECTOR_SEARCH` with a `practice_id` +
    `is_active` pre-filter in a BigQuery subquery — see
    `build_vector_search_sql()` for the generated SQL."""

    def __init__(self, project_id: str, dataset: str) -> None:
        from google.cloud import bigquery  # deferred import: not required if this class is unused

        self._client = bigquery.Client(project=project_id)
        self._table_fqn = f"{project_id}.{dataset}.practice_brain_embeddings"

    def write_rows(self, rows: list[PracticeBrainRow]) -> None:
        """Writes with a load job, NOT with streaming (insert_rows_json).

        Rows inserted by streaming sit in the streaming buffer for ~30-90
        min, and BigQuery rejects any UPDATE that touches them — which broke
        promote_version() right after every ingestion ("would affect rows in
        the streaming buffer"). A load job writes straight to the table's
        storage, so set_active_version() works immediately. Bonus: load jobs
        have no ingestion cost; streaming does.
        """
        from google.cloud import bigquery

        payload = [row.__dict__ for row in rows]
        table = self._client.get_table(self._table_fqn)  # real schema from infra/bigquery.tf, no autodetect
        job_config = bigquery.LoadJobConfig(
            schema=table.schema,
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        )
        job = self._client.load_table_from_json(payload, self._table_fqn, job_config=job_config)
        job.result()  # raises an exception with the details if the load job fails

    def set_active_version(self, practice_id: str, version_id: str) -> None:
        query = f"""
        UPDATE `{self._table_fqn}`
        SET is_active = (version_id = @version_id)
        WHERE practice_id = @practice_id
        """
        from google.cloud import bigquery

        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("version_id", "STRING", version_id),
                bigquery.ScalarQueryParameter("practice_id", "STRING", practice_id),
            ]
        )
        self._client.query(query, job_config=job_config).result()

    def search(self, practice_id: str, query_embedding: list[float], top_k: int) -> list[SearchHit]:
        from google.cloud import bigquery

        sql = build_vector_search_sql(self._table_fqn)
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("practice_id", "STRING", practice_id),
                bigquery.ArrayQueryParameter("query_embedding", "FLOAT64", query_embedding),
                bigquery.ScalarQueryParameter("top_k", "INT64", top_k),
            ]
        )
        rows = self._client.query(sql, job_config=job_config).result()
        return [
            SearchHit(chunk_id=r.chunk_id, chunk_text=r.chunk_text, source_uri=r.source_uri, distance=r.distance)
            for r in rows
        ]

    def version_states(self) -> dict[tuple[str, str], bool]:
        """{(practice_id, version_id): is_active} for every version already
        written — the ingest job's guard against appending a version twice,
        and how it knows what is live. Scans three small columns, not the
        embeddings."""
        rows = self._client.query(
            f"SELECT practice_id, version_id, LOGICAL_OR(is_active) AS is_active "
            f"FROM `{self._table_fqn}` GROUP BY practice_id, version_id"
        ).result()
        return {(r.practice_id, r.version_id): bool(r.is_active) for r in rows}


def build_vector_search_sql(table_fqn: str) -> str:
    """VECTOR_SEARCH SQL with a pre-filter (practice_id + is_active) on the
    base table, so it never compares against deactivated versions or other
    practices. Without a `CREATE VECTOR INDEX` (see `vector_index_ddl()`),
    BigQuery does brute force — acceptable at portfolio volume; the index is
    only worth it with a much larger document catalog."""
    return f"""
    SELECT base.chunk_id, base.chunk_text, base.source_uri, distance
    FROM VECTOR_SEARCH(
        (SELECT * FROM `{table_fqn}` WHERE practice_id = @practice_id AND is_active = TRUE),
        'embedding',
        (SELECT @query_embedding AS embedding),
        top_k => @top_k,
        distance_type => 'COSINE'
    )
    ORDER BY distance ASC
    """


def vector_index_ddl(table_fqn: str, index_name: str = "practice_brain_embedding_idx") -> str:
    """DDL pending from infra/README.md: run through the Python SDK (not
    Terraform, which does not support CREATE VECTOR INDEX), and only worth it
    once the table has a real volume of rows."""
    return f"""
    CREATE OR REPLACE VECTOR INDEX {index_name}
    ON `{table_fqn}`(embedding)
    OPTIONS(distance_type='COSINE', index_type='IVF')
    """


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
    """Chunking → embeddings → write, with is_active=False (promotion is a
    separate, explicit step — see `promote_version`)."""
    chunks = chunk_text(document_text)
    if not chunks:
        return []

    vectors = embedder.embed([c.text for c in chunks])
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
    logger.info("Ingested %d chunks for practice_id=%s version_id=%s", len(rows), practice_id, version_id)
    return rows


def promote_version(practice_id: str, version_id: str, writer: PracticeBrainWriter) -> None:
    """Activates `version_id` and deactivates every other version of the same
    `practice_id`. Rollback is calling this again with the previous version —
    a row is never deleted."""
    writer.set_active_version(practice_id, version_id)


_demo_writer = InMemoryPracticeBrainWriter()


def get_writer(settings) -> PracticeBrainWriter:
    """Factory: real only if a project_id is configured; in every other case,
    an InMemoryPracticeBrainWriter SHARED at module level — so the validation
    endpoint can ingest in one call and search in the next, within the same
    process. (Unlike get_redactor() and get_guard(), which need no state
    between calls, this factory must keep it for the demo to make sense.)"""
    if settings.is_configured_for_gcp:
        return BigQueryPracticeBrainWriter(project_id=settings.gcp_project_id, dataset=settings.bq_dataset)
    return _demo_writer
