"""
Ingests APPROVED Practice Brain content and promotes the version so it
becomes active — the same chunking -> embeddings -> versioned write
pipeline as Phase 4, fed only from approved content (ADR-034).

Where approved content lives (--source):

- local (default): the repository's
  content/approved/<practice_id>/v<N>.md.
- gcs: approved/<practice_id>/v<N>.md in the practice_brain bucket
  (--bucket, or GCS_PRACTICE_BRAIN_BUCKET), listed and read with YOUR
  credentials (gcloud auth application-default login). Useful with
  --dry-run to see what the ingest job will pick up.

On GCP this script does NOT ingest into the real Practice Brain: the
weekly ingest job does (ADR-035, src/rag/ingest_job.py), and the app
answers 409 on /rag/ingest-approved. The approval flow there (Blueprint
Layer 2):

    # author
    gcloud storage cp v2.md gs://BUCKET/staging/demo-practice/v2.md
    # approver
    gcloud storage cp gs://BUCKET/staging/demo-practice/v2.md \\
        gs://BUCKET/approved/demo-practice/v2.md
    # ingest and publish: Monday 06:00 America/Los_Angeles, or now
    gcloud run jobs execute <app>-ingest-<env> --region <region>

Two modes:

1. Standalone (default): reads the documents itself and writes them to
   its OWN ephemeral FakeEmbedder/InMemoryPracticeBrainWriter. The
   result is NOT visible to anything else (not to eval/run_evals.py, not
   to a running app). This mode is for ONE thing: confirming that the
   documents parse, chunk and write without errors.

2. --via-api BASE_URL (a LOCAL server): for each selected version, POSTs
   {practice_id, version_id} to /rag/ingest-approved and then
   /rag/promote. The server reads the document from the repository's
   content/approved/ — the script never sends document text.

The standalone mode deliberately uses
FakeEmbedder/InMemoryPracticeBrainWriter directly, NOT
get_embedder(settings)/get_writer(settings) — those factories live in
src/app/config.py, which imports pydantic-settings (same reason
eval/run_evals.py reads GCP_PROJECT_ID from os.environ).

Version selection: by default only the LATEST version of each practice
is ingested (natural order, v10 > v9). Files not named v<N>.md are
ignored, so drafts and placeholders never get ingested. Ingesting a
version that is already in the Practice Brain appends a second copy of
its chunks (chunk_id is a random UUID and the BigQuery load is
WRITE_APPEND), so never re-run the same version against a real backend;
approve a new version instead. Use --dry-run to see what would run.

Usage:
    python3 -m scripts.ingest_demo_content --dry-run
    python3 -m scripts.ingest_demo_content
    python3 -m scripts.ingest_demo_content --via-api http://localhost:8080
    python3 -m scripts.ingest_demo_content --dry-run \\
        --source gcs --bucket BUCKET
    python3 -m scripts.ingest_demo_content \\
        --via-api http://localhost:8080 --version v2 --no-promote
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

from src.rag.content_source import GCSContentSource, LocalContentSource, select_versions
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter, ingest_document, promote_version

_CONTENT_ROOT = Path(__file__).parent.parent / "content" / "approved"


def discover_documents(
    root: Path = _CONTENT_ROOT,
    practice: str | None = None,
    version: str | None = None,
) -> dict[tuple[str, str], str]:
    """Selects versions from a local content/approved/ tree:
    {(practice_id, version_id): '<practice_id>/v<N>.md'}. Without
    `version`, the latest per practice; with it, exactly that
    version."""
    return select_versions(
        LocalContentSource(root).list_names(), practice=practice, version=version
    )


def _run_standalone(source, documents: dict[tuple[str, str], str], promote: bool) -> None:
    embedder = FakeEmbedder()
    writer = InMemoryPracticeBrainWriter()

    for practice_id, version_id in documents:
        document = source.read(practice_id, version_id)
        rows = ingest_document(
            practice_id=practice_id,
            version_id=version_id,
            source_uri=document.source_uri,
            document_text=document.text,
            embedder=embedder,
            writer=writer,
        )
        if promote:
            promote_version(practice_id, version_id, writer)
        status = "written and promoted" if promote else "written (NOT promoted)"
        print(
            f"[{practice_id}:{version_id}] {len(rows)} chunks {status} from {document.source_uri}"
        )

    # Smoke test: confirms that the pipeline writes and that SEARCH runs
    # without errors — NOT that the search is semantically correct.
    # FakeEmbedder is a deterministic hash with no real semantic meaning
    # (see its own docstring); these results may look irrelevant at
    # first glance, and that is expected, not a bug.
    print()
    print("--- Write/search check (smoke test, NOT a semantic quality test) ---")
    practice_id = next(iter(documents))[0]
    for query in ["what time do you close on friday", "do you take cigna", "cancellation fee"]:
        hits = writer.search(
            practice_id=practice_id, query_embedding=embedder.embed([query])[0], top_k=1
        )
        top = hits[0] if hits else None
        snippet = top.chunk_text[:90].replace("\n", " ") + "..." if top else "(no results)"
        print(f"  '{query}' -> {snippet}")


def _run_via_api(base_url: str, documents: dict[tuple[str, str], str], promote: bool) -> None:
    with httpx.Client(base_url=base_url, timeout=60.0) as client:
        for practice_id, version_id in documents:
            ingest_response = client.post(
                "/rag/ingest-approved", json={"practice_id": practice_id, "version_id": version_id}
            )
            ingest_response.raise_for_status()
            print(
                f"[{practice_id}:{version_id}] /rag/ingest-approved -> "
                f"{json.dumps(ingest_response.json())}"
            )

            if not promote:
                print(
                    f"[{practice_id}:{version_id}] not promoted (--no-promote); "
                    f"the active version is unchanged"
                )
                continue
            promote_response = client.post(
                "/rag/promote", json={"practice_id": practice_id, "version_id": version_id}
            )
            promote_response.raise_for_status()
            print(
                f"[{practice_id}:{version_id}] /rag/promote -> "
                f"{json.dumps(promote_response.json())}"
            )


def main() -> int:
    """Parse the options, then list, check or ingest the content."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--source",
        choices=["local", "gcs"],
        default="local",
        help=(
            "Where approved content lives: the repository (local) or the bucket's "
            "approved/ prefix (gcs)."
        ),
    )
    parser.add_argument(
        "--bucket",
        default=os.environ.get("GCS_PRACTICE_BRAIN_BUCKET"),
        help="practice_brain bucket name for --source gcs (default: $GCS_PRACTICE_BRAIN_BUCKET).",
    )
    parser.add_argument(
        "--via-api",
        metavar="BASE_URL",
        default=None,
        help="Ask a running server to ingest (/rag/ingest-approved) and promote each version, "
        "instead of an ephemeral in-memory writer. Requires httpx and a running server.",
    )
    parser.add_argument(
        "--practice", default=None, help="Only this practice_id (default: all practices)."
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Ingest exactly this version, e.g. v2 (default: latest per practice).",
    )
    parser.add_argument(
        "--no-promote",
        action="store_true",
        help="Ingest without activating the version (stage it for review).",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="List what would be ingested and exit."
    )
    args = parser.parse_args()

    if args.source == "gcs":
        if not args.bucket:
            print("--source gcs needs --bucket or GCS_PRACTICE_BRAIN_BUCKET", file=sys.stderr)
            return 2
        source = GCSContentSource(args.bucket)
        where = f"gs://{args.bucket}/approved/"
    else:
        source = LocalContentSource(_CONTENT_ROOT)
        where = str(_CONTENT_ROOT)

    documents = select_versions(source.list_names(), practice=args.practice, version=args.version)
    if not documents:
        print(f"No matching <practice_id>/v<N>.md under {where}", file=sys.stderr)
        return 1

    action = "ingest" + ("" if args.no_promote else " + promote")
    for (practice_id, version_id), name in documents.items():
        print(f"{action}: {practice_id} {version_id} <- {where.rstrip('/')}/{name}")
    if args.dry_run:
        return 0
    print()

    if args.via_api:
        _run_via_api(args.via_api, documents, promote=not args.no_promote)
    else:
        _run_standalone(source, documents, promote=not args.no_promote)
    return 0


if __name__ == "__main__":
    sys.exit(main())
