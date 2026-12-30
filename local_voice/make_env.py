"""
Writes local_voice/.env.voice: the settings of the deployed Cloud Run
service, plus the Twilio ones to fill in by hand.

    gcloud run services describe <SERVICE> --region us-central1 \\
        --format=json | python3 local_voice/make_env.py

Secrets are not copied: Cloud Run gives only a reference to them. The
file is ignored by version control and readable only by its owner. An
existing file is never replaced, because it may hold the Twilio token.
"""

import json
import os
import sys
from pathlib import Path

ENV_FILE = Path(__file__).with_name(".env.voice")
BY_HAND = """
# --- Fill in by hand ---
# Address printed by the tunnel; it changes on every restart.
PUBLIC_BASE_URL=''
TWILIO_AUTH_TOKEN=''
TWILIO_VOICE_MODE='gather'
# Only for call_me.py (Twilio calls you). Numbers like +15551234567.
TWILIO_ACCOUNT_SID=''
TWILIO_NUMBER=''
MY_VERIFIED_NUMBER=''
"""
NOT_COPIED = ("PUBLIC_BASE_URL", "STAFF_PHONE_NUMBER", "TWILIO_")


def env_lines(service: dict) -> list[str]:
    """NAME='value' for each plain setting of the service."""
    container = service["spec"]["template"]["spec"]["containers"][0]
    return [
        f"{item['name']}='{item['value']}'"
        for item in container.get("env", [])
        if item.get("value") and not item["name"].startswith(NOT_COPIED)
    ]


def main() -> None:
    """Read the service from stdin and write the file."""
    lines = env_lines(json.load(sys.stdin))
    try:
        descriptor = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit(f"{ENV_FILE} already exists. Edit it, or delete it first.") from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write("\n".join(lines) + "\n" + BY_HAND)
    print(f"Wrote {len(lines)} settings to {ENV_FILE}. Now fill in the Twilio ones.")


if __name__ == "__main__":
    main()
