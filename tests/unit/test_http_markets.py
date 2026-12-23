"""Where the markets are read from (docs/MARKETS.md), with the web played by a transport.

What these hold down: each document has its one address, a key goes to its own source and
to nobody else, and nothing that comes back holds one."""

from collections.abc import Callable
from datetime import UTC, datetime

import httpx
from pydantic import SecretStr

from core.markets.models import Doc, Source
from core.markets.sources import NO_KEY
from integrations.markets.sources import MAX_BYTES, HttpMarkets

KEYS = {
    source: f"{source.value}-key-0123456789" for source in (Source.EODHD, Source.FRED, Source.EIA)
}
HOSTS = {
    Source.EODHD: "eodhd.com",
    Source.FRED: "api.stlouisfed.org",
    Source.EIA: "api.eia.gov",
    Source.ECB: "www.ecb.europa.eu",
    Source.BDE: "www.bde.es",
    Source.NBP: "api.nbp.pl",
    Source.KRAKEN: "api.kraken.com",
    Source.COINBASE: "api.exchange.coinbase.com",
}
Handler = Callable[[httpx.Request], httpx.Response]


def markets(handler: Handler, *without: Source) -> tuple[HttpMarkets, list[httpx.Request]]:
    asked: list[httpx.Request] = []

    def seen(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return handler(request)

    keys = {source: SecretStr(key) for source, key in KEYS.items() if source not in without}
    http = httpx.AsyncClient(transport=httpx.MockTransport(seen))
    now = datetime(2030, 1, 24, 8, 30, tzinfo=UTC)
    return HttpMarkets(http, {**dict.fromkeys(KEYS), **keys}, now=lambda: now), asked


async def test_each_document_is_asked_of_its_own_source_with_its_own_key_or_none() -> None:
    reader, asked = markets(lambda _: httpx.Response(200, content=b"[]"))
    for doc in Doc:
        assert (await reader.read(doc)).body == b"[]"
        request = asked[-1]
        assert (request.method, request.url.scheme) == ("GET", "https")
        assert request.url.host == HOSTS[doc.source]
        held = {source for source, key in KEYS.items() if key in str(request.url)}
        assert held == ({doc.source} if doc.source in KEYS else set())
        assert "authorization" not in request.headers
    assert len({str(request.url) for request in asked}) == len(Doc)


async def test_only_the_eia_is_told_where_this_program_can_be_read_about() -> None:
    """It refuses a program that gives only its name. The address is the owner's public
    repository, so nobody is told it who does not ask for it."""
    reader, asked = markets(lambda _: httpx.Response(200))
    for doc in Doc:
        await reader.read(doc)
        said = asked[-1].headers["user-agent"]
        assert said.startswith("agent-factory/1.0 (")
        assert ("+https://github.com/" in said) is (doc.source is Source.EIA)


async def test_only_the_last_weeks_are_asked_for() -> None:
    reader, asked = markets(lambda _: httpx.Response(200))
    await reader.read(Doc.EODHD_GOLD)
    await reader.read(Doc.FRED_NIKKEI225)
    await reader.read(Doc.EIA_BRENT)
    gold, nikkei, brent = (request.url for request in asked)
    assert (gold.path, gold.params["from"]) == ("/api/eod/XAUUSD.FOREX", "2029-12-15")
    assert (nikkei.params["series_id"], nikkei.params["observation_start"]) == (
        "NIKKEI225",
        "2029-12-15",
    )
    assert (brent.params["facets[series][]"], brent.params["length"]) == ("RBRTE", "15")


async def test_without_its_key_a_source_is_not_asked() -> None:
    reader, asked = markets(lambda _: httpx.Response(200), Source.FRED)
    assert (await reader.read(Doc.FRED_SP500)).problem == NO_KEY
    assert asked == []
    assert (await reader.read(Doc.EODHD_SP500)).problem is None


async def test_a_failure_is_a_word_with_no_key_in_it() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    reader, _ = markets(refuse)
    assert repr(await reader.read(Doc.EODHD_SP500)) == "Fetched(body=None, problem='unreachable')"
    away, _ = markets(lambda _: httpx.Response(302, headers={"location": "https://evil.example/"}))
    assert (await away.read(Doc.FRED_SP500)).problem == "moved_elsewhere"
    spent, _ = markets(lambda _: httpx.Response(402, content=b"limit"))
    assert (await spent.read(Doc.EODHD_SP500)).problem == "http_402"


async def test_a_file_of_a_few_megabytes_is_read_and_one_without_end_is_not() -> None:
    size = 4_000_000
    reader, _ = markets(lambda _: httpx.Response(200, content=b"x" * size))
    assert len((await reader.read(Doc.BDE_INDICATORS)).body or b"") == size
    endless, _ = markets(lambda _: httpx.Response(200, content=b"x" * (MAX_BYTES + 1)))
    assert (await endless.read(Doc.BDE_INDICATORS)).problem == "too_large"
