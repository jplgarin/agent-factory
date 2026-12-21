"""Telegram behind the channel interface (docs/MESSAGING.md).

A Telegram bot is an account on Telegram's servers with no telephone number of its own.
What sends is this machine, with the bot's token, over one HTTPS request. The owner's
chat id is where it goes.

Two things of Telegram's own shape the adapter. A bot cannot write to somebody who has
not written to it first, so a chat that was never started is refused and says so in those
words. And a message is at most 4096 characters, which the brief is kept well under.

The token is read from the worker's settings and is never logged, never put in a URL that
is logged, and never carried in an error. A refusal is kept as the provider's own short
description, which holds nothing of the message.
"""

from typing import Any

import httpx

from core.messaging.channel import ChannelRefusedError, ChannelUnreachableError
from core.messaging.models import Brief
from core.messaging.render import written_message

API = "https://api.telegram.org"
# How long one send may take before it counts as unreachable.
TIMEOUT_S = 15.0
# How much of the provider's reason is kept.
MAX_REASON_CHARS = 200


def _reason(body: dict[str, Any] | None, status: int) -> str:
    said = body.get("description") if isinstance(body, dict) else None
    return (said if isinstance(said, str) and said else f"http {status}")[:MAX_REASON_CHARS]


class TelegramChannel:
    """The Telegram Bot API as a channel to the owner."""

    def __init__(self, http: httpx.AsyncClient, token: str) -> None:
        self._http = http
        self._token = token

    async def send(self, brief: Brief, *, to: str) -> str:
        """Write the brief to the owner's chat and give back Telegram's id for it."""
        try:
            response = await self._http.post(
                f"{API}/bot{self._token}/sendMessage",
                json={
                    "chat_id": to,
                    "text": written_message(brief),
                    # The brief is the system's own words and carries no mark-up. Telling
                    # Telegram to read none means a character of its own cannot change how
                    # the message reads.
                    "parse_mode": None,
                    "disable_web_page_preview": True,
                },
                timeout=TIMEOUT_S,
            )
        except httpx.HTTPError:
            # The message of an httpx error can hold the URL, and the URL holds the token.
            raise ChannelUnreachableError("telegram could not be reached") from None
        body = (
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else None
        )
        if response.status_code == httpx.codes.OK and isinstance(body, dict) and body.get("ok"):
            result = body.get("result")
            got = result.get("message_id") if isinstance(result, dict) else None
            return str(got) if got is not None else ""
        if response.status_code in (httpx.codes.TOO_MANY_REQUESTS,) or response.status_code >= 500:
            raise ChannelUnreachableError(_reason(body, response.status_code))
        raise ChannelRefusedError(_reason(body, response.status_code))
