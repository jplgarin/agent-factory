"""The days the database tests are given never repeat within a run (tests/db/days.py)."""

from datetime import timedelta
from itertools import pairwise

from tests.db import days

TAKEN = 50


def test_no_day_is_given_twice_and_none_is_next_to_another() -> None:
    given = sorted(days.unused_day() for _ in range(TAKEN))
    assert len(set(given)) == TAKEN
    apart = timedelta(days=days.APART_DAYS)
    assert all(later - earlier >= apart for earlier, later in pairwise(given))
    assert all(days.FIRST <= one < days.FIRST + timedelta(days=10_000) for one in given)
    # Far more days than the tests of a run ask for.
    assert days.DAYS >= 20 * TAKEN
