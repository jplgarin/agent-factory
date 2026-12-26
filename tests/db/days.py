"""Days for tests that write one row for each day.

Such a test used to draw its day at random from ten thousand. Two tests of one run then
drew the same day about once in every few runs, and the second found the first one's row
where it expected none. Here no day is given out twice in a run, and none within four
days of another, which leaves room for a test that moves a row to the next day.
"""

import uuid
from datetime import date, timedelta

FIRST = date(1950, 1, 1)
APART_DAYS = 5
DAYS = 2_000
# Every day there is to give, in an order that differs from run to run.
_left = sorted(range(DAYS), key=lambda _: uuid.uuid4().int)


def unused_day() -> date:
    """A day that no other test of this run was given."""
    return FIRST + timedelta(days=APART_DAYS * _left.pop())
