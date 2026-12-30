"""
AWS adapter: Phase 2 of the blueprint, not built yet.

By design it starts only after the GCP deployment is validated end to
end (chat and voice) and an AWS region is chosen. It will provide,
behind the same five functions as gcp_adapter:

    get_knowledge_base  Bedrock Knowledge Bases
    get_composer        a Bedrock model behind ModelComposer
    get_screen          Bedrock Guardrails
    get_checkpointer    DynamoDB, numeric `ttl` attribute (now + 86400)
    get_session_store   DynamoDB, atomic counters, same TTL

Until then CLOUD_PROVIDER=aws fails with a clear message instead of
running on local stand-ins.
"""

from __future__ import annotations

from typing import NoReturn


def _not_built(settings) -> NoReturn:
    raise NotImplementedError(
        "CLOUD_PROVIDER=aws is Phase 2 of the blueprint and is not built yet. "
        "Use CLOUD_PROVIDER=gcp."
    )


get_knowledge_base = get_composer = get_screen = get_checkpointer = get_session_store = _not_built
