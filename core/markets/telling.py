"""How a figure is named, counted and accounted for (docs/MARKETS.md)."""

from dataclasses import dataclass

from core.markets.models import Figure, Instrument, Reading, Source, Standing
from core.messaging.models import MarketLine, MarketOrigin, Markets, MarketSection

# What the terms of its API ask whoever uses it to show.
FRED_NOTICE = (
    "This product uses the FRED® API but is not endorsed or certified by the Federal"
    " Reserve Bank of St. Louis."
)

INDICES, COMMODITIES, CURRENCIES, CRYPTO = "indices", "commodities", "currencies", "crypto"
SECTIONS = (INDICES, COMMODITIES, CURRENCIES, CRYPTO)


@dataclass(frozen=True, slots=True)
class Named:
    name: str
    section: str
    decimals: int
    unit: str = ""


NAMED: dict[Instrument, Named] = {
    Instrument.SP500: Named("S&P 500", INDICES, 2),
    Instrument.NASDAQ: Named("Nasdaq Composite", INDICES, 2),
    Instrument.NIKKEI225: Named("Nikkei 225", INDICES, 2),
    Instrument.IBEX35: Named("IBEX 35", INDICES, 2),
    Instrument.EUROSTOXX50: Named("Euro Stoxx 50", INDICES, 2),
    Instrument.GOLD: Named("Gold", COMMODITIES, 2, "USD an ounce"),
    Instrument.BRENT: Named("Brent spot", COMMODITIES, 2, "USD a barrel"),
    Instrument.EURUSD: Named("EUR/USD", CURRENCIES, 4),
    Instrument.GBPUSD: Named("GBP/USD", CURRENCIES, 4),
    Instrument.EURGBP: Named("EUR/GBP", CURRENCIES, 4),
    Instrument.USDJPY: Named("USD/JPY", CURRENCIES, 2),
    Instrument.BITCOIN: Named("Bitcoin", CRYPTO, 0, "USD at midnight UTC"),
}

PUBLISHERS: dict[Source, str] = {
    Source.EODHD: "EODHD",
    Source.FRED: "the St. Louis Fed",
    Source.EIA: "the US Energy Information Administration",
    Source.ECB: "the European Central Bank",
    Source.BDE: "Banco de España",
    Source.NBP: "the National Bank of Poland",
    Source.KRAKEN: "Kraken",
    Source.COINBASE: "Coinbase",
}


_ECB_PAGE = (
    "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/"
    "euro_reference_exchange_rates/html/index.en.html"
)
# Where the owner can look a figure up himself: the page of whoever sets or publishes it.
PAGES: dict[Instrument, str] = {
    Instrument.SP500: "https://fred.stlouisfed.org/series/SP500",
    Instrument.NASDAQ: "https://fred.stlouisfed.org/series/NASDAQCOM",
    Instrument.NIKKEI225: "https://fred.stlouisfed.org/series/NIKKEI225",
    Instrument.IBEX35: "https://www.bolsasymercados.es/bme-exchange/en/Indices/Ibex",
    Instrument.EUROSTOXX50: "https://www.stoxx.com/index-details?symbol=SX5E",
    Instrument.GOLD: "https://www.lbma.org.uk/prices-and-data/lbma-precious-metal-prices",
    Instrument.BRENT: "https://www.eia.gov/dnav/pet/hist/rbrted.htm",
    Instrument.EURUSD: _ECB_PAGE,
    Instrument.GBPUSD: _ECB_PAGE,
    Instrument.EURGBP: _ECB_PAGE,
    Instrument.USDJPY: _ECB_PAGE,
    Instrument.BITCOIN: "https://www.kraken.com/prices/bitcoin",
}


def origin_of(figure: Figure) -> str:
    """Where a figure comes from and what it is worth, in one line. One that is ahead of
    its check says so: the close told is then the one nobody else has said yet."""
    source = PUBLISHERS[figure.source]
    if figure.checked_with is None:
        return f"official, {source}"
    checked = PUBLISHERS[figure.checked_with]
    match figure.standing:
        case Standing.CONFIRMED:
            return f"{source}, the same close {checked} has"
        case Standing.IN_LINE:
            said = f"not official, {source}, in line with {checked}"
            if figure.checked_to is None or figure.checked_to >= figure.day:
                return said
            return f"{said} up to {figure.checked_to}, and this close not checked yet"
        case Standing.AGREED:
            return f"no official price exists, {source}, in line with {checked}"
        case Standing.OFFICIAL:
            return f"official, {source}"


def line_of(figure: Figure) -> MarketLine:
    named = NAMED[figure.instrument]
    return MarketLine(
        name=named.name,
        value=figure.value,
        decimals=named.decimals,
        unit=named.unit,
        change_pct=figure.change_pct,
        day=figure.day,
    )


def message_of(reading: Reading) -> Markets:
    """The message, for a reading that has a figure."""
    lines: dict[str, list[MarketLine]] = {section: [] for section in SECTIONS}
    origins: dict[str, list[str]] = {}
    for figure in reading.figures:
        named = NAMED[figure.instrument]
        lines[named.section].append(line_of(figure))
        origins.setdefault(origin_of(figure), []).append(named.name)
    return Markets(
        day=reading.market_day,
        sections=tuple(
            MarketSection(name=section, lines=tuple(found))
            for section, found in lines.items()
            if found
        ),
        origins=tuple(
            MarketOrigin(says=says, names=tuple(names)) for says, names in origins.items()
        ),
        left_out=tuple(NAMED[one.instrument].name for one in reading.left_out),
    )
