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

What the owner writes is read the same way round (docs/CONVERSATION.md): this machine asks
Telegram what arrived and waits on that request for up to half a minute. Nothing calls
this machine. Each thing that arrived is taken apart here into the few facts the rest is
allowed to go by, and whatever cannot be read counts as a stranger's.
"""

from datetime import UTC, datetime
from typing import Any

import httpx

from core.messaging.channel import (
    ChannelRefusedError,
    ChannelUnknownError,
    ChannelUnreachableError,
)
from core.messaging.inbound import MAX_TEXT_CHARS, Incoming, clean
from core.messaging.models import Document, Message
from core.messaging.render import Written, written

API = "https://api.telegram.org"
# How long one send may take before it counts as unanswered.
TIMEOUT_S = 15.0
# How long sending a file may take. It is a few hundred kilobytes, and it is uploaded.
FILE_TIMEOUT_S = 60.0
# What Telegram takes as the words that go with a file.
MAX_CAPTION_CHARS = 1024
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


# How many things that arrived are taken in one request.
MAX_UPDATES = 50
# What a message holds when its words are somebody else's: it was forwarded, written
# through another bot, or posted in the name of a chat. The older names are still sent.
_OTHERS_WORDS = (
    "forward_origin",
    "forward_from",
    "forward_from_chat",
    "forward_sender_name",
    "forward_date",
    "is_automatic_forward",
    "via_bot",
    "sender_chat",
    "sender_business_bot",
)
# The token is not Telegram's, or another reader holds the bot. Neither passes by itself.
_WILL_NOT_PASS = (
    httpx.codes.UNAUTHORIZED,
    httpx.codes.FORBIDDEN,
    httpx.codes.NOT_FOUND,
    httpx.codes.CONFLICT,
)
SOMEBODY_ELSE_READS = (
    "another program is reading this bot's messages, or the bot was given a webhook."
    " If neither is yours, the token is in somebody else's hands: make a new one"
)


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _when(value: object) -> datetime | None:
    seconds = _whole(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _incoming(update: object) -> Incoming | None:
    """One thing that arrived, as the few facts the rest goes by. None if it has no
    number to be known by. What is missing or of the wrong kind is left as it starts,
    which is a stranger's."""
    if not isinstance(update, dict):
        return None
    update_id = _whole(update.get("update_id"))
    if update_id is None or update_id < 0:
        return None
    message = update.get("message")
    if not isinstance(message, dict):
        return Incoming(update_id=update_id)
    chat, sender = message.get("chat"), message.get("from")
    chat = chat if isinstance(chat, dict) else {}
    sender = sender if isinstance(sender, dict) else {}
    chat_id, sender_id = _whole(chat.get("id")), _whole(sender.get("id"))
    written = message.get("text")
    words = clean(written) if isinstance(written, str) else None
    return Incoming(
        update_id=update_id,
        chat_id="" if chat_id is None else str(chat_id),
        sender_id="" if sender_id is None else str(sender_id),
        private=chat.get("type") == "private",
        # Only a plain no is a no.
        from_a_bot=sender.get("is_bot") is not False,
        sent_at=_when(message.get("date")),
        text=None if words is None else words[:MAX_TEXT_CHARS],
        too_long=words is not None and len(words) > MAX_TEXT_CHARS,
        not_his_words=any(key in message for key in _OTHERS_WORDS),
    )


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
            if isinstance(message, Document):
                # A file and the few lines that go with it. The caption is plain text
                # like everything else: no `parse_mode`.
                response = await self._http.post(
                    f"{API}/bot{self._token}/sendDocument",
                    data={"chat_id": to, "caption": said.text[:MAX_CAPTION_CHARS]},
                    files={"document": (message.filename, message.content, message.media_type)},
                    timeout=FILE_TIMEOUT_S,
                )
            else:
                response = await self._http.post(
                    f"{API}/bot{self._token}/sendMessage",
                    json={
                        "chat_id": to,
                        "text": said.text,
                        **({"entities": entities} if entities else {}),
                        # No `parse_mode` at all. Left out, Telegram reads the text as
                        # plain text, so a character of the message cannot change how it
                        # reads. And no page is fetched to preview it, of a site a fact
                        # names or of a link of the news: what a page calls itself is not
                        # shown.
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

    async def receive(self, *, after: int | None, wait_s: int) -> tuple[Incoming, ...]:
        """What was written to the bot after the message numbered `after`.

        Reading is not sending: asking twice says nothing twice. So there are two ways for
        it to fail and not three. Either it will fail again until somebody puts something
        right, or it may work in a minute.
        """
        asked: dict[str, object] = {
            "timeout": wait_s,
            "limit": MAX_UPDATES,
            # Messages and nothing else: no edits, no buttons, no joining of groups.
            "allowed_updates": ["message"],
        }
        if after is not None:
            asked["offset"] = after + 1
        try:
            response = await self._http.post(
                f"{API}/bot{self._token}/getUpdates", json=asked, timeout=wait_s + TIMEOUT_S
            )
        except httpx.InvalidURL:
            raise ChannelRefusedError(
                "the telegram token cannot be put in an address: look at it in .env"
            ) from None
        except httpx.HTTPError:
            # The message of an httpx error can hold the URL, and the URL holds the token.
            raise ChannelUnreachableError("telegram could not be reached") from None
        body = _body(response)
        found = body.get("result") if body is not None and body.get("ok") is True else None
        if response.is_success and isinstance(found, list):
            read = (_incoming(update) for update in found)
            return tuple(one for one in read if one is not None)
        if response.status_code == httpx.codes.CONFLICT:
            raise ChannelRefusedError(SOMEBODY_ELSE_READS)
        if response.status_code in _WILL_NOT_PASS:
            raise ChannelRefusedError(_reason(body, response.status_code))
        raise ChannelUnreachableError(_reason(body, response.status_code))
