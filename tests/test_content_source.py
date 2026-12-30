"""ADR-034: Practice Brain content is ingested only from approved/ —
locally from the repository, on GCP from the practice_brain bucket. GCS
is exercised with a fake client (no network, no google-cloud-storage
needed)."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.app.main as main_module
from eval.harness.infra_check import check_storage_access_scoped_to_approved
from src.app.config import Settings
from src.app.main import _content_source_dependency, app
from src.google_sdk import NotFound
from src.rag.content_source import (
    ContentNotFoundError,
    GCSContentSource,
    InvalidContentReferenceError,
    LocalContentSource,
    get_content_source,
    select_versions,
)

_IAM_TF = Path(__file__).parent.parent / "infra" / "modules" / "gcp" / "iam.tf"


# --- fake google-cloud-storage client ---------------------------------


class _Blob:
    def __init__(self, store, name):
        self._store, self.name = store, name

    def download_as_text(self, encoding="utf-8"):
        if self.name not in self._store.objects:
            raise NotFound(self.name)
        self._store.reads.append(self.name)
        return self._store.objects[self.name]


class _Bucket:
    def __init__(self, store):
        self._store = store

    def blob(self, name):
        return _Blob(self._store, name)


class FakeStorageClient:
    """In-memory Cloud Storage client that records what is read."""

    def __init__(self, objects: dict[str, str]):
        self.objects = objects
        self.reads: list[str] = []

    def bucket(self, name):
        """Return a bucket over the same objects."""
        return _Bucket(self)

    def list_blobs(self, bucket_name, prefix=""):
        """List the objects whose name starts with the prefix."""
        return [_Blob(self, n) for n in self.objects if n.startswith(prefix)]


_BUCKET_OBJECTS = {
    "staging/.keep": "placeholder",
    "approved/.keep": "placeholder",
    "staging/acme-dental/v3.md": "UNAPPROVED DRAFT",
    "approved/acme-dental/v1.md": "# Hours\nWe open at 8am.",
    "approved/acme-dental/v2.md": "# Hours\nWe open at 7am.",
    "approved/acme-dental/notes.md": "not a version",
}


# --- version selection ------------------------------------------------


def test_select_versions_picks_latest_and_ignores_non_versions():
    """The latest version is chosen; other file names are ignored."""
    names = ["a/v1.md", "a/v2.md", "a/v10.md", "a/notes.md", ".keep", "b/v1.md", "b/x/v9.md"]
    assert select_versions(names) == {("a", "v10"): "a/v10.md", ("b", "v1"): "b/v1.md"}
    assert select_versions(names, practice="a", version="v2") == {("a", "v2"): "a/v2.md"}


# --- GCS source -------------------------------------------------------


def test_gcs_source_reads_only_from_approved():
    """The bucket source reads nothing outside approved/."""
    client = FakeStorageClient(dict(_BUCKET_OBJECTS))
    source = GCSContentSource("pb-bucket", client=client)

    document = source.read("acme-dental", "v2")
    assert document.text.endswith("7am.")
    assert document.source_uri == "gs://pb-bucket/approved/acme-dental/v2.md"
    assert client.reads == ["approved/acme-dental/v2.md"]

    # v3 exists only in staging/: it is NOT approved, so it is not
    # found.
    with pytest.raises(ContentNotFoundError):
        source.read("acme-dental", "v3")


def test_gcs_listing_sees_approved_versions_only():
    """Drafts in staging/ do not appear in the version list."""
    source = GCSContentSource("pb-bucket", client=FakeStorageClient(dict(_BUCKET_OBJECTS)))
    assert select_versions(source.list_names()) == {("acme-dental", "v2"): "acme-dental/v2.md"}


@pytest.mark.parametrize(
    "practice_id, version_id",
    [
        ("../staging/acme-dental", "v3"),
        ("acme-dental", "../../staging/acme-dental/v3"),
        ("Acme Dental", "v1"),
        ("acme", "latest"),
    ],
)
def test_references_cannot_escape_approved(practice_id, version_id):
    """A crafted practice or version id cannot leave approved/."""
    source = GCSContentSource("pb-bucket", client=FakeStorageClient(dict(_BUCKET_OBJECTS)))
    with pytest.raises(InvalidContentReferenceError):
        source.read(practice_id, version_id)
    with pytest.raises(InvalidContentReferenceError):
        LocalContentSource().read(practice_id, version_id)


def test_factory_uses_gcs_only_with_gcp_and_bucket():
    """The bucket is used only if GCP and the bucket are configured."""
    assert isinstance(
        get_content_source(Settings(gcp_project_id="", gcs_practice_brain_bucket="b")),
        LocalContentSource,
    )
    assert isinstance(
        get_content_source(Settings(gcp_project_id="p", gcs_practice_brain_bucket="")),
        LocalContentSource,
    )


# --- /rag/ingest-approved ---------------------------------------------


def test_ingest_approved_endpoint_reads_the_repository_content_locally():
    """Locally, the endpoint ingests the repository's approved
    content."""
    response = TestClient(app).post(
        "/rag/ingest-approved", json={"practice_id": "demo-practice", "version_id": "v1"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["chunks_written"] >= 1
    assert body["source_uri"] == "content/approved/demo-practice/v1.md"
    assert body["content_source_backend"] == "LocalContentSource"


def test_ingest_approved_endpoint_with_the_bucket():
    """With a bucket: approved is read, unapproved 404, traversal
    422."""
    client = FakeStorageClient(dict(_BUCKET_OBJECTS))
    app.dependency_overrides[_content_source_dependency] = lambda: GCSContentSource(
        "pb-bucket", client=client
    )
    try:
        http = TestClient(app)
        ok = http.post(
            "/rag/ingest-approved", json={"practice_id": "acme-dental", "version_id": "v1"}
        )
        assert (
            ok.status_code == 200
            and ok.json()["source_uri"] == "gs://pb-bucket/approved/acme-dental/v1.md"
        )

        unapproved = http.post(
            "/rag/ingest-approved", json={"practice_id": "acme-dental", "version_id": "v3"}
        )
        assert unapproved.status_code == 404

        traversal = http.post(
            "/rag/ingest-approved", json={"practice_id": "../staging", "version_id": "v3"}
        )
        assert traversal.status_code == 422
        assert all(name.startswith("approved/") for name in client.reads)
    finally:
        app.dependency_overrides.pop(_content_source_dependency, None)


# --- IAM (E-25 infra control) -----------------------------------------


def test_ingest_approved_endpoint_is_closed_on_gcp(monkeypatch):
    """ADR-035: on GCP the app has no bucket access; the job ingests."""
    monkeypatch.setattr(main_module, "settings", Settings(gcp_project_id="some-project"))
    response = TestClient(app).post(
        "/rag/ingest-approved", json={"practice_id": "demo-practice", "version_id": "v1"}
    )
    assert response.status_code == 409
    assert "gcloud run jobs execute" in response.json()["detail"]


def test_real_iam_tf_limits_storage_reads_to_approved():
    """The project's own Terraform limits object reads to approved/."""
    result = check_storage_access_scoped_to_approved(_IAM_TF)
    assert result.passed, result.offending_resources


def test_storage_check_flags_project_level_object_roles(tmp_path):
    """A project-wide object role fails the infrastructure check."""
    iam = tmp_path / "iam.tf"
    iam.write_text(
        'locals {\n  app_runtime_roles = [\n    "roles/storage.objectViewer",\n  ]\n}\n'
        'resource "google_project_iam_member" "app_runtime_roles" {\n'
        "  for_each = toset(local.app_runtime_roles)\n"
        '  member = "serviceAccount:${google_service_account.app_runtime.email}"\n}\n',
        encoding="utf-8",
    )
    result = check_storage_access_scoped_to_approved(iam)
    assert not result.passed
    assert any("roles/storage.objectViewer" in r for r in result.offending_resources)


def test_storage_check_flags_runtime_bucket_grants_and_unconditioned_ones(tmp_path):
    """Runtime grants and grants without a condition fail the check."""
    iam = tmp_path / "iam.tf"
    iam.write_text(
        'resource "google_storage_bucket_iam_member" "runtime_reader" {\n'
        '  role   = "roles/storage.objectViewer"\n'
        '  member = "serviceAccount:${google_service_account.app_runtime.email}"\n'
        '  condition {\n    expression = '
        '"resource.name.startsWith(\\"projects/_/buckets/b/objects/approved/\\")"\n '
        ' }\n}\n'
        'resource "google_storage_bucket_iam_member" "ingest_reader" {\n'
        '  role   = "roles/storage.objectViewer"\n'
        '  member = "serviceAccount:${google_service_account.ingestion_pipeline.email}"\n}\n',
        encoding="utf-8",
    )
    offending = check_storage_access_scoped_to_approved(iam).offending_resources
    assert any(r.startswith("runtime_reader") for r in offending)
    assert any(r.startswith("ingest_reader") and "approved/-only" in r for r in offending)
