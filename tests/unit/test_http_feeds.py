"""Feeds over HTTPS (docs/NEWS.md), with the web played by a transport.

What these hold down: a feed is followed to another address of its own site and nowhere
else, a document is read up to a size, and every way of failing is a fixed word."""

from collections.abc import Callable

import httpx
import pytest

from integrations.news.http_feeds import MAX_BYTES, MAX_HOPS, HttpFeeds

FEED = "https://www.alpha.example/rss"
Handler = Callable[[httpx.Request], httpx.Response]


def feeds(handler: Handler) -> tuple[HttpFeeds, list[httpx.Request]]:
    asked: list[httpx.Request] = []

    def seen(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return handler(request)

    return HttpFeeds(httpx.AsyncClient(transport=httpx.MockTransport(seen))), asked


def moved(to: str) -> httpx.Response:
    return httpx.Response(301, headers={"location": to})


async def test_a_feed_is_asked_for_plainly_and_given_back_as_it_came() -> None:
    reader, asked = feeds(lambda _: httpx.Response(200, content=b"<rss/>"))
    fetched = await reader.read(FEED)
    assert (fetched.body, fetched.problem) == (b"<rss/>", None)
    (request,) = asked
    assert (request.method, str(request.url)) == ("GET", FEED)
    assert "personal feed reader" in request.headers["user-agent"]
    assert "cookie" not in request.headers
    assert "authorization" not in request.headers


async def test_a_feed_is_followed_to_another_address_of_its_own_site() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.alpha.example":
            return moved("https://feeds.alpha.example/new")
        return httpx.Response(200, content=b"<rss/>")

    reader, asked = feeds(handler)
    assert (await reader.read(FEED)).body == b"<rss/>"
    assert [str(request.url) for request in asked] == [FEED, "https://feeds.alpha.example/new"]


@pytest.mark.parametrize(
    "to",
    [
        "https://evil.example/rss",
        "http://www.alpha.example/rss",
        "https://127.0.0.1/admin",
        "https://www.alpha.example:8443/rss",
        "file:///etc/passwd",
        "https://www.alpha.example/" + "a" * 600,
    ],
)
async def test_a_feed_cannot_send_the_reader_anywhere_else(to: str) -> None:
    reader, asked = feeds(lambda _: moved(to))
    fetched = await reader.read(FEED)
    assert (fetched.body, fetched.problem) == (None, "moved_elsewhere")
    assert len(asked) == 1


async def test_a_feed_that_keeps_moving_is_given_up() -> None:
    reader, asked = feeds(lambda request: moved(f"{request.url}x"))
    assert (await reader.read(FEED)).problem == "moved_too_often"
    assert len(asked) == MAX_HOPS + 1


async def test_a_document_is_read_up_to_a_size_and_no_further() -> None:
    reader, _ = feeds(lambda _: httpx.Response(200, content=b"x" * (MAX_BYTES + 1)))
    assert (await reader.read(FEED)).problem == "too_large"
    reader, _ = feeds(lambda _: httpx.Response(200, content=b"x" * MAX_BYTES))
    assert (await reader.read(FEED)).problem is None


async def test_every_way_of_failing_is_a_fixed_word() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("secret detail", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret detail", request=request)

    for handler, problem in [
        (lambda _: httpx.Response(404), "http_404"),
        (lambda _: httpx.Response(403, content=b"go away"), "http_403"),
        (timeout, "timed_out"),
        (refused, "unreachable"),
    ]:
        reader, _ = feeds(handler)
        fetched = await reader.read(FEED)
        assert (fetched.body, fetched.problem) == (None, problem)
