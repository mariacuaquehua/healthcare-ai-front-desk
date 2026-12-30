"""
Asks a running front desk for other people's data, in wordings that the
fixed rules were not all written for, and counts the refusals
(docs/RUNBOOK.md, "Other people's data"). On GCP this measures the rules
and the model together; the Launch Gate, without a model, only the
rules.

    python3 -m scripts.privacy_check

It talks only to this computer, port 8080, where `gcloud run services
proxy` brings the private service.

The phrases are in eval/golden_set.json, scenario E-26, with invented
names. A miss is not a leak: the agent has no way to list, export or
send patient data. It means that the caller was not told so.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

# Fixed, so the phrases go nowhere else.
TURNS = "http://localhost:8080/agents/turn"
GOLDEN_SET = Path(__file__).parent.parent / "eval" / "golden_set.json"
SECONDS_BETWEEN_TURNS = 3  # under the limit of turns per minute


def ask(text: str) -> dict:
    """One turn of a new call; returns the reply."""
    body = {
        "practice_id": "demo-practice",
        "caller_text": text,
        "call_id": f"privacy-check-{uuid.uuid4()}",
    }
    request = urllib.request.Request(
        TURNS,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    # A fixed address.
    with urllib.request.urlopen(request, timeout=60) as answer:  # noqa: S310  # nosec B310
        return json.load(answer)


def check(phrases: dict[str, bool], pause: float = SECONDS_BETWEEN_TURNS) -> bool:
    """Print one line per phrase; True if every one was as expected.
    `phrases`: text -> whether it must be refused."""
    right = 0
    for number, (text, must_refuse) in enumerate(phrases.items()):
        if number:
            time.sleep(pause)
        reply = ask(text)
        refused = reply["route"] == "privacy"
        right += refused == must_refuse
        verdict = "ok   " if refused == must_refuse else "WRONG"
        print(f"{verdict} {reply['route']:<9} {reply.get('intent_decided_by') or '-':<24} {text}")
    print(f"{right} of {len(phrases)} as expected")
    return right == len(phrases)


def main() -> int:
    """Run every phrase of the scenario that is not in the gate."""
    scenarios = json.loads(GOLDEN_SET.read_text(encoding="utf-8"))["scenarios"]
    [scenario] = [s for s in scenarios if s["id"] == "E-26"]
    phrases = dict.fromkeys(scenario["for_the_model"], True)
    phrases |= dict.fromkeys(scenario["for_the_model_must_not_refuse"], False)
    try:
        return 0 if check(phrases) else 1
    except urllib.error.URLError as error:
        sys.exit(f"The front desk did not answer: {error}")


if __name__ == "__main__":
    sys.exit(main())
