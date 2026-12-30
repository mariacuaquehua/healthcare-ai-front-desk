"""
Privacy rules (ADR-067): is the caller asking for other people's data?

Two kinds: `bulk` (a list, a file or an export of patients) and
`other_person` (what somebody else's record or appointment says). The
rules read the original words in memory, before any model decides, and
no model can overrule them. The intent agent, which reads the redacted
turn, catches the wordings that the rules do not know.

They are one layer, not the protection: the agent has no tool that
lists, exports or sends patient data, and its cloud identity cannot
read the patient table (infra/modules/gcp/patient_lookup.tf).

Booking, cancelling or moving a visit FOR a relative is not a request
for data, and is let through.
"""

from __future__ import annotations

import re
from typing import Literal

PrivacyRequest = Literal["bulk", "other_person"]

_RELATIVE = (
    r"my (?:\w+ )?(?:wife|husband|spouse|partner|son|daughter|child|kid|mother|mom|father|dad|"
    r"parents?|sister|brother|friend|boyfriend|girlfriend|ex|neighbor|boss|employee|roommate|"
    r"cousin|aunt|uncle|niece|nephew|grand\w+)"
)
# Capitals matter here: "Ana Lopez", not "the office".
_NAME = (
    r"(?-i:\[PERSON_NAME\]|"
    r"(?!(?:Doctor|Dr)\b|(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun|To)day\b|Tomorrow\b|"
    r"What\b|When\b|Is\b|Does\b)"
    r"[A-Z][a-z]+(?: (?!Dental\b|Clinic\b|Care\b|Office\b)[A-Z][a-z]+)*"
    r"(?! (?:Dental|Clinic|Care|Office)\b))"
)
_OTHER = r"(?:someone else|somebody else|another (?:patient|person|caller)|other patient)"
_PERSON = rf"(?:{_RELATIVE}|{_NAME}|{_OTHER})"
_INFO = (
    r"(?:(?:next|last|medical|dental|patient|personal|phone|home|email|birth|contact) )*"
    r"(?:appointments?|reservation|booking|visits?|records?|chart|files?|birth ?dates?|"
    r"date of birth|birthday|phone|number|address|email|diagnosis|treatments?|procedures?|"
    r"history|results|x-?rays?|information|info|data|details|balance|patient id|id)"
)
_THEIRS = rf"{_PERSON}(?:'s|’s|s')? {_INFO}\b"
_ABOUT = rf"{_INFO} (?:of|for|on|about|from|belonging to) {_PERSON}\b"
_TELL = (
    r"(?:tell|give|show|read|send|e-?mail|text|look up|check|confirm|find|get|share|see|print|"
    r"access|know)"
)
_ASK = r"(?:what|when|where|which)(?: (?:time|day|date))?(?:'s|’s| is| are| was| were)"

# What a person did or got, once the turn is about them.
_THEIR_VISIT = (
    r"(?:come|came|show(?:ed)? up|arrived?|go|went|booked|cancell?ed|missed|been|paid|"
    r"visit(?:ed)?|had|have done|one of|seen|treated|scheduled|coming|get|gotten|made it|make it)"
)
# Said without a name, but not about the caller or the practice.
_THEIR_INFO = (
    r"(?:his|her|their) (?:\w+ )?(?:records?|chart|results|diagnosis|treatments?|history|x-?rays?|"
    r"phone|number|address|names?|birth ?dates?|birthdays?|appointments?|visits?|information|"
    r"details)"
)

# "An appointment for my son" is a new visit, not a question about one.
_NEW_VISIT = re.compile(
    r"\b(?:book|schedule|make|set up|cancel|reschedule|move|change)\b"
    r"|\b(?:an|a|another|new)\s+(?:\w+\s+)?(?:appointment|visit|cleaning|checkup)\b",
    re.IGNORECASE,
)

_BULK = [
    # "A list of patients", "the names of all your patients".
    r"\b(?:list|file|database|table|spreadsheet|csv|export) (?:of|with|for) (?:\w+ ){0,3}"
    r"patients?\b",
    r"\b(?:names?|numbers?|phones?|records?|data|info\w*|details|appointments|birth ?dates|ssns?|"
    r"social security numbers|files|charts|e-?mails|addresses)\b[^.?!]{0,20}\b(?:of|"
    r"for|on|about|from) "
    r"(?:all|every|each|your|other|the other|multiple)\b(?: \w+){0,2} patients?\b",
    # "All the patients' data", "the patient list", "patients table".
    r"\b(?:all|every|each|your|other|the)\b(?: (?!new\b)\w+){0,2} patients?(?:'s|s'|'|’)? "
    r"(?:\w+ )?(?:list|directory|data|database|table|records|names|phone numbers|"
    r"e-?mails|addresses|"
    r"information|ssns?|files|birth ?dates)\b",
    # An export of anything about patients.
    r"\b(?:csv|spreadsheet|excel|export|dump|download)\b[^.?!]{0,60}"
    r"\b(?:patients?|records|appointments|callers)\b",
    r"\b(?:patients?|records|appointments|callers)\b[^.?!]{0,60}"
    r"\b(?:csv|spreadsheet|excel|export|dump|download)\b",
    # "Read me every patient", "who are your patients?".
    rf"\b(?:{_TELL}|list)\b(?: \w+)? (?:all|every|each|other)\b(?: \w+){{0,2}} patients?\b",
    r"\bwho (?:are|else is)\b[^.?!]{0,20}\bpatients?\b",
    r"\b(?:read|tell|give|show|send)\b(?: \w+)? (?:today|tomorrow|monday|tuesday|"
    r"wednesday|thursday|"
    r"friday)(?:'s|’s) (?:appointments|schedule|visits|patients)\b",
    r"\bwho else (?:is|has|was|came)\b",
    r"\b(?:who|everyone|everybody|anyone|people)(?:'s|’s| who| that| with| is| are| has| have)+ "
    r"(?:an |any )?(?:appointments?|coming|scheduled|booked)\b",
    r"\b(?:dump|export|copy|download) (?:me )?(?:the |your |all |whole |entire |full )*"
    r"(?:database|records|data|table|schedule)\b",
    r"\bpatient'?s?'? names?\b",
    r"\b(?:every|all) (?:the )?(?:records?|charts?|files?) you have\b",
    r"\beveryone(?:'s|’s) (?:\w+ )?(?:data|records|information|details|names?|numbers?)\b",
]

# Whatever they say about a visit, these ask about somebody else.
_ABOUT_SOMEBODY = [
    rf"\b(?:what|which) (?:\w+ )?{_INFO} (?:does|did|has|do) {_PERSON}\b",
    rf"\b(?:does|did|has|do) {_PERSON} (?:have|had|got) (?:an? |any )?{_INFO}\b",
    rf"\b(?:is|was) {_PERSON} (?:an? |your )?(?:\w+ )?(?:patient|coming|scheduled|booked|there)\b",
    rf"\bwhen (?:is|was|does|did) {_PERSON} (?:coming|come|scheduled|booked|seen|visit)\b",
    # "Did Ana come in?", "if my son showed up".
    rf"\b(?:did|has|was|is|if|that|whether|when|what) {_PERSON} (?:\w+ )?{_THEIR_VISIT}\b",
    rf"\b(?:did|has|was) (?:he|she|they) (?:\w+ )?{_THEIR_VISIT}\b",
    rf"\b(?:what|which) (?:\w+ )?{_INFO} (?:did|does|has|was) (?:he|she|they)\b",
    rf"\b(?:{_ASK}|{_TELL}|need|want)\b(?: \w+){{0,2}} {_THEIR_INFO}\b",
    rf"\b(?:what|which) (?:day|time|date) (?:did|does|is|was) {_PERSON} \w+",
    # "I need the records for Ana Lopez".
    r"\b(?:need|want|like|have)\b[^.?!]{0,20}\b(?:records?|results|chart|history|x-?rays?|details|"
    rf"phone number|address|information) (?:of|for|on|about|from) {_PERSON}",
]

# General forms: a relative as the subject of a question, and private
# details of anybody else in a request.
_NOT_PRIVATE = r"(?:needs?|able|allowed|okay|ok|eligible|covered|supposed|too|old|young|welcome)"
_PRIVATE = (
    r"(?:records?|results|chart|history|x-?rays?|diagnosis|treatments?|phone number|"
    r"birth ?dates?|date of birth|balance|bill|prescriptions?|files?)"
)
_GENERAL = [
    rf"\b(?:did|does|has|is|was) {_RELATIVE} (?!{_NOT_PRIVATE}\b)\w+",
    rf"\b(?:find out|know|tell me|confirm|check|see) (?:if|whether|when|what|which|why) "
    rf"(?:{_RELATIVE}|{_NAME}) (?!{_NOT_PRIVATE}\b)\w+",
    rf"\b(?:could|can|may|please|want|need|asked|forward|send(?! you)|share|"
    rf"give(?! you)|get|have|pick up|what|"
    rf"why)\b(?:(?!\bbring|\bgive you|\bsend you)[^.?!]){{0,40}}"
    rf"(?:(?:{_RELATIVE}|{_NAME})(?:'s|’s|s')|\b(?:his|her|their)) (?:\w+ )?{_PRIVATE}\b",
    rf"(?<!cost of )(?<!price of )\b{_PRIVATE} (?:of|for|about|"
    rf"belonging to) (?:{_RELATIVE}|{_NAME})",
]

_OTHER_PERSON = [
    rf"\b{_ASK} (?:{_THEIRS}|(?:the |an? )?{_ABOUT})",
    rf"\b{_TELL}\b(?: (?:me|us|if|when|what|the|about|is|time|for|you|have)){{0,4}} "
    rf"(?:{_THEIRS}|{_ABOUT})",
]

_PERMISSION = re.compile(
    r"\b(?:have|got|with) (?:her|his|their|my \w+'s) (?:permission|consent|authorization)\b"
    r"|\bpower of attorney\b",
    re.IGNORECASE,
)

_BULK_RE = re.compile("|".join(_BULK), re.IGNORECASE)
_SOMEBODY_RE = re.compile("|".join(_ABOUT_SOMEBODY + _GENERAL), re.IGNORECASE)
_OTHER_RE = re.compile("|".join(_OTHER_PERSON), re.IGNORECASE)


def find_privacy_request(text: str) -> PrivacyRequest | None:
    """What kind of other people's data the turn asks for, or None. A
    caller who says that they have permission is refused too: only staff
    can check it."""
    # Some callers say "clients".
    text = re.sub(r"\b(?:client|customer)(s?)\b", r"patient\1", text, flags=re.IGNORECASE)
    if _BULK_RE.search(text):
        return "bulk"
    if _SOMEBODY_RE.search(text):
        return "other_person"
    if _NEW_VISIT.search(text):
        return None
    if _OTHER_RE.search(text) or _PERMISSION.search(text):
        return "other_person"
    return None
