"""
Phase 4 — Practice Brain chunking.

Splits a document into ~512-token chunks with a 50-token overlap, as the
blueprint specifies. Token counting here is a word-based APPROXIMATION
(it does not use a real tokenizer such as tiktoken or the Vertex AI
token counter, which are not guaranteed in every environment) — good
enough to set the chunk size, but before measuring real latency/cost
against a model's context limit, replace `_approx_token_count` with the
real tokenizer of the model in use.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Chunk:
    """One piece of a document."""

    chunk_index: int
    text: str
    token_count: int


def _approx_token_count(words: list[str]) -> int:
    return len(words)


def chunk_text(text: str, chunk_size_tokens: int = 512, overlap_tokens: int = 50) -> list[Chunk]:
    """Sliding-indow chunking over words, as a proxy for tokens."""
    if chunk_size_tokens <= overlap_tokens:
        raise ValueError("chunk_size_tokens must be greater than overlap_tokens")

    words = text.split()
    if not words:
        return []

    step = chunk_size_tokens - overlap_tokens
    chunks: list[Chunk] = []
    index = 0
    for start in range(0, len(words), step):
        window = words[start : start + chunk_size_tokens]
        if not window:
            break
        chunks.append(
            Chunk(
                chunk_index=index,
                text=" ".join(window),
                token_count=_approx_token_count(window),
            )
        )
        index += 1
        if start + chunk_size_tokens >= len(words):
            break
    return chunks
