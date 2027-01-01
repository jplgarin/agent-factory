"""On which days of his cycle he trains (docs/TRAINER.md).

A cycle is so many days of work and so many off. He has some minutes on each kind of
day, and a day with too few is no day to train on. The sessions go on the days that are
left, as far from each other as those days allow.
"""

from collections.abc import Collection
from dataclasses import dataclass
from itertools import combinations
from math import comb

from core.trainer.models import Cycle

# The rule this module applies, by its name in core/trainer/evidence.py.
USES = ("spacing",)

# The fewest minutes that make a session.
SHORTEST_SESSION_MIN = 20
# How many days he trains on when he has not said. Ours: enough for every routine that
# trains everything twice, and days left over.
USUAL_DAYS = 4
MOST_DAYS = 6
# Past this many ways of choosing the days, they are spread by a simpler rule.
MOST_WAYS = 20_000


@dataclass(frozen=True, slots=True)
class Placement:
    """The days of a cycle he trains on, counted from its first day of work as zero, and
    the minutes he has on each."""

    days: tuple[int, ...]
    minutes: tuple[int, ...]
    # How many days the cycle has.
    length: int
    # Two of them, at least, are days running.
    back_to_back: bool


def _gaps(days: tuple[int, ...], length: int) -> list[int]:
    """The days from each session to the next, round the cycle."""
    if len(days) < 2:
        return [length]
    following = (*days[1:], days[0])
    return [(later - earlier) % length for earlier, later in zip(days, following, strict=True)]


def longest_run(days: Collection[int], length: int) -> int:
    """The most days running there are among `days`, round a cycle of `length`. All of
    them, when no day of the cycle is left out."""
    if len(days) >= length:
        return length
    longest = 0
    for start in days:
        count = 1
        while (start + count) % length in days:
            count += 1
        longest = max(longest, count)
    return longest


def placement(
    cycle: Cycle, *, work_minutes: int, off_minutes: int, wanted: int | None = None
) -> Placement:
    """Where his sessions go. As many as he asked for, or the usual number, and never
    more than he has days for."""
    length = cycle.work_days + cycle.off_days
    minutes = [work_minutes if day < cycle.work_days else off_minutes for day in range(length)]
    free = [day for day in range(length) if minutes[day] >= SHORTEST_SESSION_MIN]
    count = min(wanted or USUAL_DAYS, len(free), MOST_DAYS)
    if count == 0:
        return Placement(days=(), minutes=(), length=length, back_to_back=False)
    if comb(len(free), count) <= MOST_WAYS:
        # The most evenly apart first: the shortest gap as long as it can be, then the
        # next shortest. Then the days with the most time, then the earliest.
        days = max(
            combinations(free, count),
            key=lambda chosen: (
                tuple(sorted(_gaps(chosen, length))),
                sum(minutes[day] for day in chosen),
                tuple(-day for day in chosen),
            ),
        )
    else:
        days = tuple(free[index * len(free) // count] for index in range(count))
    return Placement(
        days=days,
        minutes=tuple(minutes[day] for day in days),
        length=length,
        back_to_back=count > 1 and 1 in _gaps(days, length),
    )
