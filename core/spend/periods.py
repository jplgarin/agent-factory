"""The calendar arithmetic a bill needs, kept in one place and on its own.

Working out which day a period starts on is where this kind of code goes wrong: off by
one at the near end, or off by a month at the far end in January. Both are quiet
mistakes, since the answer still looks like a bill. So each of these is a function that
takes a day and gives a day, and the tests state what each one answers.
"""

from datetime import date, timedelta

MONTHS_IN_YEAR = 12


def earliest_day(today: date, days: int) -> date:
    """The first day of a period of `days` days that ends with `today`, included.

    Args:
        today: The last day of the period.
        days: How many days the period covers, today among them.

    Returns:
        The first day of the period. One day asked for gives `today` itself.

    Raises:
        ValueError: If fewer than one day is asked for.
    """
    if days < 1:
        raise ValueError("a period covers at least one day")
    return today - timedelta(days=days - 1)


def first_of_month(day: date) -> date:
    """The first day of the month `day` falls in."""
    return day.replace(day=1)


def earliest_month(today: date, months: int) -> date:
    """The first day of a period of `months` months that ends with the month of `today`.

    Args:
        today: A day in the last month of the period.
        months: How many months the period covers, that one among them.

    Returns:
        The first day of the period's first month. One month asked for gives the first
        day of today's own month.

    Raises:
        ValueError: If fewer than one month is asked for.
    """
    if months < 1:
        raise ValueError("a period covers at least one month")
    # Counted in months since year zero, so December to January needs no special case.
    since_zero = today.year * MONTHS_IN_YEAR + (today.month - 1) - (months - 1)
    return date(since_zero // MONTHS_IN_YEAR, since_zero % MONTHS_IN_YEAR + 1, 1)
