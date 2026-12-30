"""
Prints the address for Twilio's "Custom TwiML URL", with the secret key
that a trial account needs (ADR-053). Treat the address like a password.

    docker run --rm -i -e TWILIO_AUTH_TOKEN <image> \\
        python - <webhook> < local_voice/webhook_url.py
"""

import os
import sys

from src.app.config import Settings
from src.app.twilio_channels import twilio_url

PATH = "/twilio/voice"


def main() -> None:
    """Add the key to the address that Terraform prints."""
    if len(sys.argv) != 2 or not os.environ.get("TWILIO_AUTH_TOKEN"):
        raise SystemExit(__doc__)
    settings = Settings(
        public_base_url=sys.argv[1].removesuffix(PATH),
        twilio_only=True,
        twilio_webhook_key_enabled=True,
    )
    print(twilio_url(settings, PATH))


if __name__ == "__main__":
    main()
