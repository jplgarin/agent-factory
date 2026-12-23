"""What is told of the markets and what is not (docs/MARKETS.md), with invented figures."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from core.markets.figures import (
    RECIPES,
    docs_for,
    market_day_of,
    markets_closed,
    reading_of,
    today_of,
)
from core.markets.models import Doc, Figure, Instrument, Reading, Source, Standing
from core.markets.telling import NAMED, PAGES, PUBLISHERS, message_of, origin_of
from core.messaging.models import MAX_MESSAGE_CHARS
from core.messaging.render import written_message
from core.news.feeds import Fetched
from tests.unit import market_docs as docs
from tests.unit.market_docs import TODAY, all_agree, climbing, gains, working_days

LONDON = ZoneInfo("Europe/London")
YESTERDAY = TODAY - timedelta(days=1)
EVERY = tuple(Instrument)


def look(
    changes: dict[Doc, bytes | str] | None = None,
    wanted: tuple[Instrument, ...] = EVERY,
    today: date = TODAY,
) -> Reading:
    given: dict[Doc, bytes | str] = {**all_agree(today), **(changes or {})}
    fetched = {
        doc: Fetched(problem=one) if isinstance(one, str) else Fetched(body=one)
        for doc, one in given.items()
    }
    return reading_of(fetched, wanted, today)


def one(reading: Reading, instrument: Instrument) -> Figure:
    (figure,) = [figure for figure in reading.figures if figure.instrument is instrument]
    return figure


def why(reading: Reading, instrument: Instrument) -> str:
    (left,) = [left.why for left in reading.left_out if left.instrument is instrument]
    return left


def test_everything_is_told_when_every_source_agrees() -> None:
    reading = look()
    assert reading.market_day == YESTERDAY
    assert [figure.instrument for figure in reading.figures] == list(EVERY)
    assert (reading.left_out, {state.problem for state in reading.reads}) == ((), {None})
    # Today's row is a session that is still going, and nobody is told it.
    assert {figure.day for figure in reading.figures} == {YESTERDAY}
    closes = list(climbing().values())
    sp500 = one(reading, Instrument.SP500)
    assert sp500.value == Decimal(closes[-1])
    assert sp500.change_pct == round(Decimal(closes[-1]) / Decimal(closes[-2]) * 100 - 100, 4)


def test_the_two_rates_the_ecb_does_not_publish_are_worked_out() -> None:
    days = working_days(YESTERDAY, 2)
    body = docs.ecb({days[0]: (1.2, 0.8, 150), days[1]: (1.25, 0.8, 160)})
    reading = look({Doc.ECB_RATES: body})
    assert one(reading, Instrument.EURUSD).value == Decimal("1.25")
    assert one(reading, Instrument.EURGBP).change_pct == 0
    assert one(reading, Instrument.GBPUSD).value == Decimal("1.5625")
    assert one(reading, Instrument.USDJPY).value == Decimal(128)


def test_no_figure_of_fred_is_ever_told_and_none_is_kept() -> None:
    """Its terms let a reader read and not keep, and what is told is kept."""
    assert all(recipe.doc.source is not Source.FRED for recipe in RECIPES.values())
    # A close that only FRED has shows nowhere, whether the two agree or not.
    closes = climbing()
    for off in (0.01, 77.0):
        theirs = {day: close + off for day, close in closes.items()}
        kept = look({Doc.FRED_SP500: docs.fred(theirs)}).model_dump_json()
        assert not any(f"{close:.2f}" in kept for close in theirs.values())


def test_a_close_the_official_one_does_not_bear_out_is_not_told() -> None:
    closes = climbing()
    last, before = sorted(closes)[-1], sorted(closes)[-2]
    for day in (last, before):
        wrong = closes | {day: closes[day] * 1.001}
        assert why(look({Doc.FRED_SP500: docs.fred(wrong)}), Instrument.SP500) == "disagree"
    # The last figure written with fewer decimals is the same figure.
    near = closes | {last: closes[last] + 0.004}
    assert one(look({Doc.FRED_SP500: docs.fred(near)}), Instrument.SP500).day == last


def test_an_index_waits_for_the_official_close_of_the_day() -> None:
    behind = dict(list(climbing().items())[:-1])
    reading = look({Doc.FRED_NASDAQ: docs.fred(behind)})
    nasdaq = one(reading, Instrument.NASDAQ)
    assert (nasdaq.day, nasdaq.checked_to) == (max(behind), max(behind))
    assert one(reading, Instrument.SP500).day == YESTERDAY


def test_an_index_nobody_official_gives_is_told_if_it_moved_as_they_say() -> None:
    ibex = one(look(), Instrument.IBEX35)
    assert (ibex.standing, ibex.checked_with) == (Standing.IN_LINE, Source.BDE)
    # The bank is a day behind, and the record says so.
    assert (ibex.day, ibex.checked_to) == (YESTERDAY, working_days(YESTERDAY, 2)[0])


def quoted(closes: dict[date, float], known: dict[date, float]) -> dict[Doc, bytes | str]:
    """The Euro Stoxx 50 as EODHD quotes it, and as Banco de España knows it."""
    gained = gains(known, base=950)
    return {
        Doc.EODHD_EUROSTOXX50: docs.eodhd(closes),
        Doc.BDE_INDICATORS: docs.bde(gained, gained),
    }


def test_the_close_of_the_day_before_given_again_is_not_told() -> None:
    """What EODHD gave for the Euro Stoxx 50 on the first day this ran."""
    closes = climbing()
    before, last = sorted(closes)[-2:]
    again = closes | {last: closes[before]}
    # Banco de España has not seen the day yet, and then it has.
    behind = {day: close for day, close in closes.items() if day != last}
    assert why(look(quoted(again, behind)), Instrument.EUROSTOXX50) == "unconfirmed_repeat"
    assert why(look(quoted(again, closes)), Instrument.EUROSTOXX50) == "disagree"
    assert one(look(quoted(again, closes)), Instrument.IBEX35).day == last
    assert why(look({Doc.EODHD_GOLD: docs.eodhd(again)}), Instrument.GOLD) == "unconfirmed_repeat"


def test_a_wrong_day_takes_no_day_with_it_but_the_next() -> None:
    closes = climbing()
    days = sorted(closes)
    for back, told in ((-1, False), (-2, False), (-3, True), (-4, True)):
        wrong = closes | {days[back]: closes[days[back]] * 1.002}
        reading = look(quoted(wrong, closes))
        assert (Instrument.EUROSTOXX50 in {f.instrument for f in reading.figures}) is told
        if not told:
            assert why(reading, Instrument.EUROSTOXX50) == "disagree"


def test_a_series_that_is_another_index_is_not_told() -> None:
    other = {day: 1000.0 + 25 * n for n, day in enumerate(climbing())}
    assert why(look(quoted(other, climbing())), Instrument.EUROSTOXX50) == "disagree"


def test_gold_is_checked_with_the_price_of_this_morning_when_there_is_one() -> None:
    closes = climbing() | {TODAY: 1240.0}
    gold = one(
        look({Doc.NBP_GOLD: docs.nbp_gold(closes), Doc.NBP_DOLLAR: docs.nbp_dollar(closes)}),
        Instrument.GOLD,
    )
    assert (gold.day, gold.checked_to) == (YESTERDAY, YESTERDAY)


@pytest.mark.parametrize("day", [date(2030, 1, 2), date(2030, 1, 3), date(2030, 1, 8)])
def test_a_new_year_begins_the_gains_again_and_the_check_holds(day: date) -> None:
    closes = {d: c for d, c in climbing(day, count=15).items() if d != date(2030, 1, 1)}
    gained = gains(closes, base=950)
    assert gained[max(closes)] < gained[max(d for d in closes if d.year == 2029)]
    changes: dict[Doc, bytes | str] = {
        Doc.EODHD_IBEX35: docs.eodhd(closes),
        Doc.BDE_INDICATORS: docs.bde(gained, gained),
    }
    told = one(look(changes, today=day + timedelta(days=1)), Instrument.IBEX35)
    assert (told.day, told.checked_to) == (day, day)


def test_a_check_that_is_too_far_behind_checks_nothing() -> None:
    closes = climbing()
    old = dict(list(gains(closes, base=950).items())[:-5])
    reading = look({Doc.BDE_INDICATORS: docs.bde(old, old)})
    assert why(reading, Instrument.IBEX35) == "unchecked"
    lone = dict(list(gains(closes, base=950).items())[-1:])
    assert why(look({Doc.BDE_INDICATORS: docs.bde(lone, lone)}), Instrument.IBEX35) == "unchecked"
    past = dict(list(climbing().items())[:-5])
    gold = look({Doc.NBP_GOLD: docs.nbp_gold(past), Doc.NBP_DOLLAR: docs.nbp_dollar(past)})
    assert why(gold, Instrument.GOLD) == "unchecked"


def test_gold_that_leapt_since_the_central_bank_looked_is_held_back() -> None:
    leapt = climbing() | {YESTERDAY: 99_999.0}
    assert why(look({Doc.EODHD_GOLD: docs.eodhd(leapt)}), Instrument.GOLD) == "unconfirmed_jump"


def test_a_leap_nobody_official_has_seen_yet_is_held_back() -> None:
    closes = climbing()
    leapt = closes | {YESTERDAY: closes[YESTERDAY] * 1.2}
    assert why(look({Doc.EODHD_IBEX35: docs.eodhd(leapt)}), Instrument.IBEX35) == (
        "unconfirmed_jump"
    )
    # And told once it is confirmed, because it happens.
    gained = gains(leapt, base=950)
    seen = look({Doc.EODHD_IBEX35: docs.eodhd(leapt), Doc.BDE_INDICATORS: docs.bde(gained, gained)})
    assert one(seen, Instrument.IBEX35).change_pct > 19


@pytest.mark.parametrize("factor", [0.9, 1.1, 1 / docs.GRAMS])
def test_gold_that_is_not_where_the_central_bank_says_is_not_told(factor: float) -> None:
    behind = dict(list(climbing().items())[:-1])
    off = {day: close * factor for day, close in behind.items()}
    assert why(look({Doc.NBP_GOLD: docs.nbp_gold(off)}), Instrument.GOLD) == "disagree"


def test_gold_is_not_told_without_the_rate_its_check_needs() -> None:
    assert why(look({Doc.NBP_DOLLAR: "http_500"}), Instrument.GOLD) == "unchecked"
    other = docs.nbp_dollar({TODAY - timedelta(days=60): 0})
    assert why(look({Doc.NBP_DOLLAR: other}), Instrument.GOLD) == "unchecked"


def test_bitcoin_is_told_if_two_places_it_trades_at_agree_and_at_weekends_too() -> None:
    monday = date(2030, 1, 21)
    bitcoin = one(look(today=monday), Instrument.BITCOIN)
    assert (bitcoin.day, bitcoin.previous_day) == (date(2030, 1, 20), date(2030, 1, 19))
    far = {TODAY - timedelta(days=n): 60_000.0 for n in range(1, 5)}
    assert why(look({Doc.COINBASE_BITCOIN: docs.coinbase(far)}), Instrument.BITCOIN) == "disagree"


def test_a_session_of_a_sunday_evening_is_no_day() -> None:
    monday = date(2030, 1, 21)
    closes = climbing(monday) | {monday - timedelta(days=1): 5.0}
    behind = {day: close for day, close in climbing(monday).items() if day != monday}
    changes: dict[Doc, bytes | str] = {
        Doc.EODHD_GOLD: docs.eodhd(closes),
        Doc.NBP_GOLD: docs.nbp_gold(behind),
        Doc.NBP_DOLLAR: docs.nbp_dollar(behind),
    }
    gold = one(look(changes, today=monday + timedelta(days=1)), Instrument.GOLD)
    assert (gold.day, gold.previous_day) == (monday, date(2030, 1, 18))


def test_a_source_that_fails_takes_only_its_own_figures_with_it() -> None:
    reading = look(
        {
            Doc.EODHD_NASDAQ: "http_402",
            Doc.FRED_SP500: "no_key",
            Doc.EIA_BRENT: b"<html>",
            Doc.ECB_RATES: "timed_out",
        }
    )
    assert why(reading, Instrument.NASDAQ) == "http_402"
    # Not told, though it was read: nothing bears it out.
    assert why(reading, Instrument.SP500) == "unchecked"
    assert why(reading, Instrument.BRENT) == "not_readable"
    assert {left.why for left in reading.left_out if left.instrument.value.endswith("usd")} == {
        "timed_out"
    }
    problems = {state.doc: state.problem for state in reading.reads if state.problem}
    assert problems == {
        Doc.EODHD_NASDAQ: "http_402",
        Doc.FRED_SP500: "no_key",
        Doc.EIA_BRENT: "not_readable",
        Doc.ECB_RATES: "timed_out",
    }
    assert len(reading.figures) == 5


def test_brent_is_told_with_its_own_day_until_it_is_too_old() -> None:
    week_old = working_days(YESTERDAY, 6)[0]
    reading = look({Doc.EIA_BRENT: docs.eia(climbing(week_old))})
    assert one(reading, Instrument.BRENT).day == week_old
    assert f"USD a barrel (+2.58%), close of {week_old}" in written_message(message_of(reading))
    old = look({Doc.EIA_BRENT: docs.eia(climbing(TODAY - timedelta(days=15)))})
    assert why(old, Instrument.BRENT) == "stale"


def test_one_close_alone_says_nothing_of_what_the_market_did() -> None:
    lone = docs.eia({YESTERDAY: 80.0})
    assert why(look({Doc.EIA_BRENT: lone}), Instrument.BRENT) == "too_few_days"


def test_only_what_the_owner_wants_is_asked_for() -> None:
    assert docs_for((Instrument.EURUSD, Instrument.USDJPY)) == (Doc.ECB_RATES,)
    assert set(docs_for(EVERY)) == set(Doc)
    wanted = (Instrument.BITCOIN, Instrument.GOLD)
    reading = look(wanted=wanted)
    assert tuple(figure.instrument for figure in reading.figures) == wanted


def test_a_holiday_nearly_everywhere_is_not_worth_a_message() -> None:
    before = working_days(YESTERDAY, 2)[0]
    stale = all_agree(YESTERDAY, trading=False)
    quiet = look({doc: body for doc, body in stale.items() if doc.source is not Source.KRAKEN})
    assert one(quiet, Instrument.SP500).day == before
    assert markets_closed(quiet)
    assert not markets_closed(look())


@pytest.mark.parametrize(
    ("now", "today", "market_day"),
    [
        # A Tuesday morning tells Monday, and a Saturday one Friday.
        (datetime(2030, 1, 22, 8, 30, tzinfo=UTC), date(2030, 1, 22), date(2030, 1, 21)),
        (datetime(2030, 1, 26, 8, 30, tzinfo=UTC), date(2030, 1, 26), date(2030, 1, 25)),
        (datetime(2030, 1, 28, 8, 30, tzinfo=UTC), date(2030, 1, 28), date(2030, 1, 25)),
        # In summer London is a day ahead for an hour, and bitcoin's day is not over.
        (datetime(2030, 7, 9, 23, 30, tzinfo=UTC), date(2030, 7, 9), date(2030, 7, 8)),
    ],
)
def test_the_day_told_is_the_last_working_day_that_is_over(
    now: datetime, today: date, market_day: date
) -> None:
    assert today_of(now, LONDON) == today
    assert market_day_of(today) == market_day


def test_the_message_says_each_figure_its_day_and_where_it_comes_from() -> None:
    reading = look({Doc.EODHD_NASDAQ: "timed_out"})
    said = written_message(message_of(reading))
    assert said.startswith("Markets, close of 2030-01-23.\n\nINDICES\nS&P 500: 1,231.00 (+2.58%)\n")
    assert "\nEUR/USD: 1.2500 (+0.00%)\n" in said
    assert "\nBitcoin: 50,000 USD at midnight UTC (+0.20%)\n" in said
    assert "\n- S&P 500, Nikkei 225: EODHD, the same close the St. Louis Fed has\n" in said
    assert (
        "- IBEX 35, Euro Stoxx 50: not official, EODHD, in line with Banco de España up to"
        " 2030-01-22, and this close not checked yet\n"
    ) in said
    # Once the bank has the day there is nothing to add.
    gained = gains(climbing(), base=950)
    seen = look({Doc.BDE_INDICATORS: docs.bde(gained, gained)})
    assert "in line with Banco de España\n" in written_message(message_of(seen))
    assert "- EUR/USD, GBP/USD, EUR/GBP, USD/JPY: official, the European Central Bank" in said
    assert said.endswith("Not told today: Nasdaq Composite. Why: af markets")
    assert len(said) < MAX_MESSAGE_CHARS / 2


def test_a_figure_that_did_not_move_is_not_written_as_minus_nothing() -> None:
    days = working_days(YESTERDAY, 2)
    still = docs.ecb({days[0]: (1.250001, 0.8, 150), days[1]: (1.25, 0.8, 150)})
    said = written_message(message_of(look({Doc.ECB_RATES: still})))
    assert "EUR/USD: 1.2500 (+0.00%)" in said


def test_everything_that_can_be_told_has_a_name_a_page_and_a_publisher() -> None:
    assert set(NAMED) == set(PAGES) == set(RECIPES) == set(Instrument)
    assert set(PUBLISHERS) == set(Source)
    assert all(page.startswith("https://") for page in PAGES.values())
    assert all(origin_of(figure) for figure in look().figures)
