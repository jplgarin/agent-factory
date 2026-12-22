"""Which day a period of a bill starts on (docs/SPEND.md).

Both mistakes this code can make are quiet: off by one at the near end, so a day is
counted twice or missed, and off by a month at the far end in January, where the
arithmetic wraps. Each case below is one of those.
"""

from datetime import date

import pytest

from core.spend.periods import earliest_day, earliest_month, first_of_month

TODAY = date(2026, 12, 22)


def test_one_day_is_today_itself() -> None:
    assert earliest_day(TODAY, 1) == TODAY


def test_a_fortnight_counts_today_among_its_days() -> None:
    # Fourteen days ending today is the 9th to the 22nd, which is fourteen dates.
    assert earliest_day(TODAY, 14) == date(2026, 12, 9)
    assert (TODAY - earliest_day(TODAY, 14)).days + 1 == 14


def test_a_period_of_days_crosses_the_year() -> None:
    assert earliest_day(date(2027, 1, 3), 5) == date(2026, 12, 30)


def test_a_period_covers_at_least_one_day() -> None:
    with pytest.raises(ValueError, match="at least one day"):
        earliest_day(TODAY, 0)


def test_the_first_of_the_month_is_the_month_a_day_falls_in() -> None:
    assert first_of_month(TODAY) == date(2026, 12, 1)
    assert first_of_month(date(2026, 12, 1)) == date(2026, 12, 1)


def test_one_month_is_the_month_today_falls_in() -> None:
    assert earliest_month(TODAY, 1) == date(2026, 12, 1)


def test_half_a_year_counts_this_month_among_its_months() -> None:
    # July to December is six months, December among them.
    assert earliest_month(TODAY, 6) == date(2026, 7, 1)


@pytest.mark.parametrize(
    ("today", "months", "first"),
    [
        # The wrap: two months back from January is December of the year before.
        (date(2026, 1, 15), 2, date(2025, 12, 1)),
        (date(2026, 1, 15), 13, date(2025, 1, 1)),
        (date(2026, 1, 15), 1, date(2026, 1, 1)),
        (date(2026, 3, 31), 15, date(2025, 1, 1)),
        (date(2026, 12, 22), 24, date(2025, 1, 1)),
    ],
)
def test_a_period_of_months_wraps_the_year_correctly(
    today: date, months: int, first: date
) -> None:
    assert earliest_month(today, months) == first


def test_a_period_covers_at_least_one_month() -> None:
    with pytest.raises(ValueError, match="at least one month"):
        earliest_month(TODAY, 0)
