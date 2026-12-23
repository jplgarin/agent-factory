"""What is told of the markets, and what is not (docs/MARKETS.md).

Every rule by which a figure is believed is in this file. What they have in common: a
figure that is not official is told only if something official, or a second market where
nothing is official, was read and goes with it. What could not be checked is left out with
a word for why, and never told with less said about it.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from zoneinfo import ZoneInfo

from core.markets import parse
from core.markets.models import (
    MAX_AGE_DAYS,
    Close,
    Doc,
    Figure,
    Instrument,
    LeftOut,
    Reading,
    ReadState,
    Series,
    Standing,
)
from core.markets.parse import NotReadableError
from core.news.feeds import Fetched

HUNDRED = Decimal(100)
# What is kept of a figure: more than is shown, and not every digit of a division.
KEPT_VALUE, KEPT_CHANGE = Decimal("0.000001"), Decimal("0.0001")
# How far apart, in per cent, two closes of the same thing may be and still be one close.
SAME_CLOSE_PCT = Decimal("0.02")
# Bitcoin trades at a different price in each place, and by the end of a day not by much.
SAME_COIN_PCT = Decimal("0.5")
# How many days a check may be behind the figure. A long weekend in Spain or in Poland.
MAX_CHECK_LAG_DAYS = 5
# How many of the days Banco de España publishes are looked at.
DAYS_CHECKED = 6
# What a figure that is ahead of its check may have moved since and be told. More than that
# has happened, and is told once it is confirmed.
MAX_UNCONFIRMED_PCT = Decimal(10)
# How far outside the range of two days of trading the price of a third party may lie.
# It is one moment of one of those days, turned into another currency and back.
GOLD_SLACK_PCT = Decimal("1.5")
GRAMS_IN_AN_OUNCE = Decimal("31.1034768")

# Why a figure is not told. A document that could not be read gives its own word.
STALE, DISAGREE, UNCHECKED = "stale", "disagree", "unchecked"
JUMP, REPEATED = "unconfirmed_jump", "unconfirmed_repeat"
TOO_FEW = "too_few_days"

_SATURDAY = 5
# The series of Banco de España, by its code and by what its name has to hold.
_BDE_SERIES = {
    Instrument.IBEX35: ("DPUDG500SA0", "IBEX"),
    Instrument.EUROSTOXX50: ("DPUDNCHF072", "STOXX"),
}


class _LeaveOutError(Exception):
    """This figure is not told. The message is the fixed word for why."""


@dataclass(frozen=True, slots=True)
class _Told:
    """The two closes a figure is made of, and how far its check reaches."""

    last: Close
    before: Close
    checked_to: date | None = None


def today_of(now: datetime, zone: ZoneInfo) -> date:
    """The day that is not over yet, neither for the owner nor in UTC, which is what the
    days of the exchanges that never close are counted in."""
    utc = now.astimezone(ZoneInfo("UTC")).date()
    return min(now.astimezone(zone).date(), utc)


def market_day_of(today: date) -> date:
    """The last working day before today. Which markets opened on it is not asked."""
    day = today - timedelta(days=1)
    while day.weekday() >= _SATURDAY:
        day -= timedelta(days=1)
    return day


def _over(series: Series, today: date, *, weekends: bool = False) -> Series:
    """The days that are over. A source that has today's row has a session that may still
    be going, and one that trades on Sunday evening has a day nobody calls one."""
    return tuple(
        close
        for close in series
        if close.day < today and (weekends or close.day.weekday() < _SATURDAY)
    )


def _apart_pct(one: Decimal, other: Decimal) -> Decimal:
    return abs(one / other - 1) * HUNDRED


def _last_two(series: Series) -> tuple[Close, Close]:
    if len(series) < 2:
        raise _LeaveOutError(TOO_FEW)
    return series[-1], series[-2]


def _official(series: Series) -> _Told:
    last, before = _last_two(series)
    return _Told(last=last, before=before)


def _same_closes(series: Series, other: Series, tolerance_pct: Decimal) -> _Told:
    """The last two days both sources have a close of, if they have the same. A day only
    one of them has is not told yet: tomorrow both will have it."""
    theirs = {close.day: close.close for close in other}
    last, before = _last_two(tuple(close for close in series if close.day in theirs))
    if any(_apart_pct(close.close, theirs[close.day]) > tolerance_pct for close in (last, before)):
        raise _LeaveOutError(DISAGREE)
    return _Told(last=last, before=before, checked_to=last.day)


def _hold_back(series: Series, confirmed: Decimal, since: date) -> None:
    """What a figure that is ahead of its check has to pass without it: not to have leapt,
    and not to be the close of the day before given again. An index does not close twice
    at one value to its last decimal, and a seller of prices that missed a day does."""
    ahead = [close.close for close in series if close.day >= since]
    if any(one == other for one, other in pairwise(ahead)):
        raise _LeaveOutError(REPEATED)
    if _apart_pct(ahead[-1], confirmed) > MAX_UNCONFIRMED_PCT:
        raise _LeaveOutError(JUMP)


def _borne_out(
    gained: Mapping[date, Decimal], closes: Mapping[date, Decimal]
) -> dict[date, bool | None]:
    """Whether each of the last days both have is the same close in both.

    What is published is what the index gained since the year began. So each day says what
    the index stood at when the year before ended, and every day of a year says the same.
    A day that says otherwise than most of the others is the one that is wrong, and the
    others are not wrong with it. Where that last close of the old year is at hand, it is
    one of them. None if there is nothing to compare a day with."""
    days = sorted(day for day in gained if day in closes)[-DAYS_CHECKED:]
    began = {day: closes[day] / (1 + gained[day] / HUNDRED) for day in days}
    found: dict[date, bool | None] = {}
    for day in days:
        others = [began[other] for other in days if other != day and other.year == day.year]
        if old := [other for other in closes if other.year == day.year - 1]:
            others.append(closes[max(old)])
        same = sum(_apart_pct(began[day], other) <= SAME_CLOSE_PCT for other in others)
        found[day] = 2 * same > len(others) if others else None
    return found


def _same_gains(series: Series, gained: Mapping[date, Decimal]) -> _Told:
    """The last close, if an official body says the index gained what these closes say.
    That body is a day behind, so the last day may be ahead of the check."""
    last, before = _last_two(series)
    closes = {close.day: close.close for close in series}
    borne_out = _borne_out(gained, closes)
    checked_to = max(borne_out, default=date.min)
    if (last.day - checked_to).days > MAX_CHECK_LAG_DAYS or borne_out[checked_to] is None:
        raise _LeaveOutError(UNCHECKED)
    # The close before is told as well, as what the last one is compared with.
    if not all(borne_out.get(day, True) for day in (last.day, before.day, checked_to)):
        raise _LeaveOutError(DISAGREE)
    _hold_back(series, closes[checked_to], checked_to)
    return _Told(last=last, before=before, checked_to=checked_to)


def _in_range(every: Series, over: Series, gold: Series, dollar: Series) -> _Told:
    """The last close of gold, if a central bank's price of it lies where gold traded.

    The bank says which day its price is for and not at which hour of which day it was
    taken, and it is published in the morning. So it is looked for in the range of that
    day and of the trading day before it. This tells a wrong unit, a wrong market or a
    stuck price from a right one, and does not prove the last figure."""
    last, before = _last_two(over)
    rates = {close.day: close.close for close in dollar}
    priced = [close for close in gold if close.day in rates]
    if not priced:
        raise _LeaveOutError(UNCHECKED)
    bank = priced[-1]
    ounce = bank.close * GRAMS_IN_AN_OUNCE / rates[bank.day]
    around = [close for close in every if close.day <= bank.day][-2:]
    lows = [close.low for close in around if close.low is not None]
    highs = [close.high for close in around if close.high is not None]
    if not lows or not highs or (last.day - bank.day).days > MAX_CHECK_LAG_DAYS:
        raise _LeaveOutError(UNCHECKED)
    slack = GOLD_SLACK_PCT / HUNDRED
    if not min(lows) * (1 - slack) <= ounce <= max(highs) * (1 + slack):
        raise _LeaveOutError(DISAGREE)
    checked_to = min(bank.day, last.day)
    _hold_back(over, ounce, checked_to)
    return _Told(last=last, before=before, checked_to=checked_to)


def _ecb_series(rates: Mapping[str, Series], instrument: Instrument) -> Series:
    """The two rates the ECB publishes, and the two that are worked out from them."""
    usd, gbp, jpy = (
        {close.day: close.close for close in rates[currency]} for currency in parse.ECB_CURRENCIES
    )
    ways: dict[Instrument, tuple[dict[date, Decimal], dict[date, Decimal] | None]] = {
        Instrument.EURUSD: (usd, None),
        Instrument.EURGBP: (gbp, None),
        Instrument.GBPUSD: (usd, gbp),
        Instrument.USDJPY: (jpy, usd),
    }
    over, under = ways[instrument]
    return tuple(
        Close(day=day, close=over[day] if under is None else over[day] / under[day])
        for day in sorted(over)
        if under is None or day in under
    )


@dataclass(frozen=True, slots=True)
class Recipe:
    """Which documents a figure needs, and what it is worth when they agree."""

    doc: Doc
    standing: Standing
    checks: tuple[Doc, ...] = ()

    @property
    def docs(self) -> tuple[Doc, ...]:
        return (self.doc, *self.checks)


RECIPES: dict[Instrument, Recipe] = {
    Instrument.SP500: Recipe(Doc.EODHD_SP500, Standing.CONFIRMED, (Doc.FRED_SP500,)),
    Instrument.NASDAQ: Recipe(Doc.EODHD_NASDAQ, Standing.CONFIRMED, (Doc.FRED_NASDAQ,)),
    Instrument.NIKKEI225: Recipe(Doc.EODHD_NIKKEI225, Standing.CONFIRMED, (Doc.FRED_NIKKEI225,)),
    Instrument.IBEX35: Recipe(Doc.EODHD_IBEX35, Standing.IN_LINE, (Doc.BDE_INDICATORS,)),
    Instrument.EUROSTOXX50: Recipe(Doc.EODHD_EUROSTOXX50, Standing.IN_LINE, (Doc.BDE_INDICATORS,)),
    Instrument.GOLD: Recipe(Doc.EODHD_GOLD, Standing.IN_LINE, (Doc.NBP_GOLD, Doc.NBP_DOLLAR)),
    Instrument.BRENT: Recipe(Doc.EIA_BRENT, Standing.OFFICIAL),
    Instrument.EURUSD: Recipe(Doc.ECB_RATES, Standing.OFFICIAL),
    Instrument.GBPUSD: Recipe(Doc.ECB_RATES, Standing.OFFICIAL),
    Instrument.EURGBP: Recipe(Doc.ECB_RATES, Standing.OFFICIAL),
    Instrument.USDJPY: Recipe(Doc.ECB_RATES, Standing.OFFICIAL),
    Instrument.BITCOIN: Recipe(Doc.KRAKEN_BITCOIN, Standing.AGREED, (Doc.COINBASE_BITCOIN,)),
}


def docs_for(wanted: Sequence[Instrument]) -> tuple[Doc, ...]:
    """Every document these figures need, each once."""
    return tuple(dict.fromkeys(doc for one in wanted for doc in RECIPES[one].docs))


class _Desk:
    """The documents of one look, each read when a figure first asks for it."""

    def __init__(self, fetched: Mapping[Doc, Fetched], today: date) -> None:
        self._fetched = fetched
        self._today = today
        self.problems: dict[Doc, str] = {}

    def _read[T](self, doc: Doc, reader: Callable[[bytes], T]) -> T:
        fetched = self._fetched.get(doc, Fetched(problem="not_asked"))
        if fetched.body is None:
            problem = fetched.problem or "unreachable"
        else:
            try:
                return reader(fetched.body)
            except NotReadableError as error:
                problem = str(error)
        self.problems[doc] = problem
        raise _LeaveOutError(problem)

    def _check[T](self, doc: Doc, reader: Callable[[bytes], T]) -> T:
        """A document a figure is checked against. Without it the figure is not wrong, it
        is unchecked, and which document was missing is in the record."""
        try:
            return self._read(doc, reader)
        except _LeaveOutError:
            raise _LeaveOutError(UNCHECKED) from None

    def _quote(self, doc: Doc) -> Series:
        return self._read(doc, parse.eodhd)

    def told(self, instrument: Instrument) -> _Told:
        recipe, today = RECIPES[instrument], self._today
        match instrument:
            case Instrument.SP500 | Instrument.NASDAQ | Instrument.NIKKEI225:
                series = _over(self._quote(recipe.doc), today)
                return _same_closes(
                    series, self._check(recipe.checks[0], parse.fred), SAME_CLOSE_PCT
                )
            case Instrument.IBEX35 | Instrument.EUROSTOXX50:
                series = _over(self._quote(recipe.doc), today)
                code, name = _BDE_SERIES[instrument]
                gained = self._check(
                    recipe.checks[0], lambda body: parse.bde(body, code=code, name=name)
                )
                return _same_gains(series, gained)
            case Instrument.GOLD:
                every = self._quote(recipe.doc)
                gold = self._check(recipe.checks[0], parse.nbp_gold)
                dollar = self._check(recipe.checks[1], parse.nbp_dollar)
                return _in_range(every, _over(every, today), gold, dollar)
            case Instrument.BRENT:
                return _official(_over(self._read(recipe.doc, parse.eia), today))
            case Instrument.EURUSD | Instrument.GBPUSD | Instrument.EURGBP | Instrument.USDJPY:
                rates = self._read(recipe.doc, parse.ecb)
                return _official(_over(_ecb_series(rates, instrument), today))
            case Instrument.BITCOIN:
                series = _over(self._read(recipe.doc, parse.kraken), today, weekends=True)
                return _same_closes(
                    series, self._check(recipe.checks[0], parse.coinbase), SAME_COIN_PCT
                )


def reading_of(
    fetched: Mapping[Doc, Fetched], wanted: Sequence[Instrument], today: date
) -> Reading:
    """What is told of what was read, in the owner's order, and what is not and why."""
    desk, market_day = _Desk(fetched, today), market_day_of(today)
    figures: list[Figure] = []
    left_out: list[LeftOut] = []
    for instrument in wanted:
        recipe = RECIPES[instrument]
        try:
            told = desk.told(instrument)
            if (today - told.last.day).days > MAX_AGE_DAYS:
                raise _LeaveOutError(STALE)
        except _LeaveOutError as why:
            left_out.append(LeftOut(instrument=instrument, why=str(why)))
            continue
        figures.append(
            Figure(
                instrument=instrument,
                value=told.last.close.quantize(KEPT_VALUE),
                day=told.last.day,
                change_pct=((told.last.close / told.before.close - 1) * HUNDRED).quantize(
                    KEPT_CHANGE
                ),
                previous_day=told.before.day,
                source=recipe.doc.source,
                standing=recipe.standing,
                checked_with=recipe.checks[0].source if recipe.checks else None,
                checked_to=told.checked_to,
            )
        )
    return Reading(
        market_day=market_day,
        figures=tuple(figures),
        left_out=tuple(left_out),
        reads=tuple(ReadState(doc=doc, problem=desk.problems.get(doc)) for doc in docs_for(wanted)),
    )


def markets_closed(reading: Reading) -> bool:
    """Whether nothing but what never closes has a close of the day. A holiday nearly
    everywhere is not worth a message of figures that were told before."""
    return not any(
        figure.day == reading.market_day and figure.instrument is not Instrument.BITCOIN
        for figure in reading.figures
    )
