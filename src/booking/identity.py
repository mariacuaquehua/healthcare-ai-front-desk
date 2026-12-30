"""
Name and birth date of a caller who does not have their patient code
(ADR-064). The code comes first: src/booking/patient_code.py.

The caller's name and date of birth are PHI, so no generative model
reads them (minimum necessary, ADR-008): Cloud DLP removes both from the
turn before Gemini sees it. The service that already finds them for
redaction is the one that extracts them here:

- CloudDLPIdentityExtractor (GCP): `inspect_content` with quotes for
  PERSON_NAME / FIRST_NAME / LAST_NAME and DATE_OF_BIRTH / DATE — DLP's
  own ML detectors, not our regex. The quoted span is then normalized
  (split into first/last name; parsed into a date).
- RuleIdentityExtractor: the deterministic parsers below. The default
  locally and in CI, and the fallback when DLP fails (recorded as a
  model_fallback, component=identity_extractor) or finds nothing.

Only called once the caller says that they have no code, or the code is
not found, so most bookings never pay for these DLP calls. The values
returned live in the dialog until the registry lookup, then are
cleared.

This module also hides a name or a birth date that the redactor missed,
on every turn: callers may say them without being asked.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Literal, Protocol

from src.booking.patients import split_full_name
from src.booking.policy import classify_appointment_reason
from src.google_sdk import dlp_v2
from src.observability.fallbacks import DETERMINISTIC, record_fallback

logger = logging.getLogger("healthcare_ai_front_desk.booking")


class IdentityExtractor(Protocol):
    """Finds the caller's name and birth date in a turn."""

    def full_name(self, raw_text: str) -> tuple[str, str] | None:
        """(first, last), or None if no full name was said."""
        ...

    def date_of_birth(self, raw_text: str, today: date) -> date | None:
        """Return the birth date, or None if none was said."""
        ...


# --- deterministic parsers --------------------------------------------

_NAME_PREFIX = re.compile(
    r"^\s*(?:(?:hi|hello|hey|yes|yeah|sure|ok(?:ay)?)[,.!\s]+)*"
    r"(?:(?:my name is|my name's|the name is|name is|this is|it's|it is|i'm|i am)\s+)?",
    re.IGNORECASE,
)
# Words that say "a name comes next". The second group also starts many
# other sentences ("I'm having pain"), so there the name must be written
# with capital letters, as speech recognition does.
_INTRODUCTION = re.compile(r"\b(?:(my name is|my name's|the name is)|this is|i'm|i am)\s+", re.I)
_RELATIVE = re.compile(
    r"\bmy (?:son|daughter|child|kid|baby|husband|wife|partner|mother|mom|father|dad|"
    r"brother|sister|grandmother|grandfather|grandson|granddaughter)\b,?\s*(?:named |called )?",
    re.IGNORECASE,
)
_NOT_THE_PATIENT = re.compile(r"\b(?:dr\.?|doctor|dentist|with)\s*$", re.IGNORECASE)
_NAME_WORD = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")
_BETWEEN_NAMES = re.compile(r"[\s,.]*")
# A name ends at any of these, and never starts with one.
_NOT_A_NAME = frozenset(
    "and for i i'd i'll i'm i've to with born my need needs want wants would calling here the "
    "about because who but please on at in from looking so it it's its is was not no having what "
    "how sorry you could can't cannot dr doctor speaking wanting trying".split()
)
# These also end a name, but only after two words: they may be initials
# or surnames.
_ENDS_A_FULL_NAME = frozenset("a an tooth teeth dental root".split())
_MAX_NAME_WORDS = 5


def _name_at(text: str, start: int, *, capitalized: bool = False) -> tuple[int, int] | None:
    """Where the full name that begins at `start` is, or None. It ends
    at the first word that starts something else ("and I need", "for a
    cleaning", a reason for a visit)."""
    words: list[re.Match[str]] = []
    position = start
    while len(words) <= _MAX_NAME_WORDS:
        gap = _BETWEEN_NAMES.match(text, position)
        if len(words) >= 2 and gap and gap.group().strip():
            break  # "Ana Lopez, a cleaning"
        word = _NAME_WORD.match(text, gap.end() if gap else position)
        if word is None:
            break
        said = word.group().lower().replace("’", "'")
        if said in _NOT_A_NAME or (capitalized and not word.group()[0].isupper()):
            break
        if len(words) != 1 and (
            said in _ENDS_A_FULL_NAME or classify_appointment_reason(said) != "general"
        ):
            break
        words.append(word)
        position = word.end()
    if not 2 <= len(words) <= _MAX_NAME_WORDS:
        return None
    return words[0].start(), words[-1].end()


def _introductions(text: str) -> list[tuple[int, int]]:
    """Every full name that follows "my name is", "I'm"..."""
    found = []
    for intro in _INTRODUCTION.finditer(text):
        name = _name_at(text, intro.end(), capitalized=intro.group(1) is None)
        if name is not None:
            found.append(name)
    return found


def _relatives(text: str) -> list[tuple[int, int]]:
    """Every full name that follows "my son", "my wife"..."""
    names = [_name_at(text, m.end(), capitalized=True) for m in _RELATIVE.finditer(text)]
    return [name for name in names if name is not None]


def _patient_in(text: str) -> tuple[int, int] | None:
    """Where the patient's name is, if the words say whose it is. A
    visit for a relative is never booked for the caller."""
    if _RELATIVE.search(text):
        return next(iter(_relatives(text)), None)
    return next(iter(_introductions(text)), None)


def introduces_patient(text: str) -> bool:
    """True if the turn says the patient's full name in so many words:
    "I'm Ana Lopez", "it's for my son Ben Carter"."""
    return _patient_in(text) is not None


def mask_introduced_names(text: str) -> str:
    """Hide the names that Cloud DLP did not recognize, when the caller
    says that they are names. Only the names: the rest of the turn may
    hold an emergency."""
    for start, end in sorted({*_introductions(text), *_relatives(text)}, reverse=True):
        text = f"{text[:start]}[PERSON_NAME]{text[end:]}"
    return text


def parse_full_name(text: str) -> tuple[str, str] | None:
    """(first, last) from "My name is Ana Lopez", "Ana Lopez for a
    whitening" or "I need a cleaning, I'm Ana Lopez". None if it does
    not look like a full name."""
    patient = _patient_in(text)
    if patient is None:
        if _RELATIVE.search(text) or re.search(r"\d", text):
            return None
        prefix = _NAME_PREFIX.match(text)
        patient = _name_at(text, prefix.end() if prefix else 0)
        if patient is None:
            return None
        # "Teeth whitening" is a reason, not a name.
        if classify_appointment_reason(text[slice(*patient)]) != "general":
            return None
    return split_full_name(text[slice(*patient)])


def _log_name(understood: bool, read_by: str) -> None:
    """Whether a full name was read, and by whom. Never the name."""
    logger.info(
        "name read",
        extra={"fields": {"event": "name_step", "understood": understood, "read_by": read_by}},
    )


# --- birth dates, in any common format --------------------------------

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            "jan january enero ene",
            "feb february febrero",
            "mar march marzo",
            "apr april abril abr",
            "may mayo",
            "jun june junio",
            "jul july julio",
            "aug august agosto ago",
            "sep sept september septiembre setiembre",
            "oct october octubre",
            "nov november noviembre",
            "dec december diciembre dic",
        ),
        start=1,
    )
    for name in names.split()
}
_CARDINALS = {
    word: value
    for value, word in enumerate(
        "one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen".split(),
        start=1,
    )
}
_ORDINALS = {
    word: value
    for value, word in enumerate(
        "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
        "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth".split(),
        start=1,
    )
} | {"twentieth": 20, "thirtieth": 30}
_TENS = {
    word: value * 10
    for value, word in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2
    )
}
_ZEROS = ("oh", "o", "zero")
_ORDINAL_ENDINGS = ("st", "nd", "rd", "th")
_FILLERS = ("of", "the", "and", "de", "del", "el")
_WORD_OR_NUMBER = re.compile(r"\d+|[^\W\d_]+")
_MAX_AGE_YEARS = 120


@dataclass(frozen=True)
class _Part:
    """One piece of a spoken or written date, and where it is."""

    kind: Literal["month", "number"]
    value: int
    start: int
    end: int
    digits: str = ""  # as written; empty for a number said in words
    ordinal: bool = False


def _date_parts(text: str) -> list[list[_Part]]:
    """Months and numbers of the text, split wherever another word comes
    between them."""
    words = [(m.group().lower(), m.start(), m.end()) for m in _WORD_OR_NUMBER.finditer(text)]
    groups: list[list[_Part]] = [[]]
    position = 0
    while position < len(words):
        word, start, end = words[position]
        following = words[position + 1] if position + 1 < len(words) else ("", 0, 0)
        group = groups[-1]
        position += 1
        if word.isdecimal():
            if following[0] in _ORDINAL_ENDINGS:
                end = following[2]
                position += 1
            group.append(_Part("number", int(word), start, end, digits=word))
        elif word in _MONTHS:
            group.append(_Part("month", _MONTHS[word], start, end))
        elif word in _TENS or word in _ZEROS:
            value, ordinal = _TENS.get(word, 0), False
            unit = _CARDINALS.get(following[0]) or _ORDINALS.get(following[0]) or 0
            after = words[position + 1][0] if position + 1 < len(words) else ""
            # "twenty two thousand five" is the 20th of 2005.
            if 0 < unit < 10 and after != "thousand":
                value, ordinal, end = value + unit, following[0] in _ORDINALS, following[2]
                position += 1
            group.append(_Part("number", value, start, end, ordinal=ordinal))
        elif word in _CARDINALS or word in _ORDINALS:
            value = _CARDINALS.get(word) or _ORDINALS[word]
            group.append(_Part("number", value, start, end, ordinal=word in _ORDINALS))
        elif word in ("hundred", "thousand") and group and group[-1].kind == "number":
            scale = 100 if word == "hundred" else 1000
            base = group.pop()
            group.append(_Part("number", base.value * scale, base.start, end))
        elif word not in _FILLERS:
            groups.append([])
    return [_join_years(group) for group in groups if group]


def _join_years(group: list[_Part]) -> list[_Part]:
    """ "two thousand" + "five" -> 2005."""
    joined: list[_Part] = []
    for part in group:
        last = joined[-1] if joined else None
        if (
            last is not None
            and last.kind == part.kind == "number"
            and not last.digits
            and last.value >= 1000
            and last.value % 100 == 0
            and not part.digits
            and not part.ordinal
            and part.value < 100
        ):
            joined[-1] = _Part("number", last.value + part.value, last.start, part.end)
        else:
            joined.append(part)
    return joined


def _valid_date(year: int, month: int, day: int, today: date) -> date | None:
    try:
        parsed = date(year, month, day)
    except ValueError:
        return None
    return parsed if parsed <= today and parsed.year >= today.year - _MAX_AGE_YEARS else None


def _date_in(
    parts: list[_Part], order: str, year_kind: str, today: date
) -> tuple[date, int, int] | None:
    """Read `parts` as a date in this order ("mdy", "ymd", "dmy")."""
    fields: dict[str, int] = {}
    named_month = any(part.kind == "month" for part in parts)
    position = 0
    for name in order:
        part = parts[position]
        if name == "y" and part.kind == "number":
            if year_kind == "full" and (len(part.digits) == 4 or part.value >= 1000):
                fields["y"] = part.value
            elif year_kind == "pair" and part.value in (19, 20):  # "nineteen ninety"
                position += 1
                fields["y"] = part.value * 100 + parts[position].value
                if parts[position].kind != "number" or parts[position].value > 99:
                    return None
            elif year_kind == "short" and part.value <= 99 and len(part.digits) in (0, 2):
                fields["y"] = part.value
            else:
                return None
        elif name == "m" and named_month == (part.kind == "month") and len(part.digits) <= 2:
            fields["m"] = part.value
        elif name == "d" and part.kind == "number" and len(part.digits) <= 2:
            fields["d"] = part.value
            # "March nineteen ninety" gives no day: it is a month and a
            # year.
            if (
                year_kind == "short"
                and named_month
                and part.value in (19, 20)
                and not (part.digits or part.ordinal)
            ):
                return None
        else:
            return None
        position += 1
    years = [fields["y"]]
    if year_kind == "short":  # the most recent year that is not in the future
        years = [2000 + fields["y"], 1900 + fields["y"]]
    for year in years:
        parsed = _valid_date(year, fields["m"], fields["d"], today)
        if parsed is not None:
            return parsed, parts[0].start, parts[-1].end
    return None


def _date_in_digits(part: _Part, today: date) -> tuple[date, int, int] | None:
    """Read "03141990", "19900314" or "031490"."""
    digits = part.digits.zfill(8) if len(part.digits) == 7 else part.digits
    if len(digits) not in (6, 8):
        return None
    size = len(digits) - 4
    for order in ("mdy", "ymd", "dmy") if size == 4 else ("mdy", "dmy"):
        pieces, position = [], 0
        for name in order:
            width = size if name == "y" else 2
            piece = digits[position : position + width]
            pieces.append(_Part("number", int(piece), part.start, part.end, digits=piece))
            position += width
        found = _date_in(pieces, order, "full" if size == 4 else "short", today)
        if found is not None:
            return found
    return None


def find_date_of_birth(text: str, today: date) -> tuple[date, int, int] | None:
    """(date, start, end) of the first possible birth date in the text:
    digits with any separator or none, month names in any order, or
    spoken words. Month first when both readings are possible. None
    without a year, or for a date that is impossible, in the future or
    over 120 years ago."""
    groups = _date_parts(text)
    # A full year is the surest sign of a date, so it is tried first.
    for year_kind, orders, size in (
        ("full", ("mdy", "ymd", "dmy"), 3),
        ("pair", ("mdy", "ymd", "dmy"), 4),
        ("digits", ("",), 1),
        ("short", ("mdy", "dmy"), 3),
    ):
        for group in groups:
            for start in range(len(group) - size + 1):
                parts = group[start : start + size]
                for order in orders:
                    if year_kind == "digits":
                        found = _date_in_digits(parts[0], today)
                    else:
                        found = _date_in(parts, order, year_kind, today)
                    if found is not None:
                        return found
    return None


def parse_date_of_birth(text: str, today: date) -> date | None:
    """Return the first possible birth date in the text, if any."""
    found = find_date_of_birth(text, today)
    return found[0] if found else None


_NUMBER_WORDS = {*_CARDINALS, *_ORDINALS, *_TENS, *_ZEROS, "hundred", "thousand"}


def describe_birth_date_answer(text: str, today: date) -> dict[str, int | str]:
    """What an answer to "what is your date of birth?" looked like, for
    the logs. Counts only: never the words, the numbers or the date."""
    words = [match.group().lower() for match in _WORD_OR_NUMBER.finditer(text)]
    months = sum(word in _MONTHS for word in words)
    numbers = sum(word.isdecimal() or word in _NUMBER_WORDS for word in words)
    known = (*_FILLERS, *_ORDINAL_ENDINGS)
    if not words:
        looks_like = "empty"
    elif find_date_of_birth(text, today) is not None:
        looks_like = "full_date"
    elif months or numbers:
        looks_like = "partial_or_impossible_date"
    else:
        looks_like = "no_date"
    return {
        "looks_like": looks_like,
        "words": len(words),
        "months": months,
        "numbers": numbers,
        "other_words": len(words) - months - numbers - sum(word in known for word in words),
    }


def log_birth_date_step(step: str, **details: int | str | bool) -> None:
    """One line per moment of the birth date question: asked, answered,
    read. `details` must never hold what the caller said."""
    logger.info(
        "birth date %s",
        step,
        extra={"fields": {"event": "birth_date_step", "step": step, **details}},
    )


def mask_date_of_birth(text: str, today: date) -> str:
    """Hide a birth date that Cloud DLP did not recognize ("three
    fourteen ninety"). Only the date: the rest of the turn may hold an
    emergency."""
    found = find_date_of_birth(text, today)
    if found is None:
        return text
    _, start, end = found
    return f"{text[:start]}[DATE_OF_BIRTH]{text[end:]}"


# The birth date and the words that introduce it, once it is hidden.
_BIRTH_DATE_PHRASE = re.compile(
    r"[\s,;.]*(?:and\s+)?(?:my (?:date of birth|birthday) is|(?:i was )?born(?: on)?)?"
    r"[\s,:]*\[DATE_OF_BIRTH\]",
    re.IGNORECASE,
)


class RuleIdentityExtractor:
    """Finds the name and birth date with fixed patterns."""

    def full_name(self, raw_text: str) -> tuple[str, str] | None:
        """Return (first, last), or None. A birth date said in the same
        breath is left out first."""
        without_date = mask_date_of_birth(raw_text, date.today())
        name = parse_full_name(_BIRTH_DATE_PHRASE.sub("", without_date))
        _log_name(name is not None, "rules")
        return name

    def date_of_birth(self, raw_text: str, today: date) -> date | None:
        """Return the birth date, or None."""
        return parse_date_of_birth(raw_text, today)


# --- Cloud DLP --------------------------------------------------------

_NAME_TYPES = ("PERSON_NAME", "FIRST_NAME", "LAST_NAME")
_DATE_TYPES = ("DATE_OF_BIRTH", "DATE")


class CloudDLPIdentityExtractor:
    """Never instantiated in tests or locally — see
    get_identity_extractor. Uses the runtime service account's existing
    roles/dlp.user."""

    def __init__(
        self, project_id: str, client=None, fallback: IdentityExtractor | None = None
    ) -> None:
        if client is None:
            client = dlp_v2.DlpServiceClient()
        self._client = client
        self._parent = f"projects/{project_id}/locations/global"
        self._fallback = fallback or RuleIdentityExtractor()

    def _findings(self, text: str, info_types: tuple[str, ...]) -> list[tuple[str, str]] | None:
        """[(info type, quote)] in text order, or None if DLP failed.
        The quotes are PHI: returned to the caller, never logged."""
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
            record_fallback(
                component="identity_extractor",
                from_model="cloud_dlp",
                to_model=DETERMINISTIC,
                error=exc,
            )
            return None
        findings = sorted(
            response.result.findings,
            key=lambda f: getattr(
                getattr(getattr(f, "location", None), "codepoint_range", None), "start", 0
            ),
        )
        return [(f.info_type.name, f.quote) for f in findings if f.quote]

    def full_name(self, raw_text: str) -> tuple[str, str] | None:
        """Return (first, last) from DLP, then from rules."""
        findings = self._findings(raw_text, _NAME_TYPES)
        if findings is None:
            return self._fallback.full_name(raw_text)
        patient = _patient_in(raw_text)
        others = _RELATIVE.search(raw_text) and patient is None
        people = []
        for kind, quote in findings:
            start = raw_text.find(quote)
            if kind != "PERSON_NAME" or len(quote.split()) < 2 or others:
                continue
            if patient is not None:  # the words say who the patient is
                if start < patient[1] and start + len(quote) > patient[0]:
                    people.append(quote)
            elif not _NOT_THE_PATIENT.search(raw_text[: max(start, 0)]):
                people.append(quote)
        # DLP's reading goes first: the rules may add the word after the
        # name ("Ana Lopez tomorrow").
        name = split_full_name(max(people, key=len)) if people else None
        if name is not None:
            _log_name(True, "dlp")
            return name
        if patient is not None or others:
            return self._fallback.full_name(raw_text)
        first = next((quote for kind, quote in findings if kind == "FIRST_NAME"), None)
        last = next((quote for kind, quote in findings if kind == "LAST_NAME"), None)
        if first and last and first != last:
            _log_name(True, "dlp")
            return split_full_name(f"{first} {last}")
        # DLP saw no full name: the rules get a chance before asking
        # again.
        return self._fallback.full_name(raw_text)

    def date_of_birth(self, raw_text: str, today: date) -> date | None:
        """Return the date from DLP, then from rules."""
        findings = self._findings(raw_text, _DATE_TYPES)
        if findings is None:
            return self._fallback.date_of_birth(raw_text, today)
        # A DATE_OF_BIRTH finding first, then any date said on this
        # turn.
        for kind in _DATE_TYPES:
            for found_kind, quote in findings:
                if found_kind == kind:
                    parsed = parse_date_of_birth(quote, today)
                    if parsed is None:
                        continue
                    # The quote may be cut short ("3 14 19" of "3 14 19
                    # 90"): the whole turn decides.
                    whole = find_date_of_birth(raw_text, today)
                    if whole is not None and quote in raw_text[whole[1] : whole[2]]:
                        return whole[0]
                    return parsed
        return self._fallback.date_of_birth(raw_text, today)


def get_identity_extractor(settings) -> IdentityExtractor:
    """Cloud DLP when a project is configured, the rules otherwise —
    same is_configured_for_gcp pattern as get_redactor."""
    if settings.is_configured_for_gcp:
        return CloudDLPIdentityExtractor(project_id=settings.gcp_project_id)
    return RuleIdentityExtractor()
