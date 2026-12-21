import json
from datetime import date

import httpx
import pytest

from core.messaging.channel import ChannelRefusedError, ChannelUnreachableError
from core.messaging.models import Brief
from integrations.messaging.telegram import TelegramChannel

TOKEN = "1234567890:a-token-that-is-not-one"
CHAT = "1000000001"
BRIEF = Brief(day=date(2026, 12, 21), sorted_today=12, waiting_for_reply=3, urgent=1)


def channel(answer: object) -> tuple[TelegramChannel, list[httpx.Request]]:
    asked: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer  # type: ignore[misc]
        return httpx.Response(status, json=body)

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return TelegramChannel(http, TOKEN), asked


async def test_a_brief_goes_to_the_chat_it_was_given() -> None:
    telegram, asked = channel((200, {"ok": True, "result": {"message_id": 41}}))
    assert await telegram.send(BRIEF, to=CHAT) == "41"
    (request,) = asked
    sent = json.loads(request.content)
    assert sent["chat_id"] == CHAT
    assert "Sorted 12." in sent["text"]
    # Telegram is told to read no mark-up, so a character of its own cannot change how
    # the message reads.
    assert sent["parse_mode"] is None


async def test_the_token_goes_in_the_path_and_nowhere_else() -> None:
    telegram, asked = channel((200, {"ok": True, "result": {"message_id": 1}}))
    await telegram.send(BRIEF, to=CHAT)
    (request,) = asked
    assert request.url.path == f"/bot{TOKEN}/sendMessage"
    assert TOKEN not in request.content.decode()


async def test_a_chat_the_owner_never_started_is_refused_in_the_providers_words() -> None:
    telegram, _ = channel((403, {"ok": False, "description": "Forbidden: bot was blocked"}))
    with pytest.raises(ChannelRefusedError) as refusal:
        await telegram.send(BRIEF, to=CHAT)
    assert "Forbidden: bot was blocked" in str(refusal.value)


async def test_a_token_that_is_not_accepted_is_a_refusal_and_not_a_retry() -> None:
    telegram, _ = channel((401, {"ok": False, "description": "Unauthorized"}))
    with pytest.raises(ChannelRefusedError):
        await telegram.send(BRIEF, to=CHAT)


@pytest.mark.parametrize("status", [429, 500, 502, 503])
async def test_a_provider_that_is_busy_or_broken_may_be_tried_again(status: int) -> None:
    telegram, _ = channel((status, {"ok": False, "description": "later"}))
    with pytest.raises(ChannelUnreachableError):
        await telegram.send(BRIEF, to=CHAT)


async def test_a_provider_that_cannot_be_reached_says_so_without_its_url() -> None:
    # The message of an httpx error holds the URL, and the URL holds the token.
    telegram, _ = channel(httpx.ConnectError(f"failed to connect to {TOKEN}"))
    with pytest.raises(ChannelUnreachableError) as away:
        await telegram.send(BRIEF, to=CHAT)
    assert TOKEN not in str(away.value)
    assert str(away.value) == "telegram could not be reached"


async def test_an_answer_that_is_not_json_is_refused_without_breaking() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="<html>no</html>")

    telegram = TelegramChannel(httpx.AsyncClient(transport=httpx.MockTransport(respond)), TOKEN)
    with pytest.raises(ChannelRefusedError) as refusal:
        await telegram.send(BRIEF, to=CHAT)
    assert str(refusal.value) == "http 400"


async def test_an_answer_without_an_id_is_still_a_send() -> None:
    telegram, _ = channel((200, {"ok": True}))
    assert await telegram.send(BRIEF, to=CHAT) == ""
