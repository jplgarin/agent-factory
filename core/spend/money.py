"""How an amount of money is written for the owner to read.

The record keeps a cost to the millionth of a dollar, because that is the scale the
cheap models work at: one call of the mail sorter costs a few ten-thousandths. Written
to the two decimal places money is usually written to, a morning of real work would read
as `0.00`, and a column of zeros that adds up to a real bill is a lie told by rounding.

So the rule here is the one rule: never change the figure. Two decimal places at least,
because that is what an amount of money looks like, and as many more as the figure needs
up to the six the record keeps. `1.50` stays `1.50`, `0.000168` stays `0.000168`. The
columns do not line up as prettily, and that is the right trade: a bill that can be
checked against the record matters more than a tidy table.
"""

from decimal import ROUND_HALF_UP, Decimal

# The smallest amount the record distinguishes: `steps.cost_usd` is `numeric(12, 6)`.
MICRO = Decimal("0.000001")
# What an amount of money looks like, however small it is.
CENTS_PLACES = 2


def written_amount(amount: Decimal) -> str:
    """One amount of money, written so that it says what it is.

    Args:
        amount: What was spent, in US dollars.

    Returns:
        The amount with two decimal places, or more where fewer would change the figure.

    Raises:
        ValueError: If the amount is negative. Nothing here spends backwards, so a
            negative figure means the caller has worked something out wrongly, and
            printing it would hide that.
    """
    if amount < 0:
        raise ValueError("an amount spent is never negative")
    # Only ever rounds below what the record itself keeps, so no stored figure moves.
    kept = amount.quantize(MICRO, rounding=ROUND_HALF_UP)
    exponent = kept.normalize().as_tuple().exponent
    # `normalize` drops the trailing zeros, and what is left says how many places the
    # figure actually needs. An integer normalizes to a positive exponent (100 becomes
    # 1E+2), which needs no places at all, so the floor does the work.
    places = max(CENTS_PLACES, -int(exponent))
    return f"{kept:.{places}f}"
