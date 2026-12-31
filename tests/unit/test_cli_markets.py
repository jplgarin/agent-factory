from typing import Any

import pytest

from core.markets.models import Doc, Instrument
from core.markets.telling import FRED_NOTICE
from tests.unit import market_docs as docs
from tests.unit.test_cli_mail_send import TOKEN, Gateway, run
from tests.unit.test_markets import look

LIST = "GET /markets?limit=1"


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def told(changes: dict[Doc, bytes | str] | None = None, **more: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "day": "2030-01-24",
        "slot": 0,
        "outcome": "told",
        "reason": None,
        "reading": look(changes).model_dump(mode="json"),
        "created_at": "2030-01-24T08:30:00Z",
    }
    return one | more


def answer(*lines: dict[str, Any], **changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "space": "personal",
        "configured": True,
        "shadow": True,
        "at": "08:30",
        "lines": list(lines),
    }
    return one | changes


def test_each_figure_is_shown_with_its_source_its_check_and_where_to_look_it_up() -> None:
    code, out, _ = run(Gateway({LIST: (200, answer(told()))}), "markets")
    assert code == 0
    assert out[0].startswith("From Tuesday to Saturday at 08:30, London time. Shadow mode")
    at = out.index("  S&P 500: 1,231.00 (+2.58%)")
    assert out[at + 1 : at + 3] == [
        "    EODHD, the same close the St. Louis Fed has",
        "    look it up: https://fred.stlouisfed.org/series/SP500",
    ]
    ibex = out.index("  IBEX 35: 1,231.00 (+2.58%)")
    assert out[ibex + 1].endswith(
        "Banco de España up to 2030-01-22, and this close not checked yet"
    )
    # What the terms of FRED's API ask for.
    assert out[-1] == FRED_NOTICE


def test_what_is_not_told_says_why_and_which_document_was_missing() -> None:
    changes: dict[Doc, bytes | str] = {
        Doc.FRED_NASDAQ: "no_key",
        Doc.EIA_BRENT: "http_418",
        Doc.NBP_GOLD: docs.nbp_gold(dict.fromkeys(docs.climbing(), 5.0)),
    }
    out = run(Gateway({LIST: (200, answer(told(changes)))}), "markets")[1]
    assert "    Gold: it does not agree with what it is checked against" in out
    assert (
        "    Nasdaq Composite: what it is checked against could not be read, or is too far behind"
        in out
    )
    assert "    Brent spot: http_418" in out
    assert "  2 of 16 documents could not be read:" in out
    assert "    the St. Louis Fed, fred_nasdaq: there is no key for it in .env" in out


def test_a_morning_with_nothing_and_one_cut_off_say_so() -> None:
    closed = told(outcome="nothing", reason="markets_closed")
    unread = told(outcome="nothing", reason="not_read", reading=None)
    cut = told(outcome=None, reading=None)
    out = run(Gateway({LIST: (200, answer(closed, unread, cut, shadow=False))}), "markets")[1]
    assert out[0].endswith("Sending.")
    assert "  nothing told: the markets were closed" in out
    assert "  nothing told: the sources could not be read" in out
    assert any("not finished" in line for line in out)


def test_switched_off_it_says_where_to_switch_it_on() -> None:
    out = run(Gateway({LIST: (200, answer(configured=False, at=None))}), "markets")[1]
    assert "switched off" in out[0]
    assert out[-1] == "None yet."


def test_asking_for_it_now_starts_it_and_says_where_to_look() -> None:
    gateway = Gateway({"POST /markets": (202, {"started": True})})
    code, out, _ = run(gateway, "markets", "now")
    assert (code, out[-1]) == (0, "Then: af markets")
    assert [r.method for r in gateway.requests] == ["POST"]


def test_every_word_a_figure_can_be_left_out_with_is_explained() -> None:
    from apps.cli.__main__ import _MARKETS_WHY  # pyright: ignore[reportPrivateUsage]
    from core.markets import figures

    words = {
        figures.STALE,
        figures.DISAGREE,
        figures.UNCHECKED,
        figures.JUMP,
        figures.REPEATED,
        figures.TOO_FEW,
    }
    assert words <= set(_MARKETS_WHY)
    assert len(Instrument) == 12
