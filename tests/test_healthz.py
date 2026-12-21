"""
Phase 1 tests. No GCP credentials or network required — they run on any
machine with just the dependencies in requirements.txt.
"""

import pytest
from fastapi.testclient import TestClient

from src.app.main import app

client = TestClient(app)


def test_health_ok():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_reports_not_configured_without_project_id(monkeypatch):
    # Without GCP_PROJECT_ID in the environment, /ready must report it without failing.
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    from src.app.config import get_settings

    get_settings.cache_clear()
    response = client.get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_configured"
    assert body["gcp_project_id_set"] is False


@pytest.mark.parametrize("old, new", [("/healthz", "/health"), ("/readyz", "/ready")])
def test_deprecated_z_paths_still_answer_like_the_new_ones(old, new):
    # Kept so an image can roll out while the Cloud Run startup probe still
    # points at /healthz (see the note in src/app/main.py).
    assert client.get(old).json() == client.get(new).json()


def test_deprecated_z_paths_are_hidden_from_the_openapi_schema():
    paths = client.get("/openapi.json").json()["paths"]
    assert "/health" in paths and "/ready" in paths
    assert "/healthz" not in paths and "/readyz" not in paths


def test_no_public_route_ends_in_z():
    # Cloud Run's frontend reserves URL paths ending in "z" (404 from outside).
    public_paths = client.get("/openapi.json").json()["paths"]
    assert [p for p in public_paths if p.rstrip("/").endswith("z")] == []


def test_root_reports_pinned_models():
    response = client.get("/")
    assert response.status_code == 200
    body = response.json()
    assert body["model_guard"] == "gemini-3.8-flash"
    assert body["model_scheduler"] == "gemini-3.8-flash"
