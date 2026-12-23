"""Reading what each source answers, as far as a close needs.

Every document comes from the web, so each is read defensively: what is taken is a day and
a number, a row that does not hold both is passed over, and a document that is not what it
should be is refused with a fixed word. Numbers are read as decimals and never as floats,
because a close is compared with another to its last figure.
"""

import csv
import io
import json
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import cast

from core.markets.models import Close, Series

# The most rows of a document that are looked at. Banco de España's goes back to 2000.
MAX_ROWS = 20_000
# Beyond these a number is no price of anything here, and arithmetic on it may not end.
SMALLEST, LARGEST = Decimal("0.000001"), Decimal(1_000_000_000)
_LAST_SECOND = Decimal(32_503_680_000)  # The year 3000.
# What one dollar is worth is told in these, and worked out from the euro's.
ECB_CURRENCIES = ("USD", "GBP", "JPY")
_SPANISH_MONTHS = {
    name: number
    for number, name in enumerate(
        ("ENE", "FEB", "MAR", "ABR", "MAY", "JUN", "JUL", "AGO", "SEP", "OCT", "NOV", "DIC"), 1
    )
}
# Headings of that file, without the letters whose accents its two files write differently.
_BDE_CODES = ("C", "DIGO DE LA SERIE")
_BDE_NAMES = ("DESCRIPCI", "N DE LA SERIE")


class NotReadableError(Exception):
    """The document is not what this source gives. The message is a fixed word."""


def _json(body: bytes) -> object:
    def refuse(_: str) -> None:
        raise ValueError

    try:
        return json.loads(
            body.decode("utf-8-sig"), parse_float=Decimal, parse_int=Decimal, parse_constant=refuse
        )
    except (ValueError, RecursionError):
        raise NotReadableError("not_readable") from None


def _rows(found: object) -> list[object]:
    if not isinstance(found, list):
        raise NotReadableError("not_readable")
    return cast(list[object], found)[:MAX_ROWS]


def _named(found: object) -> list[dict[str, object]]:
    """The rows that are a name for each value. Whatever else is there is passed over."""
    return [cast(dict[str, object], row) for row in _rows(found) if isinstance(row, dict)]


def _candles(found: object) -> list[list[object]]:
    """The rows that are values in a fixed order, the first five being what is read."""
    rows = [cast(list[object], row) for row in _rows(found) if isinstance(row, list)]
    return [row for row in rows if len(row) >= 5]


def _under(document: object, *names: str) -> object:
    for name in names:
        if not isinstance(document, dict):
            return None
        document = cast(dict[str, object], document).get(name)
    return document


def _number(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, str | Decimal):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _price(value: object) -> Decimal | None:
    number = _number(value)
    return number if number is not None and SMALLEST < number < LARGEST else None


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _utc_day(value: object) -> date | None:
    """The day a candle opened on, from seconds since 1970."""
    seconds = _number(value)
    if seconds is None or not 0 <= seconds < _LAST_SECOND:
        return None
    return datetime.fromtimestamp(int(seconds), UTC).date()


def _series(closes: Iterable[Close | None]) -> Series:
    """In the order of the days, each once. A document with no close in it is refused, so
    that an empty answer is not taken for a market that did not open."""
    days = {close.day: close for close in closes if close is not None}
    if not days:
        raise NotReadableError("empty")
    return tuple(days[day] for day in sorted(days))


def _close(
    day: date | None, close: object, low: object = None, high: object = None
) -> Close | None:
    price = _price(close)
    if day is None or price is None:
        return None
    return Close(day=day, close=price, low=_price(low), high=_price(high))


def eodhd(body: bytes) -> Series:
    """`[{"date": …, "low": …, "high": …, "close": …}]`. The free plan may add a row that
    is only a warning."""
    return _series(
        _close(_day(row.get("date")), row.get("close"), row.get("low"), row.get("high"))
        for row in _named(_json(body))
    )


def fred(body: bytes) -> Series:
    """`{"observations": [{"date": …, "value": …}]}`, with a point where there is none."""
    return _series(
        _close(_day(row.get("date")), row.get("value"))
        for row in _named(_under(_json(body), "observations"))
    )


def eia(body: bytes) -> Series:
    """`{"response": {"data": [{"period": …, "value": …}]}}`."""
    return _series(
        _close(_day(row.get("period")), row.get("value"))
        for row in _named(_under(_json(body), "response", "data"))
    )


def kraken(body: bytes) -> Series:
    """`{"error": [], "result": {"<pair>": [[time, open, high, low, close, …]], "last": …}}`."""
    result = _under(_json(body), "result")
    found = cast(dict[str, object], result) if isinstance(result, dict) else {}
    pairs = [value for name, value in found.items() if name != "last"]
    if len(pairs) != 1:
        raise NotReadableError("not_readable")
    return _series(
        _close(_utc_day(row[0]), row[4], low=row[3], high=row[2]) for row in _candles(pairs[0])
    )


def coinbase(body: bytes) -> Series:
    """`[[time, low, high, open, close, volume]]`."""
    return _series(
        _close(_utc_day(row[0]), row[4], low=row[1], high=row[2]) for row in _candles(_json(body))
    )


def nbp_gold(body: bytes) -> Series:
    """`[{"data": …, "cena": …}]`: what a gram of gold is worth, in złoty."""
    return _series(_close(_day(row.get("data")), row.get("cena")) for row in _named(_json(body)))


def nbp_dollar(body: bytes) -> Series:
    """`{"rates": [{"effectiveDate": …, "mid": …}]}`: what a dollar is worth, in złoty."""
    return _series(
        _close(_day(row.get("effectiveDate")), row.get("mid"))
        for row in _named(_under(_json(body), "rates"))
    )


def ecb(body: bytes) -> dict[str, Series]:
    """What a euro is worth on each day, in each of `ECB_CURRENCIES`."""
    if b"<!ENTITY" in body or b"\x00" in body[:4096]:
        raise NotReadableError("not_readable")
    try:
        root = ET.fromstring(body)  # noqa: S314 - entities are refused above
    except ET.ParseError:
        raise NotReadableError("not_readable") from None
    found: dict[str, list[Close | None]] = {currency: [] for currency in ECB_CURRENCIES}
    for of_day in root.iter():
        day = _day(of_day.get("time"))
        if day is None:
            continue
        for rate in of_day:
            if (currency := rate.get("currency", "")) in found:
                found[currency].append(_close(day, rate.get("rate")))
    return {currency: _series(closes) for currency, closes in found.items()}


def _spanish_day(text: str) -> date | None:
    """`22 DIC 2026`."""
    parts = text.split()
    if len(parts) != 3 or not (parts[0].isdecimal() and parts[2].isdecimal()):
        return None
    try:
        return date(int(parts[2]), _SPANISH_MONTHS.get(parts[1].upper(), 0), int(parts[0]))
    except (OverflowError, ValueError):
        return None


def _headed(rows: list[list[str]], heading: tuple[str, str]) -> list[str]:
    begins, ends = heading
    for row in rows:
        first = row[0].strip().upper()
        if first.startswith(begins) and first.endswith(ends):
            return row
    return []


def bde(body: bytes, code: str, name: str) -> dict[date, Decimal]:
    """What an index has gained since the year began, in per cent, on each day.

    The file has a column for each series and its headings in the first rows. The column is
    found by the code of the series, and has to be named after the index as well: a file
    whose codes came to mean something else is refused and not read as if nothing had
    changed. A mark stands where there is no figure."""
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = body.decode("latin-1")
    try:
        rows = [row for _, row in zip(range(MAX_ROWS), csv.reader(io.StringIO(text)), strict=False)]
    except csv.Error:
        raise NotReadableError("not_readable") from None
    headings = [row for row in rows if row and _spanish_day(row[0]) is None]
    codes, names = _headed(headings, _BDE_CODES), _headed(headings, _BDE_NAMES)
    if code not in codes:
        raise NotReadableError("moved")
    column = codes.index(code)
    if column >= len(names) or name.upper() not in names[column].upper():
        raise NotReadableError("moved")
    found: dict[date, Decimal] = {}
    for row in rows:
        day = _spanish_day(row[0]) if row else None
        gained = _number(row[column].strip()) if column < len(row) else None
        if day is not None and gained is not None and -100 < gained < LARGEST:
            found[day] = gained
    if not found:
        raise NotReadableError("empty")
    return found
