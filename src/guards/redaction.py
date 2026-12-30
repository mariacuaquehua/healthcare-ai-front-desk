"""
Phase 2 — PII/PHI redaction (ADR-008).

Two implementations behind the same interface (`Redactor`), chosen by
`get_redactor()` based on the available configuration:

- `FakeRedactor`: pattern (regex) filter, zero network calls, zero cost.
  Used in tests, in CI and in local development without GCP configured.
  It also works as a cheap pre-filter: in a more advanced integration,
  only what this filter flags as suspicious would justify paying for a
  real Cloud DLP call.
- `CloudDLPRedactor`: calls the Cloud DLP API using the templates
  provisioned by Terraform (infra/modules/gcp/dlp.tf) — this module
  never defines which infoTypes to look for or how to transform them; it
  only references the templates by name, so audit/compliance reviews
  infra/modules/gcp/dlp.tf, not this file.

`get_redactor()` only builds the real Cloud DLP client if there is a
project_id AND template names configured; in every other case it falls
back to the fake filter. That way no test or local startup accidentally
triggers a call that costs money.
"""

from __future__ import annotations

import re
from typing import Protocol

from src.google_sdk import dlp_v2


class Redactor(Protocol):
    """Removes personal data from a text."""

    def redact(self, text: str) -> str:
        """Returns `text` with every PII/PHI finding replaced by a
        marker."""
        ...


# InfoTypes aligned 1:1 with the ones declared in
# infra/modules/gcp/dlp.tf — if one is added there, it must be added
# here too so the fake and the real filter detect the same things in
# development and in production.
_PATTERNS: list[tuple[str, "re.Pattern[str]"]] = [
    ("US_SOCIAL_SECURITY_NUMBER", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("CREDIT_CARD_NUMBER", re.compile(r"\b(?:\d[ -]?){13,16}\b")),
    ("PHONE_NUMBER", re.compile(r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b")),
    ("EMAIL_ADDRESS", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    (
        "DATE_OF_BIRTH",
        re.compile(r"\b(0?[1-9]|1[0-2])[/-](0?[1-9]|[12]\d|3[01])[/-](\d{4}|\d{2})\b"),
    ),
]


class FakeRedactor:
    """Pattern filter. See the module docstring."""

    def redact(self, text: str) -> str:
        """Replace what the patterns find with markers."""
        redacted = text
        for info_type, pattern in _PATTERNS:
            redacted = pattern.sub(f"[{info_type}]", redacted)
        return redacted

    def contains_sensitive_data(self, text: str) -> bool:
        """Use it as a cheap pre-filter before deciding whether a call
        is worth the cost of real Cloud DLP (the hybrid pattern from
        ADR-008)."""
        return any(pattern.search(text) for _, pattern in _PATTERNS)


class CloudDLPRedactor:
    """Calls `projects.content.deidentify` against the
    infra/modules/gcp/dlp.tf templates. Never instantiated in tests or
    in local development without a project_id — see `get_redactor()`."""

    def __init__(self, project_id: str, inspect_template: str, deidentify_template: str) -> None:
        self._client = dlp_v2.DlpServiceClient()
        self._parent = f"projects/{project_id}/locations/global"
        self._inspect_template = inspect_template
        self._deidentify_template = deidentify_template

    def redact(self, text: str) -> str:
        """Replace what Cloud DLP finds with markers."""
        response = self._client.deidentify_content(
            request={
                "parent": self._parent,
                "inspect_template_name": self._inspect_template,
                "deidentify_template_name": self._deidentify_template,
                "item": {"value": text},
            }
        )
        return response.item.value


def get_redactor(settings) -> Redactor:
    """Factory: real only if there is a project_id AND both templates
    are configured (same pattern as `Settings.is_configured_for_gcp` in
    config.py); in every other case, the fake filter — no network calls,
    no cost."""
    if (
        settings.is_configured_for_gcp
        and settings.dlp_inspect_template
        and settings.dlp_deidentify_template
    ):
        return CloudDLPRedactor(
            project_id=settings.gcp_project_id,
            inspect_template=settings.dlp_inspect_template,
            deidentify_template=settings.dlp_deidentify_template,
        )
    return FakeRedactor()
