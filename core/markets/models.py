"""How the markets closed, told to the owner (docs/MARKETS.md).

No model has any part in this. A figure is read by code from an address fixed in code,
checked by code against a second source, and told with its day. What is not official says
so, and what the two sources disagree on is not told at all.

A figure is told only from a source whose terms let its reader keep what he read, because
everything told is kept: in the record, in the history of the workflow and on the
telephone. FRED's do not, so what is read there is compared, and only the outcome stays.
"""

from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

# A figure older than this is not told, and a check older than this checks nothing. Tokyo
# closes for six days at the new year, and Brent is published about once a week.
MAX_AGE_DAYS = 10
WORD = r"^[a-z][a-z0-9_]*$"
MAX_WORD_CHARS = 40


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Instrument(StrEnum):
    """What can be told, in the order it is told."""

    SP500 = "sp500"
    NASDAQ = "nasdaq"
    NIKKEI225 = "nikkei225"
    IBEX35 = "ibex35"
    EUROSTOXX50 = "eurostoxx50"
    GOLD = "gold"
    BRENT = "brent"
    EURUSD = "eurusd"
    GBPUSD = "gbpusd"
    EURGBP = "eurgbp"
    USDJPY = "usdjpy"
    BITCOIN = "bitcoin"


class Source(StrEnum):
    EODHD = "eodhd"
    FRED = "fred"
    EIA = "eia"
    ECB = "ecb"
    BDE = "bde"
    NBP = "nbp"
    KRAKEN = "kraken"
    COINBASE = "coinbase"


class Doc(StrEnum):
    """One document that is asked for. The addresses are where the asking is done
    (integrations/markets/sources.py), so that a key is never near anything kept."""

    EODHD_SP500 = "eodhd_sp500"
    EODHD_NASDAQ = "eodhd_nasdaq"
    EODHD_NIKKEI225 = "eodhd_nikkei225"
    EODHD_IBEX35 = "eodhd_ibex35"
    EODHD_EUROSTOXX50 = "eodhd_eurostoxx50"
    EODHD_GOLD = "eodhd_gold"
    FRED_SP500 = "fred_sp500"
    FRED_NASDAQ = "fred_nasdaq"
    FRED_NIKKEI225 = "fred_nikkei225"
    EIA_BRENT = "eia_brent"
    ECB_RATES = "ecb_rates"
    BDE_INDICATORS = "bde_indicators"
    NBP_GOLD = "nbp_gold"
    NBP_DOLLAR = "nbp_dollar"
    KRAKEN_BITCOIN = "kraken_bitcoin"
    COINBASE_BITCOIN = "coinbase_bitcoin"

    @property
    def source(self) -> Source:
        return Source(self.value.partition("_")[0])


class Close(_Model):
    """One day of one series. The range of the day is there where the source gives it."""

    day: date
    close: Decimal = Field(gt=0, allow_inf_nan=False)
    low: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    high: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)


# A series is in the order of its days, each once.
Series = tuple[Close, ...]


class Standing(StrEnum):
    """What the owner is told a figure is worth."""

    # The body that sets or publishes the figure said it.
    OFFICIAL = "official"
    # Somebody else said it, and it is the same close the official publisher has.
    CONFIRMED = "confirmed"
    # Somebody else said it, and it goes with what an official body publishes.
    IN_LINE = "in_line"
    # Nobody sets a price. Two of the places it is traded at agree.
    AGREED = "agreed"


class Figure(_Model):
    """One figure that may be told."""

    instrument: Instrument
    value: Decimal
    # The day it is the close of.
    day: date
    # Against the close before it, in per cent, and which day that was.
    change_pct: Decimal
    previous_day: date
    source: Source
    standing: Standing
    # What it was checked against, and the newest day that check covers.
    checked_with: Source | None = None
    checked_to: date | None = None


class LeftOut(_Model):
    """One figure that is not told, and the fixed word for why."""

    instrument: Instrument
    why: str = Field(pattern=WORD, max_length=MAX_WORD_CHARS)


class ReadState(_Model):
    """What came of asking for one document. The word for the problem, if there was one."""

    doc: Doc
    problem: str | None = Field(default=None, pattern=WORD, max_length=MAX_WORD_CHARS)


class Reading(_Model):
    """Everything that came of one look at the markets."""

    # The working day the closes are of. A figure of another day says so.
    market_day: date
    figures: tuple[Figure, ...] = Field(default=(), max_length=len(Instrument))
    left_out: tuple[LeftOut, ...] = Field(default=(), max_length=len(Instrument))
    reads: tuple[ReadState, ...] = Field(default=(), max_length=len(Doc))
