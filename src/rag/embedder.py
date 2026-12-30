"""
Phase 4 — Practice Brain embeddings.

Same Fake/Real pattern as redaction.py and guard_model.py:
`FakeEmbedder` (deterministic, no network, for tests/CI) and
`VertexAIEmbedder` (real text-embedding-005), chosen by `get_embedder()`
based on the configuration.

text-embedding-005 produces 768-dimensional vectors by default — both
implementations use that dimension so a fake-embedded chunk and a really
embedded one are interchangeable in tests.
"""

from __future__ import annotations

import hashlib
import struct
from typing import Protocol

from src.google_sdk import genai
from src.observability.cost import estimate_tokens, record_model_usage

EMBEDDING_DIM = 768


class Embedder(Protocol):
    """Turns texts into vectors."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Return one vector per text."""
        ...


class FakeEmbedder:
    """Deterministic vector from a hash of each text — same text, same
    vector, always, without calling any service. It has no real semantic
    meaning; it only exists to test the pipeline end to end."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Return one repeatable local vector per text."""
        return [self._embed_one(text) for text in texts]

    @staticmethod
    def _embed_one(text: str) -> list[float]:
        vector: list[float] = []
        seed = text.encode("utf-8")
        chunk_index = 0
        while len(vector) < EMBEDDING_DIM:
            digest = hashlib.sha256(seed + chunk_index.to_bytes(4, "big")).digest()
            for i in range(0, len(digest), 4):
                if len(vector) >= EMBEDDING_DIM:
                    break
                (as_uint,) = struct.unpack(">I", digest[i : i + 4])
                vector.append((as_uint / 0xFFFFFFFF) * 2 - 1)  # normalized to [-1, 1]
            chunk_index += 1
        return vector


class VertexAIEmbedder:
    """Calls text-embedding-005 through Vertex AI
    (`client.models.embed_content`, verified against a real deploy). The
    location is the regional `gcp_region`, passed explicitly — unlike
    the Gemini models, which are served from "global"."""

    def __init__(
        self, project_id: str, region: str, model_name: str = "text-embedding-005"
    ) -> None:
        self._client = genai.Client(vertexai=True, project=project_id, location=region)
        self._model_name = model_name

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Return one Vertex AI vector per text."""
        response = self._client.models.embed_content(model=self._model_name, contents=texts)
        # INC-4: embeddings only bill input, and the response carries no
        # token count we can rely on, so this is always an estimate.
        record_model_usage(
            self._model_name,
            input_tokens=sum(estimate_tokens(t) for t in texts),
            output_tokens=0,
            estimated=True,
        )
        return [embedding.values for embedding in response.embeddings]


def get_embedder(settings) -> Embedder:
    """Factory: real only if a project_id is configured; in every other
    case (local dev, tests, CI), the fake embedder — no network calls,
    no cost. Same pattern as get_redactor() and get_guard()."""
    if settings.is_configured_for_gcp:
        return VertexAIEmbedder(project_id=settings.gcp_project_id, region=settings.gcp_region)
    return FakeEmbedder()
