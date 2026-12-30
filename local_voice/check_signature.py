"""
Sends the voice service a request signed like Twilio's, to check that
the deployed app accepts a valid signature.

    docker run --rm -i -e TWILIO_AUTH_TOKEN <image> \\
        python - <webhook> < local_voice/check_signature.py

It signs with Twilio's own library, which the image has, and reads
TWILIO_AUTH_TOKEN from the environment. It uses a fictional phone, so a
correct answer is a rejected call (HTTP 200 with <Reject/>). Prints no
token or signature.
"""

import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from twilio.request_validator import RequestValidator

# A stopped service starts with the first request, which can take over
# 30 seconds.
START_SECONDS = 120
FORM = {"CallSid": "CA" + "0" * 32, "From": "+15550000000", "To": "+15550000001"}


def send(url: str, headers: dict[str, str]) -> tuple[int, str]:
    """
    POST the form; returns the status and the body.

    Only https: the address can carry the webhook's key.
    """
    if urllib.parse.urlsplit(url).scheme != "https":
        raise SystemExit("The address must start with https://")
    data = urllib.parse.urlencode(FORM).encode()
    try:
        # Typed by whoever runs this script, https only, and the token
        # is never sent.
        request = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(  # nosec B310
            request,  # nosemgrep: outside-data-in-address
            timeout=START_SECONDS,
        ) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, ""
    except (TimeoutError, urllib.error.URLError) as error:
        reason = getattr(error, "reason", error)
        raise SystemExit(f"No answer from the service: {reason}. Check its logs.") from None


def main() -> None:
    """Send one signed and one unsigned request."""
    if len(sys.argv) != 2 or not os.environ.get("TWILIO_AUTH_TOKEN"):
        raise SystemExit(__doc__)
    url = sys.argv[1]
    signature = RequestValidator(os.environ["TWILIO_AUTH_TOKEN"]).compute_signature(url, FORM)
    status, body = send(url, {"X-Twilio-Signature": signature})
    print(f"signed:   {status} {'<Reject/>' if '<Reject/>' in body else ''}")
    print(f"unsigned: {send(url, {})[0]}")


if __name__ == "__main__":
    main()
