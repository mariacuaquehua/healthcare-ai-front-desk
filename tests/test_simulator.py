"""Minimal Phase 8 test: the web simulator responds and renders."""

from fastapi.testclient import TestClient

from src.app.main import app

client = TestClient(app)


def test_simulator_page_loads():
    """The call simulator page loads and calls the turn endpoint."""
    response = client.get("/simulator")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Call Simulator" in response.text
    assert "/agents/turn" in response.text
