"""
Approved Practice Brain content — where ingestion reads documents from
(Blueprint Layer 2, ADR-034).

The approval flow lives in Cloud Storage (infra/storage.tf):

    staging/<practice_id>/v<N>.md   uploaded by the practice / author
    approved/<practice_id>/v<N>.md  copied here by a human approver
    -> weekly ingest job             reads ONLY approved/, chunks, embeds and
       (src/rag/ingest_job.py)       writes a version (inactive until
                                     /rag/promote)

Who can read what is enforced by IAM (infra/iam.tf, ADR-035): the ingest
job's service account reads the bucket; the app's service account — the one
answering calls — has no Cloud Storage access at all. Locally,
/rag/ingest-approved reads the repository's content/approved/ instead.

Two sources behind one interface, the usual Fake/Real pattern:
- LocalContentSource: the repository's content/approved/ tree (local dev,
  tests, CI) — the same layout as the bucket's approved/ prefix.
- GCSContentSource: the practice_brain bucket's approved/ prefix.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

APPROVED_PREFIX = "approved/"
_REPO_CONTENT_ROOT = Path(__file__).resolve().parent.parent.parent / "content" / "approved"

# Strict names: these become object paths, so no "..", slashes or spaces.
_PRACTICE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_VERSION_ID = re.compile(r"^v\d+$")


class InvalidContentReference(ValueError):
    pass


class ContentNotFound(LookupError):
    pass


def validate_reference(practice_id: str, version_id: str) -> None:
    if not _PRACTICE_ID.match(practice_id or ""):
        raise InvalidContentReference(f"invalid practice_id: {practice_id!r}")
    if not _VERSION_ID.match(version_id or ""):
        raise InvalidContentReference(f"invalid version_id: {version_id!r} (expected v<N>)")


def select_versions(
    relative_names: Iterable[str], practice: str | None = None, version: str | None = None
) -> dict[tuple[str, str], str]:
    """From names like '<practice_id>/v<N>.md', pick what to ingest:
    {(practice_id, version_id): name}. Without `version`, only the LATEST
    version per practice (natural order, v10 > v9); with it, exactly that
    version. Names that are not '<practice>/v<N>.md' — drafts, notes,
    placeholders such as '.keep' — are ignored."""
    by_practice: dict[str, dict[str, str]] = {}
    for name in relative_names:
        parts = name.split("/")
        if len(parts) != 2 or not parts[1].endswith(".md"):
            continue
        practice_id, version_id = parts[0], parts[1][: -len(".md")]
        if not (_PRACTICE_ID.match(practice_id) and _VERSION_ID.match(version_id)):
            continue
        if practice and practice_id != practice:
            continue
        by_practice.setdefault(practice_id, {})[version_id] = name

    selected: dict[tuple[str, str], str] = {}
    for practice_id in sorted(by_practice):
        versions = by_practice[practice_id]
        if version:
            if version in versions:
                selected[(practice_id, version)] = versions[version]
        else:
            latest = max(versions, key=lambda v: int(v[1:]))
            selected[(practice_id, latest)] = versions[latest]
    return selected


@dataclass(frozen=True)
class ApprovedDocument:
    practice_id: str
    version_id: str
    text: str
    source_uri: str


class ApprovedContentSource(Protocol):
    def read(self, practice_id: str, version_id: str) -> ApprovedDocument: ...


class LocalContentSource:
    """The repository's content/approved/ tree (same layout as approved/ in
    the bucket). Default whenever no bucket is configured."""

    def __init__(self, root: Path = _REPO_CONTENT_ROOT) -> None:
        self._root = root

    def list_names(self) -> list[str]:
        if not self._root.is_dir():
            return []
        return [str(p.relative_to(self._root)) for p in self._root.glob("*/*.md")]

    def read(self, practice_id: str, version_id: str) -> ApprovedDocument:
        validate_reference(practice_id, version_id)
        path = self._root / practice_id / f"{version_id}.md"
        if not path.is_file():
            raise ContentNotFound(f"content/approved/{practice_id}/{version_id}.md")
        return ApprovedDocument(
            practice_id, version_id, path.read_text(encoding="utf-8"), f"content/approved/{practice_id}/{version_id}.md"
        )


class GCSContentSource:
    """Real: the practice_brain bucket, approved/ prefix only. Used by the
    ingest job (and the ingest script's --source gcs listing)."""

    def __init__(self, bucket_name: str, client=None) -> None:
        if client is None:
            from google.cloud import storage  # deferred import, same pattern as the other Real backends

            client = storage.Client()
        self._client = client
        self._bucket_name = bucket_name

    def object_name(self, practice_id: str, version_id: str) -> str:
        return f"{APPROVED_PREFIX}{practice_id}/{version_id}.md"

    def list_names(self) -> list[str]:
        """Names under approved/, relative to it (needs storage.objects.list)."""
        return [
            blob.name[len(APPROVED_PREFIX):]
            for blob in self._client.list_blobs(self._bucket_name, prefix=APPROVED_PREFIX)
        ]

    def read(self, practice_id: str, version_id: str) -> ApprovedDocument:
        validate_reference(practice_id, version_id)
        name = self.object_name(practice_id, version_id)
        blob = self._client.bucket(self._bucket_name).blob(name)
        try:
            text = blob.download_as_text(encoding="utf-8")
        except Exception as exc:  # google.api_core NotFound, without importing it here
            if type(exc).__name__ == "NotFound":
                raise ContentNotFound(f"gs://{self._bucket_name}/{name}") from exc
            raise
        return ApprovedDocument(practice_id, version_id, text, f"gs://{self._bucket_name}/{name}")


def get_content_source(settings) -> ApprovedContentSource:
    """GCS when GCP and the bucket are configured (the ingest job gets
    GCS_PRACTICE_BRAIN_BUCKET from infra/ingest_job.tf); the repository's
    content/approved/ otherwise."""
    if settings.is_configured_for_gcp and settings.gcs_practice_brain_bucket:
        return GCSContentSource(settings.gcs_practice_brain_bucket)
    return LocalContentSource()
