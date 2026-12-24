"""The Telegram adapter (docs/MESSAGING.md), with Telegram played by a transport.

Two things are held down here. The token goes in the path of the address and nowhere a
reader could find it. And how a send ended is told four ways and not three: a message
that left and was never answered is not the same as one that never left, because only
the second can be tried again without the risk of saying it twice.
"""

import json
from datetime import date

import httpx
import pytest

from core.messaging.channel import (
    ChannelRefusedError,
    ChannelUnknownError,
    ChannelUnreachableError,
)
from core.messaging.models import Brief, MailLine, News, NewsLine, NewsLink, NewsSection
from integrations.messaging.telegram import TelegramChannel

TOKEN = "1234567890:a-token-that-is-not-one"
CHAT = "1000000001"
BRIEF = Brief(day=date(2026, 12, 21), sorted_today=12, waiting_for_reply=3, urgent=1)


def channel(answer: object, token: str = TOKEN) -> tuple[TelegramChannel, list[httpx.Request]]:
    asked: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        status, body = answer  # type: ignore[misc]
        return httpx.Response(status, json=body)

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return TelegramChannel(http, token), asked


async def test_a_brief_goes_to_the_chat_it_was_given() -> None:
    telegram, asked = channel((200, {"ok": True, "result": {"message_id": 41}}))
    assert await telegram.send(BRIEF, to=CHAT) == "41"
    (request,) = asked
    sent = json.loads(request.content)
    assert sent["chat_id"] == CHAT
    assert "Sorted 12." in sent["text"]


async def test_the_request_holds_what_telegram_documents_and_nothing_else() -> None:
    """The first real send is the first time Telegram reads this request, so it carries
    only what its documentation names. No `parse_mode`, which left out means plain text,
    and the option that switches link previews off under the name it has today."""
    telegram, asked = channel((200, {"ok": True, "result": {"message_id": 1}}))
    await telegram.send(BRIEF, to=CHAT)
    sent = json.loads(asked[0].content)
    assert set(sent) == {"chat_id", "text", "link_preview_options"}
    assert sent["link_preview_options"] == {"is_disabled": True}


async def test_what_can_be_tapped_is_said_beside_the_text_and_counted_as_telegram_counts() -> None:
    """In UTF-16 units: a face or a flag in a headline is two of them, and a link counted
    in characters would sit on the wrong words of every line after it."""
    news = News(
        day=date(2026, 12, 23),
        sections=(
            NewsSection(
                name="world",
                lines=(
                    NewsLine(
                        headline="A \U0001f600 [day](https://no.example) <b>out</b>",
                        outlets=("Alpha",),
                        link="https://alpha.example/a",
                        links=(NewsLink(outlet="Alpha", url="https://alpha.example/a"),),
                    ),
                ),
            ),
        ),
    )
    telegram, asked = channel((200, {"ok": True, "result": {"message_id": 1}}))
    await telegram.send(news, to=CHAT)
    sent = json.loads(asked[0].content)
    assert set(sent) == {"chat_id", "text", "entities", "link_preview_options"}
    assert sent["link_preview_options"] == {"is_disabled": True}
    units = sent["text"].encode("utf-16-le")
    tapped = [
        units[2 * at["offset"] : 2 * (at["offset"] + at["length"])].decode("utf-16-le")
        for at in sent["entities"]
    ]
    assert tapped == ["A \U0001f600 [day](https://no.example) <b>out</b>", "Alpha"]
    assert {(at["type"], at["url"]) for at in sent["entities"]} == {
        ("text_link", "https://alpha.example/a")
    }


async def test_the_site_of_a_sender_is_said_as_code_which_telegram_makes_no_link_of() -> None:
    line = MailLine(name="Acme", site="hiring.example", kind="jobs", at="09:05")
    telegram, asked = channel((200, {"ok": True, "result": {"message_id": 1}}))
    await telegram.send(BRIEF.model_copy(update={"urgent_from": (line,)}), to=CHAT)
    sent = json.loads(asked[0].content)
    (entity,) = sent["entities"]
    assert entity == {
        "type": "code",
        "offset": sent["text"].index("hiring.example"),
        "length": len("hiring.example"),
    }


async def test_the_token_goes_in_the_path_and_nowhere_else() -> None:
    telegram, asked = channel((200, {"ok": True, "result": {"message_id": 1}}))
    await telegram.send(BRIEF, to=CHAT)
    (request,) = asked
    assert request.url.path == f"/bot{TOKEN}/sendMessage"
    assert TOKEN not in request.content.decode()
    assert TOKEN not in str(request.headers)


async def test_a_chat_the_owner_never_started_is_refused_in_the_providers_words() -> None:
    telegram, _ = channel((403, {"ok": False, "description": "Forbidden: bot was blocked"}))
    with pytest.raises(ChannelRefusedError) as refusal:
        await telegram.send(BRIEF, to=CHAT)
    assert "Forbidden: bot was blocked" in str(refusal.value)


async def test_a_token_that_is_not_accepted_is_a_refusal_and_not_a_retry() -> None:
    telegram, _ = channel((401, {"ok": False, "description": "Unauthorized"}))
    with pytest.raises(ChannelRefusedError):
        await telegram.send(BRIEF, to=CHAT)


@pytest.mark.parametrize("status", [429, 503])
async def test_a_provider_that_says_not_now_carried_nothing(status: int) -> None:
    telegram, _ = channel((status, {"ok": False, "description": "later"}))
    with pytest.raises(ChannelUnreachableError) as away:
        await telegram.send(BRIEF, to=CHAT)
    assert str(away.value) == "later"


@pytest.mark.parametrize("status", [500, 502, 504])
async def test_a_provider_that_broke_while_answering_may_have_carried_it(status: int) -> None:
    # Something behind the door may have acted on the request before the answer was
    # lost. Calling this unreachable would be saying nothing was carried, on a guess.
    telegram, _ = channel((status, {"ok": False, "description": "Internal Server Error"}))
    with pytest.raises(ChannelUnknownError):
        await telegram.send(BRIEF, to=CHAT)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError(f"failed to connect to {TOKEN}"),
        httpx.ConnectTimeout(f"timed out connecting to {TOKEN}"),
        httpx.PoolTimeout(f"no connection free for {TOKEN}"),
        httpx.ProxyError(f"the proxy refused {TOKEN}"),
    ],
)
async def test_a_request_that_never_left_says_so_without_its_url(failure: Exception) -> None:
    # The message of an httpx error holds the URL, and the URL holds the token.
    telegram, _ = channel(failure)
    with pytest.raises(ChannelUnreachableError) as away:
        await telegram.send(BRIEF, to=CHAT)
    assert TOKEN not in str(away.value)
    assert str(away.value) == "telegram could not be reached"
    assert away.value.__cause__ is None


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout(f"no answer from {TOKEN}"),
        httpx.WriteTimeout(f"still writing to {TOKEN}"),
        httpx.ReadError(f"the connection to {TOKEN} was cut"),
        httpx.RemoteProtocolError(f"{TOKEN} hung up"),
    ],
)
async def test_a_request_that_left_and_was_never_answered_is_not_called_unreachable(
    failure: Exception,
) -> None:
    """The message may have arrived. Unreachable would say it did not, and that is the
    one mistake that lets a message be said twice."""
    telegram, _ = channel(failure)
    with pytest.raises(ChannelUnknownError) as unknown:
        await telegram.send(BRIEF, to=CHAT)
    assert TOKEN not in str(unknown.value)
    assert unknown.value.__cause__ is None


async def test_a_token_with_a_stray_character_is_refused_in_words_and_not_a_crash() -> None:
    # A line ending left on the token by the file it was pasted into. httpx will not
    # build the address, and that failure is not one of its request errors.
    telegram, asked = channel((200, {"ok": True}), token=TOKEN + "\r")
    with pytest.raises(ChannelRefusedError) as refusal:
        await telegram.send(BRIEF, to=CHAT)
    assert asked == []
    assert "token" in str(refusal.value)
    assert TOKEN not in str(refusal.value)
    assert refusal.value.__cause__ is None


async def test_an_answer_that_is_not_json_is_refused_without_breaking() -> None:
    telegram, _ = channel(httpx.Response(400, text="<html>no</html>"))
    with pytest.raises(ChannelRefusedError) as refusal:
        await telegram.send(BRIEF, to=CHAT)
    assert str(refusal.value) == "http 400"


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>fine</html>"),
        httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"}),
        httpx.Response(200, json=["ok"]),
        httpx.Response(200, json={"result": {"message_id": 7}}),
    ],
)
async def test_a_yes_that_cannot_be_read_is_not_known_and_not_a_refusal(
    answer: httpx.Response,
) -> None:
    # Telegram answered with success and not in the shape its API answers in. The
    # message very likely arrived; what is on record must not say it was refused.
    telegram, _ = channel(answer)
    with pytest.raises(ChannelUnknownError):
        await telegram.send(BRIEF, to=CHAT)


async def test_a_no_inside_a_success_is_still_a_no() -> None:
    telegram, _ = channel((200, {"ok": False, "description": "Bad Request: chat not found"}))
    with pytest.raises(ChannelRefusedError) as refusal:
        await telegram.send(BRIEF, to=CHAT)
    assert str(refusal.value) == "Bad Request: chat not found"


async def test_an_answer_without_an_id_is_still_a_send() -> None:
    telegram, _ = channel((200, {"ok": True}))
    assert await telegram.send(BRIEF, to=CHAT) == ""


async def test_a_long_reason_is_cut_to_what_the_record_keeps() -> None:
    telegram, _ = channel((400, {"ok": False, "description": "x" * 5000}))
    with pytest.raises(ChannelRefusedError) as refusal:
        await telegram.send(BRIEF, to=CHAT)
    assert len(str(refusal.value)) == 200
