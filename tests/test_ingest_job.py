"""ADR-035: the weekly ingest-and-publish job — what it ingests and
promotes, what it skips, and its safety rails (no duplicates, no empty
publication, per-run cap, recovery of a failed promotion, rollback)."""

from src.rag.content_source import GCSContentSource
from src.rag.embedder import FakeEmbedder
from src.rag.ingest_job import run_ingest_job
from src.rag.practice_brain import InMemoryPracticeBrainWriter, ingest_document, promote_version
from tests.test_content_source import FakeStorageClient

_DOC = "# Hours\nWe open at 8am Monday to Friday.\n\n# Parking\nFree parking behind the building."


class _CountingEmbedder(FakeEmbedder):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        return super().embed(texts)


def _source(objects: dict[str, str]) -> GCSContentSource:
    return GCSContentSource("pb-bucket", client=FakeStorageClient(objects))


def _live(writer) -> dict[str, str]:
    return {p: v for (p, v), active in writer.version_states().items() if active}


def test_ingests_and_promotes_the_latest_approved_version_and_never_reads_staging():
    """The job publishes the latest approved version, never a draft."""
    objects = {
        "approved/.keep": "placeholder",
        "approved/acme/v1.md": _DOC,
        "approved/acme/v2.md": _DOC + "\n\n# Fees\nNo cancellation fee.",
        "staging/acme/v3.md": "UNAPPROVED",
        "approved/zen/v1.md": _DOC,
    }
    source = _source(objects)
    writer = InMemoryPracticeBrainWriter()

    report = run_ingest_job(source, writer, FakeEmbedder())

    assert report.ok
    assert report.promoted == [("acme", "v2"), ("zen", "v1")]
    assert _live(writer) == {"acme": "v2", "zen": "v1"}
    assert all(row.source_uri.startswith("gs://pb-bucket/approved/") for row in writer._rows)
    assert not any("staging/" in name for name in source._client.reads)


def test_new_version_replaces_the_live_one():
    """A newer approved version takes the place of the live one."""
    writer = InMemoryPracticeBrainWriter()
    run_ingest_job(_source({"approved/acme/v1.md": _DOC}), writer, FakeEmbedder())
    run_ingest_job(
        _source({"approved/acme/v1.md": _DOC, "approved/acme/v2.md": _DOC}), writer, FakeEmbedder()
    )
    assert _live(writer) == {"acme": "v2"}


def test_idle_run_costs_no_embeddings_and_changes_nothing():
    """With nothing new, the job makes no embeddings and no changes."""
    source = _source({"approved/acme/v1.md": _DOC})
    writer = InMemoryPracticeBrainWriter()
    run_ingest_job(source, writer, FakeEmbedder())
    rows_after_first = len(writer._rows)

    embedder = _CountingEmbedder()
    report = run_ingest_job(source, writer, embedder)

    assert report.ingested == [] and report.promoted == []
    assert report.skipped == [("acme", "v1", "already_live")]
    assert embedder.calls == 0
    assert len(writer._rows) == rows_after_first  # no duplicate chunks


def test_ingested_but_unpublished_version_is_promoted_without_reingesting():
    """Recovers a run where ingestion succeeded and the promotion
    failed."""
    writer = InMemoryPracticeBrainWriter()
    ingest_document(
        practice_id="acme",
        version_id="v1",
        source_uri="x",
        document_text=_DOC,
        embedder=FakeEmbedder(),
        writer=writer,
    )  # inactive
    embedder = _CountingEmbedder()

    report = run_ingest_job(_source({"approved/acme/v1.md": _DOC}), writer, embedder)

    assert report.promoted == [("acme", "v1")] and report.ingested == []
    assert embedder.calls == 0
    assert _live(writer) == {"acme": "v1"}


def test_empty_approved_document_is_never_published():
    """An empty document is never made live."""
    writer = InMemoryPracticeBrainWriter()
    run_ingest_job(_source({"approved/acme/v1.md": _DOC}), writer, FakeEmbedder())

    report = run_ingest_job(
        _source({"approved/acme/v1.md": _DOC, "approved/acme/v2.md": "   "}),
        writer,
        FakeEmbedder(),
    )

    assert report.failed == [("acme", "v2", "ValueError")]
    assert not report.ok
    assert _live(writer) == {"acme": "v1"}  # callers keep the previous answers


def test_rollback_holds_once_the_bad_version_leaves_approved():
    """A rollback stays once the bad version is out of approved/."""
    writer = InMemoryPracticeBrainWriter()
    run_ingest_job(
        _source({"approved/acme/v1.md": _DOC}), writer, FakeEmbedder()
    )  # week 1: v1 live
    run_ingest_job(
        _source({"approved/acme/v1.md": _DOC, "approved/acme/v2.md": _DOC}), writer, FakeEmbedder()
    )
    assert _live(writer) == {"acme": "v2"}  # week 2: v2 live — and it turns out to be wrong
    # Rollback: remove v2 from approved/, then promote v1 by hand.
    promote_version("acme", "v1", writer)

    report = run_ingest_job(_source({"approved/acme/v1.md": _DOC}), writer, FakeEmbedder())

    assert report.promoted == []
    assert _live(writer) == {"acme": "v1"}


def test_per_run_cap_limits_embeddings_spend():
    """One run ingests up to its cap and reports the rest as skipped."""
    objects = {f"approved/practice-{i}/v1.md": _DOC for i in range(5)}
    embedder = _CountingEmbedder()
    report = run_ingest_job(
        _source(objects), InMemoryPracticeBrainWriter(), embedder, max_versions=2
    )

    assert len(report.ingested) == 2 and len(report.promoted) == 2
    assert embedder.calls == 2
    assert [why for _, _, why in report.skipped] == ["max_versions_per_run_reached"] * 3


def test_one_failing_document_does_not_stop_the_others():
    """One document failing does not stop the rest of the run."""

    class _FlakySource:
        def __init__(self, inner):
            self._inner = inner

        def list_names(self):
            return self._inner.list_names()

        def read(self, practice_id, version_id):
            if practice_id == "broken":
                raise RuntimeError("download failed")
            return self._inner.read(practice_id, version_id)

    writer = InMemoryPracticeBrainWriter()
    source = _FlakySource(_source({"approved/broken/v1.md": _DOC, "approved/fine/v1.md": _DOC}))
    report = run_ingest_job(source, writer, FakeEmbedder())

    assert report.failed == [("broken", "v1", "RuntimeError")]
    assert _live(writer) == {"fine": "v1"}
    assert not report.ok
