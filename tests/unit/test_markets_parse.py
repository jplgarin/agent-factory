"""Reading what each source of the markets answers (docs/MARKETS.md)."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from core.markets import parse
from core.markets.parse import NotReadableError
from tests.unit import market_docs as docs

ONE, TWO = date(2030, 1, 22), date(2030, 1, 23)
CLOSES = {ONE: 100.5, TWO: 101.25}


@pytest.mark.parametrize(
    ("reader", "body"),
    [
        (parse.eodhd, docs.eodhd(CLOSES)),
        (parse.fred, docs.fred(CLOSES)),
        (parse.eia, docs.eia(CLOSES)),
        (parse.kraken, docs.kraken(CLOSES)),
        (parse.coinbase, docs.coinbase(CLOSES)),
    ],
)
def test_the_closes_are_read_in_the_order_of_their_days(
    reader: Callable[[bytes], parse.Series], body: bytes
) -> None:
    series = reader(body)
    assert [(close.day, close.close) for close in series] == [
        (ONE, Decimal("100.5")),
        (TWO, Decimal("101.25")),
    ]


@pytest.mark.parametrize("name", ["eodhd", "kraken", "coinbase"])
def test_the_range_of_a_day_is_the_right_way_round(name: str) -> None:
    last = getattr(parse, name)(getattr(docs, name)(CLOSES))[-1]
    assert last.low < last.close < last.high


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("eodhd", b"Ticker Not Found."),
        ("eodhd", b"<html>busy</html>"),
        ("eodhd", b"{}"),
        ("eodhd", b"\xff\xfe\x00"),
        ("eodhd", b'[{"date": "2030-01-22", "close": NaN}]'),
        ("eodhd", b"[" * 100_000),
        ("fred", b'{"error_code": 400}'),
        ("eia", b'{"response": []}'),
        ("kraken", b'{"error": ["EGeneral:Too many requests"]}'),
        ("kraken", b'{"result": {"A": [], "B": []}}'),
        ("coinbase", b'{"message": "NotFound"}'),
        ("nbp_gold", b"404 NotFound"),
        ("nbp_dollar", b"[]"),
        ("ecb", b"not xml"),
        ("ecb", b'<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'),
    ],
)
def test_what_is_not_the_document_is_refused(name: str, body: bytes) -> None:
    with pytest.raises(NotReadableError, match=r"^not_readable$"):
        getattr(parse, name)(body)


@pytest.mark.parametrize(
    "row",
    [
        '{"date": "2030-01-23"}',
        '{"date": "2030-01-23", "close": null}',
        '{"date": "2030-01-23", "close": 0}',
        '{"date": "2030-01-23", "close": -3}',
        '{"date": "2030-01-23", "close": true}',
        '{"date": "2030-01-23", "close": 1e400}',
        '{"date": "2030-01-23", "close": "Infinity"}',
        '{"date": "23 January", "close": 5}',
        '{"date": 20300123, "close": 5}',
        '"a warning"',
    ],
)
def test_a_row_without_a_day_and_a_price_is_passed_over(row: str) -> None:
    good = '{"date": "2030-01-22", "close": 5}'
    (close,) = parse.eodhd(f"[{good}, {row}]".encode())
    assert close.day == ONE
    with pytest.raises(NotReadableError, match=r"^empty$"):
        parse.eodhd(f"[{row}]".encode())


def test_a_time_that_is_no_day_is_passed_over() -> None:
    body = b'{"result": {"P": [[1e300, 1, 1, 1, 1], [-5, 1, 1, 1, 1], ["x", 1, 1, 1, 1], [1]]}}'
    with pytest.raises(NotReadableError, match=r"^empty$"):
        parse.kraken(body)


def test_the_euro_is_read_in_each_currency() -> None:
    rates = parse.ecb(docs.ecb({ONE: (1.1, 0.8, 160), TWO: (1.2, 0.9, 170)}))
    assert {name: [str(one.close) for one in series] for name, series in rates.items()} == {
        "USD": ["1.1", "1.2"],
        "GBP": ["0.8", "0.9"],
        "JPY": ["160", "170"],
    }


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "latin-1"])
def test_the_gains_of_an_index_are_read_by_its_code(encoding: str) -> None:
    body = docs.bde({ONE: 9.5, TWO: 10.25}, {ONE: -1.5}, encoding)
    assert parse.bde(body, docs.IBEX, "IBEX") == {ONE: Decimal("9.500"), TWO: Decimal("10.250")}
    # A mark stands where there is no figure.
    assert parse.bde(body, docs.STOXX, "STOXX") == {ONE: Decimal("-1.500")}


def test_a_file_whose_series_moved_is_not_read_as_if_nothing_had_changed() -> None:
    body = docs.bde({ONE: 9.5}, {ONE: 1.5})
    moved: list[tuple[bytes, dict[str, Any]]] = [
        (body, {"code": "GONE", "name": "IBEX"}),
        # The code is there and is of something else.
        (body, {"code": docs.IBEX, "name": "STOXX"}),
        (b"<html>maintenance</html>", {"code": docs.IBEX, "name": "IBEX"}),
        (b"", {"code": docs.IBEX, "name": "IBEX"}),
    ]
    for given, asked in moved:
        with pytest.raises(NotReadableError, match=r"^moved$"):
            parse.bde(given, **asked)
    with pytest.raises(NotReadableError, match=r"^empty$"):
        parse.bde(docs.bde({}, {ONE: 1.5}), docs.IBEX, "IBEX")
