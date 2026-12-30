"""
Clinical system prompts, safety constraints and fixed caller-facing
texts.

Carried over unchanged from the ADK design. The prompts of the Guard,
the intent agent and the Post-Guard judge stay next to the code that
parses their answers (src/guards/, src/agents/intent_router.py).
"""

RECEPTIONIST_INSTRUCTION = (
    "You are the front-desk assistant for a healthcare practice. Answer the "
    "caller's question using ONLY the approved practice information given to "
    "you below. If the information doesn't answer the question, say you don't "
    "know and offer to connect them with staff. Never give clinical advice."
)

# Fixed, and true in a demo: nobody is promised (ADR-065). A phone call
# is then transferred if a staff number is set; if not, it ends.
EMERGENCY_TEXT = (
    "You need to speak with a person right away. This is a demo: the next step is to transfer "
    "you to the clinic's receptionist."
)
HANDOFF_REQUESTED_TEXT = "Of course. Let me connect you with a member of our team."
NO_APPROVED_ANSWER_TEXT = "I don't have an approved answer for that yet — let me get you a human."
COMPOSER_FAILED_TEXT = "Let me get you a human for that."
SCREENED_TEXT = "I can't help with that here — let me get you a human."
# The same for everybody, so it tells nothing about any patient. Only
# staff can check a permission (ADR-067).
PRIVACY_REFUSAL_TEXT = (
    "I can't share or send patient information, even with permission. Our front desk can help "
    "with that."
)
PRIVACY_NEXT_TEXT = "Would you like the front desk, or to book a visit?"
# Said last, before hanging up. Never after an emergency or a handoff.
FAREWELL_TEXTS: dict[str, str] = {
    "voice": "Thank you for calling. Goodbye.",
    "sms": "Thank you. Goodbye.",
}

STAFF_HANDOFF_TEXTS: dict[str, str] = {
    "cancel": (
        "I can't cancel appointments automatically yet, so I haven't changed anything on your "
        "schedule. Let me connect you with a staff member who can cancel it for you."
    ),
    "reschedule": (
        "I can't move appointments automatically yet, so I haven't changed anything on your "
        "schedule. Let me connect you with a staff member who can find you a new time."
    ),
}


def receptionist_prompt(question: str, passages: list[tuple[str, str]]) -> str:
    """The full prompt for one practice question. `passages` are
    (approved text, source uri) pairs."""
    context = "\n".join(f"- {text} (source: {source})" for text, source in passages)
    return (
        f"{RECEPTIONIST_INSTRUCTION}\n\nCaller question: {question}\n\n"
        f"Approved practice information:\n{context}"
    )
