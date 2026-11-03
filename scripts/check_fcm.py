"""Check that the Firebase service account works, without needing a device.

    python -m uv run python -m scripts.check_fcm path/to/service-account.json [DEVICE_TOKEN]

Signs in to Google with the key and asks FCM to send a message to a deliberately fake device token.
FCM rejects the fake token; HOW it rejects it tells us whether our credentials and the FCM API are
fine: a "token not valid" answer means we got through, a "forbidden" or "unauthenticated" answer
means we did not. With a real DEVICE_TOKEN it sends a real test notification instead.
Never prints the key.
"""

import asyncio
import json
import selectors
import sys
from pathlib import Path

from app.platform.push import (
    FcmPushSender,
    InvalidTokenError,
    PermanentPushError,
    PushMessage,
    TransientPushError,
)


async def main(account: dict[str, str], device_token: str | None) -> int:
    print(f"project: {account['project_id']}  account: {account['client_email']}")
    sender = FcmPushSender(account)
    real = device_token is not None
    message = PushMessage(
        token=device_token or "fake-device-token-for-credential-check-0000000000",
        title="Shikshag test",
        body="If you can read this, push notifications work.",
        data={"type": "test"},
    )
    try:
        await sender.send(message)
    except InvalidTokenError:
        print("OK: Google accepted our credentials; FCM says that device token is not registered.")
        return 0
    except PermanentPushError as exc:
        print(f"OK (credentials work): FCM rejected the fake token: {exc}")
        return 0
    except TransientPushError as exc:
        print(f"PROBLEM: could not get through to FCM: {exc}")
        print("Check that the Firebase Cloud Messaging API (V1) is enabled for the project and")
        print("that the service account is allowed to send (role: Firebase Cloud Messaging Admin).")
        return 1
    print("SENT: FCM accepted the message." if real else "UNEXPECTED: FCM accepted a fake token.")
    return 0 if real else 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    sys.exit(
        asyncio.run(
            main(
                json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")),
                sys.argv[2] if len(sys.argv) > 2 else None,
            ),
            loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
        )
    )
