"""
Identity extraction for the booking dialog (ADR-038): who is calling.

The caller's name and date of birth are PHI, so no generative model reads
them (minimum necessary, ADR-008): Cloud DLP removes both from the turn
before Gemini sees it. The service that already finds them for redaction is
the one that extracts them here:

- CloudDLPIdentityExtractor (GCP): `inspect_content` with quotes for
  PERSON_NAME / FIRST_NAME / LAST_NAME and DATE_OF_BIRTH / DATE — DLP's own
  ML detectors, not our regex. The quoted span is then normalized (split into
  first/last name; parsed into a date).
- RuleIdentityExtractor: the deterministic parsers below. The default
  locally and in CI, and the fallback when DLP fails (recorded as a
  model_fallback, component=identity_extractor) or finds nothing.

Only called on the identification steps (ask_name, ask_dob), so the extra
DLP call is paid on two turns per booking, not on every turn. The values
returned live in the dialog until the registry lookup, then are cleared.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from typing import Protocol

from src.booking.patients import split_full_name
from src.observability.fallbacks import DETERMINISTIC, record_fallback

logger = logging.getLogger("healthcare_ai_front_desk.booking")


class IdentityExtractor(Protocol):
    def full_name(self, raw_text: str) -> tuple[str, str] | None:
        """(first, last), or None if no full name was said."""
        ...

    def date_of_birth(self, raw_text: str, today: date) -> date | None: ...


# --- deterministic parsers ---------------------------------------------------------------

_NAME_PREFIX = re.compile(
    r"^\s*(?:(?:hi|hello|hey|yes|yeah|sure|ok(?:ay)?)[,.!\s]+)*"
    r"(?:(?:my name is|my name's|the name is|name is|this is|it's|it is|i'm|i am)\s+)?",
    re.IGNORECASE,
)


def parse_full_name(text: str) -> tuple[str, str] | None:
    """(first, last) from "My name is Ana Lopez", "Ana Lopez", "it's ana
    lopez garcia". None if it does not look like a name: digits, under two
    words or more than five."""
    if re.search(r"\d", text):
        return None
    candidate = _NAME_PREFIX.sub("", text).strip(" .,!?")
    if not candidate or len(candidate.split()) > 5:
        return None
    return split_full_name(candidate)


_MONTHS = {
    name: index
    for index, names in enumerate(
        [
            ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
            ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
            ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"), ("dec", "december"),
        ],
        start=1,
    )
    for name in names
}
_MONTH_WORD = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DOB_PATTERNS = [
    # 03/14/1990, 3-14-1990, 3.14.1990 — US order, month first
    (re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})\b"), ("m", "d", "y")),
    # 1990-03-14
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), ("y", "m", "d")),
    # March 14, 1990 / march 14th 1990
    (re.compile(rf"\b{_MONTH_WORD}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.IGNORECASE), ("M", "d", "y")),
    # 14 March 1990 / the 14th of March, 1990
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH_WORD}\.?,?\s+(\d{{4}})\b", re.IGNORECASE), ("d", "M", "y")),
]


def parse_date_of_birth(text: str, today: date) -> date | None:
    for pattern, order in _DOB_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        parts = dict(zip(order, match.groups()))
        month = _MONTHS[parts["M"].lower()] if "M" in parts else int(parts["m"])
        try:
            parsed = date(int(parts["y"]), month, int(parts["d"]))
        except ValueError:
            return None
        if parsed > today or parsed.year < today.year - 120:
            return None
        return parsed
    return None


class RuleIdentityExtractor:
    def full_name(self, raw_text: str) -> tuple[str, str] | None:
        return parse_full_name(raw_text)

    def date_of_birth(self, raw_text: str, today: date) -> date | None:
        return parse_date_of_birth(raw_text, today)


# --- Cloud DLP --------------------------------------------------------------------------

_NAME_TYPES = ("PERSON_NAME", "FIRST_NAME", "LAST_NAME")
_DATE_TYPES = ("DATE_OF_BIRTH", "DATE")


class CloudDLPIdentityExtractor:
    """Never instantiated in tests or locally — see get_identity_extractor.
    Uses the runtime service account's existing roles/dlp.user."""

    def __init__(self, project_id: str, client=None, fallback: IdentityExtractor | None = None) -> None:
        if client is None:
            from google.cloud import dlp_v2  # deferred import

            client = dlp_v2.DlpServiceClient()
        self._client = client
        self._parent = f"projects/{project_id}/locations/global"
        self._fallback = fallback or RuleIdentityExtractor()

    def _findings(self, text: str, info_types: tuple[str, ...]) -> list[tuple[str, str]] | None:
        """[(info type, quote)] in text order, or None if DLP failed. The
        quotes are PHI: returned to the caller, never logged."""
        try:
            response = self._client.inspect_content(
                request={
                    "parent": self._parent,
                    "inspect_config": {
                        "info_types": [{"name": name} for name in info_types],
                        "include_quote": True,
                        "min_likelihood": "POSSIBLE",
                    },
                    "item": {"value": text},
                }
            )
        except Exception as exc:  # noqa: BLE001 — a DLP outage must not end the call
            record_fallback(component="identity_extractor", from_model="cloud_dlp", to_model=DETERMINISTIC, error=exc)
            return None
        findings = sorted(
            response.result.findings,
            key=lambda f: getattr(getattr(getattr(f, "location", None), "codepoint_range", None), "start", 0),
        )
        return [(f.info_type.name, f.quote) for f in findings if f.quote]

    def full_name(self, raw_text: str) -> tuple[str, str] | None:
        findings = self._findings(raw_text, _NAME_TYPES)
        if findings is None:
            return self._fallback.full_name(raw_text)
        people = [quote for kind, quote in findings if kind == "PERSON_NAME" and len(quote.split()) >= 2]
        if people:
            return split_full_name(max(people, key=len))
        first = next((quote for kind, quote in findings if kind == "FIRST_NAME"), None)
        last = next((quote for kind, quote in findings if kind == "LAST_NAME"), None)
        if first and last and first != last:
            return split_full_name(f"{first} {last}")
        # DLP saw no full name: the rules get a chance before asking again.
        return self._fallback.full_name(raw_text)

    def date_of_birth(self, raw_text: str, today: date) -> date | None:
        findings = self._findings(raw_text, _DATE_TYPES)
        if findings is None:
            return self._fallback.date_of_birth(raw_text, today)
        # A DATE_OF_BIRTH finding first, then any date said on this turn.
        for kind in _DATE_TYPES:
            for found_kind, quote in findings:
                if found_kind == kind:
                    parsed = parse_date_of_birth(quote, today)
                    if parsed is not None:
                        return parsed
        return self._fallback.date_of_birth(raw_text, today)


def get_identity_extractor(settings) -> IdentityExtractor:
    """Cloud DLP when a project is configured, the rules otherwise — same
    is_configured_for_gcp pattern as get_redactor."""
    if settings.is_configured_for_gcp:
        return CloudDLPIdentityExtractor(project_id=settings.gcp_project_id)
    return RuleIdentityExtractor()
