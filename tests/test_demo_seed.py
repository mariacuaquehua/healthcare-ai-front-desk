"""Local demo (README "Try it locally"): the repository's
approved content is loaded into the in-memory Practice Brain at startup,
only when SEED_DEMO_CONTENT is on and never on GCP."""

from fastapi.testclient import TestClient

from front_desk_agent.utils.providers import local_adapter
from src.app import main
from src.rag.demo_seed import seed_demo_content
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter
from tests.booking_helpers import DEMO_CODE, said


def _answers(writer, embedder, question="What are your office hours?"):
    [embedding] = embedder.embed([question])
    return writer.search("demo-practice", embedding, 3)


def test_seed_loads_and_activates_the_latest_approved_version():
    """Seeding makes the latest approved demo version live."""
    embedder, writer = FakeEmbedder(), InMemoryPracticeBrainWriter()
    seeded = seed_demo_content(embedder, writer)
    assert [practice for practice, _version in seeded] == ["demo-practice"]
    assert _answers(writer, embedder)


def _start_app(monkeypatch, **overrides):
    writer = InMemoryPracticeBrainWriter()
    monkeypatch.setattr(main, "settings", main.settings.model_copy(update=overrides))
    monkeypatch.setattr(main, "get_writer", lambda settings: writer)
    # No cloud resources to check at startup here, whatever the project
    # id.
    monkeypatch.setattr(main, "get_provider", lambda settings: local_adapter)
    with TestClient(main.app):  # runs the lifespan
        pass
    return writer


def test_the_app_seeds_the_demo_content_at_startup_when_asked(monkeypatch):
    """With the setting on, the app starts with the demo content."""
    writer = _start_app(monkeypatch, seed_demo_content=True)
    assert _answers(writer, FakeEmbedder())


def test_the_readme_demo_script_behaves_as_documented():
    """Every row of the README's "two-minute script", on the local
    stand-ins."""
    seed_demo_content(main.get_embedder(main.settings), main.get_writer(main.settings))
    client = TestClient(main.app)

    def turn(text, call_id):
        response = client.post(
            "/agents/turn",
            json={"practice_id": "demo-practice", "call_id": call_id, **said(text)},
        )
        assert response.status_code == 200, response.text
        return response.json()

    faq = turn("What are your office hours?", "readme-faq")
    assert faq["route"] == "faq" and faq["sources"]
    assert (
        turn("My face is swelling and I can't breathe", "readme-emergency")["route"] == "emergency"
    )

    steps = [
        turn(text, "readme-book")["booking_step"]
        for text in (
            "I'd like to book a cleaning",
            DEMO_CODE,
            "anything on Thursday afternoon?",
            "the first one",
        )
    ]
    assert steps == ["ask_code", "offer", "offer", "confirm"]
    booked = turn("yes, please", "readme-book")
    assert (
        booked["booking_step"] in ("booked", "already_booked")
        and booked["booking_confirmation_id"]
    )
    assert turn("no, thank you", "readme-book")["end_call"] is True
    again = [
        turn(text, "readme-again")
        for text in (
            "I'd like to book a cleaning",
            DEMO_CODE,
            "the first one",
            "yes, please",
        )
    ]
    assert again[-1]["booking_step"] == "already_booked"
    assert again[-1]["booking_confirmation_id"] == booked["booking_confirmation_id"]

    unknown = [
        turn(text, "readme-unknown")["booking_step"]
        for text in (
            "I'd like to book a cleaning",
            "11111111",
            "Ana Lopez, March 14, 1990",
        )
    ]
    assert unknown == ["ask_code", "code_not_found", "offer"]


def test_no_seeding_by_default_nor_on_gcp(monkeypatch):
    """Nothing is seeded by default, nor when GCP is configured."""
    assert not _answers(_start_app(monkeypatch), FakeEmbedder())
    on_gcp = _start_app(monkeypatch, seed_demo_content=True, gcp_project_id="some-project")
    assert not _answers(on_gcp, FakeEmbedder())
