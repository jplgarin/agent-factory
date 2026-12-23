"""Where the markets are read from (docs/MARKETS.md).

Every address is written here and nowhere else, and nothing outside this file chooses one.
Some hold a key, which is why a document is asked for by its name and why what comes back
is the document or a fixed word: an address with a key in it reaches no log, no record and
no history of a workflow.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
from pydantic import SecretStr

from core.markets.models import Doc, Source
from core.markets.sources import NO_KEY
from core.news.feeds import Fetched
from integrations.news.http_feeds import HttpFeeds

TIMEOUT_S = 25.0
# Banco de España gives every day since 2000 in one file, of about two megabytes.
MAX_BYTES = 10_000_000
# The EIA answers a program that says where it can be read about, and refuses (403) one
# that gives only its name. Only the EIA is told this: it is the owner's public repository.
EIA_USER_AGENT = "agent-factory/1.0 (+https://github.com/jplgarin/agent-factory)"
ACCEPT = "application/json, application/xml, text/xml, text/csv, */*;q=0.1"
# How far back is asked for. A new year needs the last closes of the old one, and what is
# compared is the last few days that two sources both have.
LOOK_BACK = timedelta(days=40)
EIA_ROWS = 15
NBP_ROWS = 10
DAY_S = 86_400
DAY_MIN = 1_440

_EODHD = {
    Doc.EODHD_SP500: "GSPC.INDX",
    Doc.EODHD_NASDAQ: "IXIC.INDX",
    Doc.EODHD_NIKKEI225: "N225.INDX",
    Doc.EODHD_IBEX35: "IBEX.INDX",
    Doc.EODHD_EUROSTOXX50: "STOXX50E.INDX",
    Doc.EODHD_GOLD: "XAUUSD.FOREX",
}
_FRED = {
    Doc.FRED_SP500: "SP500",
    Doc.FRED_NASDAQ: "NASDAQCOM",
    Doc.FRED_NIKKEI225: "NIKKEI225",
}
_OPEN = {
    Doc.ECB_RATES: "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml",
    Doc.BDE_INDICATORS: (
        "https://www.bde.es/webbe/es/estadisticas/compartido/datos/csv/si_1_2.csv"
    ),
    Doc.NBP_GOLD: f"https://api.nbp.pl/api/cenyzlota/last/{NBP_ROWS}?format=json",
    Doc.NBP_DOLLAR: (
        f"https://api.nbp.pl/api/exchangerates/rates/a/usd/last/{NBP_ROWS}?format=json"
    ),
    Doc.KRAKEN_BITCOIN: f"https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval={DAY_MIN}",
    Doc.COINBASE_BITCOIN: (
        f"https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity={DAY_S}"
    ),
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


class HttpMarkets:
    def __init__(
        self,
        http: httpx.AsyncClient,
        keys: dict[Source, SecretStr | None],
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._documents = HttpFeeds(http, accept=ACCEPT, max_bytes=MAX_BYTES, timeout_s=TIMEOUT_S)
        self._eia = HttpFeeds(
            http,
            user_agent=EIA_USER_AGENT,
            accept=ACCEPT,
            max_bytes=MAX_BYTES,
            timeout_s=TIMEOUT_S,
        )
        self._keys = keys
        self._now = now

    def _address(self, doc: Doc) -> str | None:
        """None where the source wants a key and the worker was given none."""
        if doc in _OPEN:
            return _OPEN[doc]
        held = self._keys.get(doc.source)
        if held is None:
            return None
        key, since = held.get_secret_value(), (self._now() - LOOK_BACK).date().isoformat()
        if doc in _EODHD:
            query = {"api_token": key, "fmt": "json", "from": since}
            return f"https://eodhd.com/api/eod/{_EODHD[doc]}?{urlencode(query)}"
        if doc in _FRED:
            query = {
                "series_id": _FRED[doc],
                "api_key": key,
                "file_type": "json",
                "observation_start": since,
            }
            return f"https://api.stlouisfed.org/fred/series/observations?{urlencode(query)}"
        query = {
            "api_key": key,
            "frequency": "daily",
            "data[0]": "value",
            "facets[series][]": "RBRTE",
            "sort[0][column]": "period",
            "sort[0][direction]": "desc",
            "length": str(EIA_ROWS),
        }
        return f"https://api.eia.gov/v2/petroleum/pri/spt/data/?{urlencode(query)}"

    async def read(self, doc: Doc) -> Fetched:
        address = self._address(doc)
        if address is None:
            return Fetched(problem=NO_KEY)
        reader = self._eia if doc.source is Source.EIA else self._documents
        return await reader.read(address)
