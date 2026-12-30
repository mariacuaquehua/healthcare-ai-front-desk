"""
The patient code: 8 random digits that say who is calling (ADR-062).

Staff gives each patient a code when they register them
(scripts/patient_record.py). On a phone call it is entered on the
keypad, so it never passes through speech recognition, Cloud DLP or a
model. A text conversation has no keypad: there the code is typed, and
hidden before a model reads the turn.

The code only finds the record. Bookings are tied to the record's own
UUID, so a lost code can be replaced without losing them.
"""

from __future__ import annotations

import re
import secrets

CODE_LENGTH = 8
CODE_LABEL = "[PATIENT_CODE]"

_TYPED = re.compile(r"(?<!\d)(\d{4})[ -]?(\d{4})(?!\d)")
_DIGIT = r"(?:\d|\b(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)\b)"
_ONE_DIGIT = re.compile(_DIGIT, re.IGNORECASE)
_NUMBER = re.compile(rf"{_DIGIT}(?:[\s,.-]*{_DIGIT}){{3,}}", re.IGNORECASE)
_HAS_NO_CODE = re.compile(
    r"\b(?:(?:don['’]?t|do not|didn['’]?t|never|can['’]?t|cannot)\b.{0,30}"
    r"\b(?:have|know|remember|find|got|get|received?)|forgot(?:ten)?|lost|"
    r"no (?:code|id|number)|without (?:a |an |my )?(?:code|id))\b|"
    r"^\W*(?:no|nope)\W*$|\bi don['’]?t\W*$",
    re.IGNORECASE,
)
_IS_NEW = re.compile(r"\bnew patient\b|\bfirst (?:visit|time)\b", re.IGNORECASE)


def new_patient_code() -> str:
    """Return 8 random digits. Text, not a number: it may start with
    0."""
    return f"{secrets.randbelow(10**CODE_LENGTH):0{CODE_LENGTH}d}"


def read_typed_code(text: str) -> str | None:
    """The code typed in a text message, or None."""
    found = _TYPED.search(text)
    return "".join(found.groups()) if found else None


def mask_patient_code(text: str, *, asked: bool) -> str:
    """Hide a code that was said or typed. `asked`: the caller was just
    asked for it, so a number that is too short or too long is hidden
    too. Only the number: the rest of the turn may hold an
    emergency."""

    def hide(number: re.Match[str]) -> str:
        digits = len(_ONE_DIGIT.findall(number.group()))
        return CODE_LABEL if asked or digits == CODE_LENGTH else number.group()

    return _NUMBER.sub(hide, text)


def says_no_code(text: str) -> bool:
    """True if the caller says that they do not have their code."""
    return bool(_HAS_NO_CODE.search(text))


def says_new_patient(text: str) -> bool:
    """True if the caller says that they are not registered yet."""
    return bool(_IS_NEW.search(text))
