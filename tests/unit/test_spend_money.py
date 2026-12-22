"""How an amount of money is written (docs/SPEND.md).

The one thing these pin down is that the figure never changes. A morning of the mail
sorter costs a few ten-thousandths of a dollar, and the whole point of a bill is lost if
that reads as nothing.
"""

from decimal import Decimal

import pytest

from core.spend.money import places_needed, written_amount


@pytest.mark.parametrize(
    ("amount", "written"),
    [
        ("0", "0.00"),
        ("1.5", "1.50"),
        ("100", "100.00"),
        ("12.34", "12.34"),
        # What the record keeps for one call of the cheapest model.
        ("0.000168", "0.000168"),
        ("0.000001", "0.000001"),
        # A figure between a cent and nothing keeps every place it needs.
        ("0.004", "0.004"),
        ("0.0149", "0.0149"),
        # A cent is a cent, written the way money is written.
        ("0.01", "0.01"),
        ("0.010000", "0.01"),
    ],
)
def test_an_amount_is_written_without_changing_it(amount: str, written: str) -> None:
    assert written_amount(Decimal(amount)) == written


def test_a_real_cost_is_never_written_as_nothing() -> None:
    # The failure this guards against: two decimal places, and a month of real work
    # reading as a column of zeros that adds up to a bill.
    for amount in ("0.000168", "0.0005", "0.009"):
        assert written_amount(Decimal(amount)) != "0.00"


def test_two_places_at_least_so_an_amount_looks_like_money() -> None:
    assert written_amount(Decimal("7")) == "7.00"


def test_below_what_the_record_keeps_it_rounds_and_nothing_stored_moves() -> None:
    # `steps.cost_usd` is numeric(12, 6), so nothing stored has a seventh place. A
    # figure that does was worked out here, and rounding it changes no record.
    assert written_amount(Decimal("0.0000005")) == "0.000001"
    assert written_amount(Decimal("0.0000004")) == "0.00"


def test_spending_backwards_is_a_mistake_and_says_so() -> None:
    with pytest.raises(ValueError, match="never negative"):
        written_amount(Decimal("-0.01"))


@pytest.mark.parametrize(
    ("column", "places"),
    [
        # Whole cents all the way down: money as it is usually written.
        (["12.34", "7", "0.5"], 2),
        # One small figure decides for the whole column.
        (["12.34", "0.000168"], 6),
        (["1.5", "0.004"], 3),
        # A column with nothing in it, and one of nothing but zeros.
        ([], 2),
        (["0", "0.000000"], 2),
    ],
)
def test_a_column_is_written_to_the_most_places_any_of_its_amounts_needs(
    column: list[str], places: int
) -> None:
    assert places_needed(Decimal(amount) for amount in column) == places


def test_in_a_column_an_amount_gains_zeros_and_keeps_its_figure() -> None:
    assert written_amount(Decimal("1.5"), 6) == "1.500000"
    assert written_amount(Decimal("0"), 6) == "0.000000"
    assert Decimal(written_amount(Decimal("0.021"), 6)) == Decimal("0.021")


def test_an_amount_is_never_rounded_to_fit_the_places_it_is_given() -> None:
    # Whoever calls it with too few places gets the figure and not a rounder one.
    assert written_amount(Decimal("0.000168"), 2) == "0.000168"
    assert written_amount(Decimal("0.004"), 2) == "0.004"


def test_a_column_with_a_negative_amount_in_it_is_a_mistake_too() -> None:
    with pytest.raises(ValueError, match="never negative"):
        places_needed([Decimal("1"), Decimal("-0.01")])
