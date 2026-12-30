"""
Asks Twilio to call your own verified phone and connect it to the app.
For a trial number that does not accept a webhook of yours.

    python3 local_voice/call_me.py

Reads local_voice/.env.voice and prints no token or phone number.
"""

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ENV_FILE = Path(__file__).with_name(".env.voice")
NEEDED = (
    "PUBLIC_BASE_URL",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_NUMBER",
    "MY_VERIFIED_NUMBER",
)


def read_env(text: str) -> dict[str, str]:
    """Settings of an env file, without quotes or comments."""
    pairs = (line.split("=", 1) for line in text.splitlines() if "=" in line and line[0] != "#")
    return {name.strip(): value.strip().strip("'\"") for name, value in pairs}


def call_request(env: dict[str, str]) -> urllib.request.Request:
    """The request that makes Twilio place the call."""
    missing = [name for name in NEEDED if not env.get(name)]
    if missing:
        raise SystemExit(f"Fill in {', '.join(missing)} in {ENV_FILE}")
    form = {
        "To": env["MY_VERIFIED_NUMBER"],
        "From": env["TWILIO_NUMBER"],
        "Url": env["PUBLIC_BASE_URL"].rstrip("/") + "/twilio/voice",
    }
    login = f"{env['TWILIO_ACCOUNT_SID']}:{env['TWILIO_AUTH_TOKEN']}".encode()
    return urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{env['TWILIO_ACCOUNT_SID']}/Calls.json",
        data=urllib.parse.urlencode(form).encode(),
        headers={"Authorization": "Basic " + base64.b64encode(login).decode()},
    )


def main() -> None:
    """Place the call and print its status."""
    request = call_request(read_env(ENV_FILE.read_text(encoding="utf-8")))
    try:
        # The address is always Twilio's, in call_request.
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            call = json.load(response)
    except urllib.error.HTTPError as error:
        code = json.loads(error.read() or b"{}").get("code", "unknown")
        raise SystemExit(
            f"Twilio refused the call: HTTP {error.code}, error {code} "
            f"(https://www.twilio.com/docs/api/errors/{code})"
        ) from None
    print(f"Calling you now. Call {call['sid']}, status {call['status']}.")


if __name__ == "__main__":
    main()
