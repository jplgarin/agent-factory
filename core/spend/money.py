"""How an amount of money is written for the owner to read.

The record keeps a cost to the millionth of a dollar, because that is the scale the
cheap models work at: one call of the mail sorter costs a few ten-thousandths. Written
to the two decimal places money is usually written to, a morning of real work would read
as `0.00`, and a column of zeros that adds up to a real bill is a lie told by rounding.

So the rule here is the one rule: never change the figure. Two decimal places at least,
because that is what an amount of money looks like, and as many more as the figure needs
up to the six the record keeps. `1.50` stays `1.50`, `0.000168` stays `0.000168`.

A bill is a column of such figures, and a column is read by running an eye down it. So
the amounts of one answer are all written to the same number of places, the most that
any one of them needs (`places_needed`, then `written_amount` with that many). Zeros are
added at the end and nothing is ever taken away: asked to write a figure with fewer
places than it needs, `written_amount` writes what it needs.
"""

from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal

# The smallest amount the record distinguishes: `steps.cost_usd` is `numeric(12, 6)`.
MICRO = Decimal("0.000001")
# What an amount of money looks like, however small it is.
CENTS_PLACES = 2


def _kept(amount: Decimal) -> Decimal:
    """The amount as the record would keep it.

    Raises:
        ValueError: If the amount is negative. Nothing here spends backwards, so a
            negative figure means the caller has worked something out wrongly, and
            printing it would hide that.
    """
    if amount < 0:
        raise ValueError("an amount spent is never negative")
    # Only ever rounds below what the record itself keeps, so no stored figure moves.
    return amount.quantize(MICRO, rounding=ROUND_HALF_UP)


def _needs(kept: Decimal) -> int:
    # `normalize` drops the trailing zeros, and what is left says how many places the
    # figure actually needs. An integer normalizes to a positive exponent (100 becomes
    # 1E+2), which needs no places at all, so the floor does the work.
    return max(CENTS_PLACES, -int(kept.normalize().as_tuple().exponent))


def places_needed(amounts: Iterable[Decimal]) -> int:
    """How many decimal places a column of amounts is written to.

    Args:
        amounts: Every amount that will stand in the same column.

    Returns:
        The most places any one of them needs, and two for a column that is empty or
        needs none, so that all of them can be written alike without changing any.
    """
    return max((_needs(_kept(amount)) for amount in amounts), default=CENTS_PLACES)


def written_amount(amount: Decimal, places: int = CENTS_PLACES) -> str:
    """One amount of money, written so that it says what it is.

    Args:
        amount: What was spent, in US dollars.
        places: How many decimal places the column it stands in is written to.

    Returns:
        The amount with that many decimal places, or with as many as it needs if that is
        more. It is never rounded to fit.

    Raises:
        ValueError: If the amount is negative.
    """
    kept = _kept(amount)
    return f"{kept:.{max(places, _needs(kept))}f}"
