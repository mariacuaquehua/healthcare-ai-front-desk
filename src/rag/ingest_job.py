"""
Weekly Practice Brain ingest-and-publish job (ADR-035).

Runs as a Cloud Run Job under the `ingestion_pipeline` service account,
started by Cloud Scheduler every Monday at 06:00 America/Los_Angeles
(infra/modules/gcp/ingest_job.tf), or on demand:

    gcloud run jobs execute <app>-ingest-<env> --region <region>

approved/ in the bucket is the source of truth for what is LIVE: copying
a document there is the approval AND the decision to publish it on the
next run. For the latest approved version of each practice, one run:

- not ingested yet (and newer than anything ingested) -> ingest it, then
  PROMOTE it (it becomes the version callers get answers from);
- ingested but not active, and still the newest ingested -> promote only
  (recovers a run where ingestion succeeded but the promotion failed);
- already active -> nothing (an idle run is one bucket listing and one
  small BigQuery query: no embeddings, no duplicate chunks);
- older than a version already ingested -> nothing.

Safety rails:
- A document that yields ZERO chunks is never promoted — that would
  leave the practice with no approved answers. The run reports it as
  failed.
- At most `max_versions` NEW ingestions per run (embeddings spend cap).
  Promotions of already-ingested versions do not count.
- One failing practice does not stop the others; the run exits 1 so
  Cloud Run marks the execution failed.

Rollback: promoting an earlier version by hand (/rag/promote) is NOT
enough on its own — the next run would publish the newest approved
version again. Remove (or move) the bad version from approved/ first;
the job then sees an older approved version and leaves the hand-promoted
one alone.

Every decision is a structured log line (event=ingest_job_*).
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field

from front_desk_agent.config import get_writer
from src.app.config import get_settings
from src.observability.logging_context import configure_structured_logging
from src.rag.content_source import get_content_source, select_versions
from src.rag.embedder import get_embedder
from src.rag.practice_brain import ingest_document, promote_version

logger = logging.getLogger("healthcare_ai_front_desk.ingest_job")


@dataclass
class IngestJobReport:
    """What one run did with each approved version."""

    ingested: list[tuple[str, str, int]] = field(
        default_factory=list
    )  # (practice, version, chunks)
    promoted: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[tuple[str, str, str]] = field(default_factory=list)  # (practice, version, why)
    failed: list[tuple[str, str, str]] = field(default_factory=list)  # (practice, version, error)

    @property
    def ok(self) -> bool:
        """Whether no version failed."""
        return not self.failed


def _version_number(version_id: str) -> int:
    return int(version_id[1:]) if version_id[:1] == "v" and version_id[1:].isdigit() else -1


def _log(event: str, level: int = logging.INFO, **fields) -> None:
    logger.log(level, event, extra={"fields": {"event": event, **fields}})


def _process(
    practice_id, version_id, source, writer, embedder, states, newest, report, max_versions
) -> None:
    key = (practice_id, version_id)
    number = _version_number(version_id)

    if key in states:
        if states[key]:
            report.skipped.append((practice_id, version_id, "already_live"))
            return
        if number < newest.get(practice_id, -1):
            report.skipped.append((practice_id, version_id, "newer_version_already_ingested"))
            return
        # Ingested earlier but never published (e.g. the promotion
        # failed).
        promote_version(practice_id, version_id, writer)
        report.promoted.append(key)
        _log(
            "ingest_job_version_promoted",
            practice_id=practice_id,
            version_id=version_id,
            ingested_now=False,
        )
        return

    if number <= newest.get(practice_id, -1):
        report.skipped.append((practice_id, version_id, "newer_version_already_ingested"))
        return
    if len(report.ingested) >= max_versions:
        report.skipped.append((practice_id, version_id, "max_versions_per_run_reached"))
        return

    document = source.read(practice_id, version_id)
    rows = ingest_document(
        practice_id=practice_id,
        version_id=version_id,
        source_uri=document.source_uri,
        document_text=document.text,
        embedder=embedder,
        writer=writer,
    )
    report.ingested.append((practice_id, version_id, len(rows)))
    _log(
        "ingest_job_version_ingested",
        practice_id=practice_id,
        version_id=version_id,
        source_uri=document.source_uri,
        chunks_written=len(rows),
    )
    if not rows:
        raise ValueError("approved document produced no chunks; not promoting it")

    promote_version(practice_id, version_id, writer)
    report.promoted.append(key)
    _log(
        "ingest_job_version_promoted",
        practice_id=practice_id,
        version_id=version_id,
        ingested_now=True,
    )


def run_ingest_job(source, writer, embedder, max_versions: int = 10) -> IngestJobReport:
    """`source` must be able to list (GCSContentSource or
    LocalContentSource); `writer` must report version_states()."""
    report = IngestJobReport()
    candidates = select_versions(source.list_names())
    states = writer.version_states()
    newest: dict[str, int] = {}
    for practice_id, version_id in states:
        newest[practice_id] = max(newest.get(practice_id, -1), _version_number(version_id))

    for practice_id, version_id in sorted(candidates):
        skipped_before = len(report.skipped)
        try:
            _process(
                practice_id,
                version_id,
                source,
                writer,
                embedder,
                states,
                newest,
                report,
                max_versions,
            )
        except Exception as exc:  # noqa: BLE001 — one bad practice must not stop the others
            report.failed.append((practice_id, version_id, type(exc).__name__))
            _log(
                "ingest_job_version_failed",
                logging.WARNING,
                practice_id=practice_id,
                version_id=version_id,
                error_type=type(exc).__name__,
                error_message=str(exc)[:300],
            )
            continue
        if len(report.skipped) > skipped_before:
            _log(
                "ingest_job_version_skipped",
                practice_id=practice_id,
                version_id=version_id,
                reason=report.skipped[-1][2],
            )

    _log(
        "ingest_job_finished",
        candidates=len(candidates),
        ingested=len(report.ingested),
        promoted=len(report.promoted),
        skipped=len(report.skipped),
        failed=len(report.failed),
    )
    return report


def main() -> int:
    """Run the job; exit code 1 means a version failed."""
    configure_structured_logging(level=logging.INFO)
    settings = get_settings()
    report = run_ingest_job(
        source=get_content_source(settings),
        writer=get_writer(settings),
        embedder=get_embedder(settings),
        max_versions=settings.ingest_max_versions_per_run,
    )
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
