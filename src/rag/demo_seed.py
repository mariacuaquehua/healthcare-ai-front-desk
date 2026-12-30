"""
Local demo: load the repository's approved content into the in-memory
Practice Brain at startup, so `docker run` (or `uvicorn`) on anyone's
machine answers practice questions right away, with no GCP and no manual
ingest step (README, "Try it locally").

Only with SEED_DEMO_CONTENT=true and never on GCP: there the weekly
ingest job is the only path into the real Practice Brain (ADR-035), and
the app has no access to the bucket.
"""

from __future__ import annotations

import logging

from src.rag.content_source import LocalContentSource, select_versions
from src.rag.embedder import Embedder
from src.rag.practice_brain import PracticeBrainWriter, ingest_document, promote_version

logger = logging.getLogger("healthcare_ai_front_desk.demo_seed")


def seed_demo_content(
    embedder: Embedder, writer: PracticeBrainWriter, source: LocalContentSource | None = None
) -> list[tuple[str, str]]:
    """Ingests and activates the latest approved version of every
    practice in content/approved/. Returns the (practice_id, version_id)
    seeded."""
    source = source or LocalContentSource()
    seeded = []
    for practice_id, version_id in select_versions(source.list_names()):
        document = source.read(practice_id, version_id)
        ingest_document(
            practice_id=practice_id,
            version_id=version_id,
            source_uri=document.source_uri,
            document_text=document.text,
            embedder=embedder,
            writer=writer,
        )
        promote_version(practice_id, version_id, writer)
        seeded.append((practice_id, version_id))
    logger.info(
        "demo content seeded",
        extra={"fields": {"event": "demo_content_seeded", "versions": len(seeded)}},
    )
    return seeded
