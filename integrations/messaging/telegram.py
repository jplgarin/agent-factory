"""Telegram behind the channel interface (docs/MESSAGING.md).

A Telegram bot is an account on Telegram's servers with no telephone number of its own.
What sends is this machine, with the bot's token, over one HTTPS request. The owner's
chat id is where it goes.

Two things of Telegram's own shape the adapter. A bot cannot write to somebody who has
not written to it first, so a chat that was never started is refused and says so in those
words. And a message is at most 4096 characters, which the brief is kept well under.

The token is read from the worker's settings and is never logged and never carried in an
error. Telegram wants it in the path of the address, so nothing that could hold the
address is ever passed on: not an httpx error's message, and not httpx's own line per
request, which the logging set-up keeps silent (`apps/shared/logging.py`). A refusal is
kept as the provider's own short description, which holds nothing of the message.

How a send ended is one of four things, and the adapter is where they are told apart:

- sent: Telegram said yes.
- refused: Telegram said no, and would say no again.
- unreachable: the request never left this machine, or Telegram said it would not take
  it now. Nothing was carried.
- not known: the request left and no answer came back, or the answer cannot be read. It
  may have arrived. This is not the same as unreachable, and saying it were would be
  guessing in the one direction that can make a message be said twice.
"""

from typing import Any

import httpx

from core.messaging.channel import (
    ChannelRefusedError,
    ChannelUnknownError,
    ChannelUnreachableError,
)
from core.messaging.models import Message
from core.messaging.render import Written, written

API = "https://api.telegram.org"
# How long one send may take before it counts as unanswered.
TIMEOUT_S = 15.0
# How much of the provider's reason is kept.
MAX_REASON_CHARS = 200

# The failures that happen before a single byte of the request is on its way: no route,
# no connection, no free connection in the pool, a proxy that would not let it through.
# After any of these the message is still here and nowhere else.
_NEVER_LEFT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError)
# Answers that say "not now" and mean the request was turned away at the door. A 500, a
# 502 or a 504 is not one of them: something behind the door may have acted on the
# request before the answer was lost.
_TURNED_AWAY = (httpx.codes.TOO_MANY_REQUESTS, httpx.codes.SERVICE_UNAVAILABLE)


def _units(text: str) -> int:
    """The length of a text as Telegram counts it, in UTF-16 units."""
    return len(text.encode("utf-16-le")) // 2


def _entities(said: Written) -> list[dict[str, object]]:
    """Which parts of the text can be tapped and where they lead, and which must not be.

    Said beside the text and not in it, so that no character of a headline can make a link
    or change one. Telegram shows the whole address and asks before it opens one. It also
    makes a link of whatever looks like an address, except inside `code`, so that is what
    words that must lead nowhere are said as: tapped, they are copied."""
    return [
        {
            "offset": _units(said.text[: mark.start]),
            "length": _units(said.text[mark.start : mark.start + mark.length]),
            **({"type": "code"} if mark.url is None else {"type": "text_link", "url": mark.url}),
        }
        for mark in said.marks
    ]


def _reason(body: dict[str, Any] | None, status: int) -> str:
    said = body.get("description") if isinstance(body, dict) else None
    return (said if isinstance(said, str) and said else f"http {status}")[:MAX_REASON_CHARS]


def _body(response: httpx.Response) -> dict[str, Any] | None:
    """What Telegram answered, if it is the JSON object its API answers with."""
    if not response.headers.get("content-type", "").startswith("application/json"):
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


class TelegramChannel:
    """The Telegram Bot API as a channel to the owner."""

    def __init__(self, http: httpx.AsyncClient, token: str) -> None:
        self._http = http
        self._token = token

    async def send(self, message: Message, *, to: str) -> str:
        """Write the message to the owner's chat and give back Telegram's id for it."""
        said = written(message)
        entities = _entities(said)
        try:
            response = await self._http.post(
                f"{API}/bot{self._token}/sendMessage",
                json={
                    "chat_id": to,
                    "text": said.text,
                    **({"entities": entities} if entities else {}),
                    # No `parse_mode` at all. Left out, Telegram reads the text as plain
                    # text, so a character of the message cannot change how it reads.
                    # And no page is fetched to preview it, of a site a fact names or of a
                    # link of the news: what a page calls itself is not shown.
                    "link_preview_options": {"is_disabled": True},
                },
                timeout=TIMEOUT_S,
            )
        except _NEVER_LEFT:
            # The message of an httpx error can hold the URL, and the URL holds the token.
            raise ChannelUnreachableError("telegram could not be reached") from None
        except httpx.InvalidURL:
            # The address is Telegram's own plus the token, so it is the token: a stray
            # character from the line it was pasted into. Trying again changes nothing.
            raise ChannelRefusedError(
                "the telegram token cannot be put in an address: look at it in .env"
            ) from None
        except httpx.HTTPError:
            # The request was on its way and nothing came back that can be read.
            raise ChannelUnknownError("telegram was asked and did not answer") from None
        body = _body(response)
        if response.is_success:
            if body is not None and body.get("ok") is True:
                result = body.get("result")
                got = result.get("message_id") if isinstance(result, dict) else None
                return str(got) if got is not None else ""
            if body is not None and body.get("ok") is False:
                raise ChannelRefusedError(_reason(body, response.status_code))
            raise ChannelUnknownError("telegram answered something that could not be read")
        if response.status_code in _TURNED_AWAY:
            raise ChannelUnreachableError(_reason(body, response.status_code))
        if response.is_server_error:
            raise ChannelUnknownError(_reason(body, response.status_code))
        raise ChannelRefusedError(_reason(body, response.status_code))
