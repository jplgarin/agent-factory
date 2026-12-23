"""Market documents in the shape each source gives them, with invented figures.

Every one holds the closes of the days it is given, so a test says what a market did and
not how eight publishers write it down."""

import json
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta

from core.markets.models import Doc

Closes = Mapping[date, float]
# A Thursday morning. The last working day before it is a Wednesday.
TODAY = date(2030, 1, 24)
MONTHS = ("ENE", "FEB", "MAR", "ABR", "MAY", "JUN", "JUL", "AGO", "SEP", "OCT", "NOV", "DIC")
IBEX, STOXX = "DPUDG500SA0", "DPUDNCHF072"
GRAMS = 31.1034768


def working_days(last: date, count: int) -> list[date]:
    days: list[date] = []
    day = last
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


def climbing(last: date = TODAY - timedelta(days=1), start: float = 1000, count: int = 12) -> dict:
    """A market that goes up by ten a day and one more each day, up to `last`."""
    return {day: start + 10 * n + n * n for n, day in enumerate(working_days(last, count))}


def _seconds(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


def eodhd(closes: Closes, spread: float = 0.005) -> bytes:
    rows = [
        {
            "date": day.isoformat(),
            "open": close,
            "high": close * (1 + spread),
            "low": close * (1 - spread),
            "close": close,
            "adjusted_close": close,
            "volume": 5,
        }
        for day, close in sorted(closes.items(), reverse=True)
    ]
    return json.dumps([*rows, {"warning": "Data is limited by one year"}]).encode()


def fred(closes: Closes) -> bytes:
    rows = [{"date": day.isoformat(), "value": f"{close:.2f}"} for day, close in closes.items()]
    return json.dumps(
        {"count": len(rows), "observations": [*rows, {"date": "x", "value": "."}]}
    ).encode()


def eia(closes: Closes) -> bytes:
    rows = [
        {"period": day.isoformat(), "series": "RBRTE", "value": f"{close:.2f}"}
        for day, close in closes.items()
    ]
    return json.dumps({"response": {"total": str(len(rows)), "data": rows}}).encode()


def ecb(rates: Mapping[date, tuple[float, float, float]]) -> bytes:
    """Dollars, pounds and yen for a euro."""
    days = "".join(
        f'<Cube time="{day.isoformat()}"><Cube currency="USD" rate="{usd}"/>'
        f'<Cube currency="JPY" rate="{jpy}"/><Cube currency="GBP" rate="{gbp}"/></Cube>'
        for day, (usd, gbp, jpy) in rates.items()
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><gesmes:Envelope'
        ' xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"'
        ' xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">'
        f"<gesmes:subject>Reference rates</gesmes:subject><Cube>{days}</Cube></gesmes:Envelope>"
    ).encode()


def gains(closes: Closes, base: float) -> dict[date, float]:
    """What a market has gained since a year began, in per cent, from the last close of the
    year before it."""
    bases = {min(closes).year: base}
    for day in sorted(closes):
        bases[day.year + 1] = closes[day]
    return {day: (close / bases[day.year] - 1) * 100 for day, close in closes.items()}


def bde(ibex: Mapping[date, float], stoxx: Mapping[date, float], encoding: str = "utf-8") -> bytes:
    def cell(of: Mapping[date, float], day: date) -> str:
        return f"{of[day]:.3f}" if day in of else "_"

    head = [
        f'"CÓDIGO DE LA SERIE","OTHER","{IBEX}","{STOXX}"',
        '"NÚMERO SECUENCIAL","1","2","3"',
        '"ALIAS DE LA SERIE","SI_1_2.1","SI_1_2.19","SI_1_2.27"',
        '"DESCRIPCIÓN DE LA SERIE","Letras a 1 año","Renta variable nacional. IBEX 35",'
        '"Renta variable internacional. DJ EURO STOXX 50"',
        '"DESCRIPCIÓN DE LAS UNIDADES","Porcentaje","Porcentaje","Porcentaje"',
        '"FRECUENCIA","LABORABLE","LABORABLE","LABORABLE"',
    ]
    body = [
        f'"{day.day:02} {MONTHS[day.month - 1]} {day.year}","3.1","{cell(ibex, day)}",'
        f'"{cell(stoxx, day)}"'
        for day in sorted({*ibex, *stoxx})
    ]
    return "\r\n".join([*head, *body, '"FUENTE","","",""', '"NOTAS","","",""']).encode(encoding)


def nbp_gold(ounces: Closes, zloty: float = 4.0) -> bytes:
    return json.dumps(
        [{"data": d.isoformat(), "cena": round(o * zloty / GRAMS, 2)} for d, o in ounces.items()]
    ).encode()


def nbp_dollar(days: Mapping[date, object], zloty: float = 4.0) -> bytes:
    rates = [{"no": "1", "effectiveDate": day.isoformat(), "mid": zloty} for day in days]
    return json.dumps({"table": "A", "code": "USD", "rates": rates}).encode()


def kraken(closes: Closes) -> bytes:
    rows = [
        [_seconds(day), str(c), str(c * 1.01), str(c * 0.99), str(c), str(c), "9.1", 40]
        for day, c in closes.items()
    ]
    return json.dumps({"error": [], "result": {"XXBTZUSD": rows, "last": 5}}).encode()


def coinbase(closes: Closes) -> bytes:
    rows = [
        [_seconds(day), c * 0.99, c * 1.01, c, c, 9.1]
        for day, c in sorted(closes.items(), reverse=True)
    ]
    return json.dumps(rows).encode()


def all_agree(today: date = TODAY, *, trading: bool = True) -> dict[Doc, bytes]:
    """Every source, each having the closes up to the day before `today` and nothing that
    its check does not bear out. Banco de España and the bank of Poland are a day behind,
    and where they are trading there is a row of today."""
    yesterday = today - timedelta(days=1)
    closes = climbing(yesterday)
    behind = dict(list(closes.items())[:-1])
    live = closes | ({today: 99_999.0} if trading else {})
    coin = {yesterday - timedelta(days=n): 50_000.0 - 100 * n for n in range(9)} | {today: 7.0}
    gained = gains(behind, base=950)
    return {
        Doc.EODHD_SP500: eodhd(live),
        Doc.EODHD_NASDAQ: eodhd(live),
        Doc.EODHD_NIKKEI225: eodhd(live),
        Doc.EODHD_IBEX35: eodhd(live),
        Doc.EODHD_EUROSTOXX50: eodhd(live),
        Doc.EODHD_GOLD: eodhd(live),
        Doc.FRED_SP500: fred(closes),
        Doc.FRED_NASDAQ: fred(closes),
        Doc.FRED_NIKKEI225: fred(closes),
        Doc.EIA_BRENT: eia(closes),
        Doc.ECB_RATES: ecb({day: (1.25, 0.8, 150 + n) for n, day in enumerate(closes)}),
        Doc.BDE_INDICATORS: bde(gained, gained),
        Doc.NBP_GOLD: nbp_gold(behind),
        Doc.NBP_DOLLAR: nbp_dollar(behind),
        Doc.KRAKEN_BITCOIN: kraken(coin),
        Doc.COINBASE_BITCOIN: coinbase(coin),
    }
