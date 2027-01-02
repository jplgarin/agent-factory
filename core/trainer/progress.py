"""His progress: what his weight, his measures, his loads and his aerobic work have done
(docs/TRAINER.md).

It describes and judges nothing: no figure here is called good or bad, and none is set
against an aim. Weight is told as the mean of a week, because a body's weight moves from
one day to the next for reasons that are neither fat nor muscle. The other measures and
the loads are told as the first time and the last in the weeks it looks at. Aerobic work
is told as its minutes, a week at a time.

It reads only what he reported. A week with no weigh-in and an exercise done once are
said to be that, and nothing is filled in.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from core.trainer.log import Bout, Day, Done, history
from core.trainer.measures import TENTH, WEEK, Measure, Measurement, week_mean
from core.trainer.models import Side

# How far back it looks, in whole weeks, so that the oldest week is a whole one.
WEEKS = 12
WINDOW = WEEKS * WEEK
# The days over which it counts how often he trained.
RECENT_DAYS = 28
# The exercises it shows. A reply holds only so many lines.
MOST_LIFTS = 8


@dataclass(frozen=True, slots=True)
class WeekOf:
    """The mean weight of seven days, and how many of them hold a weigh-in."""

    weeks_ago: int
    mean: Decimal
    days: int


@dataclass(frozen=True, slots=True)
class Weight:
    latest: WeekOf
    # The oldest week with a weigh-in, when that is another week.
    first: WeekOf | None

    @property
    def change(self) -> Decimal | None:
        return None if self.first is None else self.latest.mean - self.first.mean

    @property
    def a_week(self) -> Decimal | None:
        """The change for each week between the two, to a tenth of a kilo."""
        if self.first is None or self.change is None:
            return None
        return (self.change / (self.first.weeks_ago - self.latest.weeks_ago)).quantize(TENTH)


@dataclass(frozen=True, slots=True)
class Change:
    """A measure of his body, the first time and the last. The same, when it is one."""

    measure: Measure
    side: Side | None
    first: tuple[date, Decimal]
    last: tuple[date, Decimal]

    @property
    def by(self) -> Decimal | None:
        return None if self.first[0] == self.last[0] else self.last[1] - self.first[1]


@dataclass(frozen=True, slots=True)
class Lift:
    """An exercise he did on more than one day: the first day, the last, and how many."""

    exercise: str
    first: Day
    last: Day
    days: int


@dataclass(frozen=True, slots=True)
class Progress:
    weight: Weight | None
    measures: tuple[Change, ...]
    lifts: tuple[Lift, ...]
    # Exercises with more than one day that did not fit, and exercises done on one day
    # only, which have nothing to be compared with yet.
    more_lifts: int
    done_once: int
    # On how many of the last days he reported sets.
    trained_days: int
    # His aerobic minutes a week at a time, oldest first, from the first week he reported
    # any in to the one that ends today.
    aerobic: tuple[int, ...]

    @property
    def empty(self) -> bool:
        return (
            self.weight is None
            and not self.measures
            and not self.lifts
            and not self.done_once
            and not self.trained_days
            and not self.aerobic
        )


def _within(day: date, today: date, span: timedelta = WINDOW) -> bool:
    return timedelta(0) <= today - day < span


def weight_of(points: Sequence[tuple[date, Decimal]], today: date) -> Weight | None:
    """His weight in means of a week: the latest week with a weigh-in and the oldest.
    Weeks are counted back from today, so the latest may still be filling."""
    weeks: list[WeekOf] = []
    for back in range(WEEKS):
        found = week_mean(points, today - back * WEEK)
        if found is not None:
            weeks.append(WeekOf(back, *found))
    if not weeks:
        return None
    return Weight(latest=weeks[0], first=weeks[-1] if len(weeks) > 1 else None)


def changes(measured: Iterable[tuple[date, Measurement]], today: date) -> tuple[Change, ...]:
    """Every measure but weight, in the order of the list of measures. `measured` is
    oldest first, so of two on one day the one he gave later stands."""
    found: dict[tuple[Measure, Side | None], list[tuple[date, Decimal]]] = {}
    for day, one in measured:
        if one.measure is Measure.WEIGHT or not _within(day, today):
            continue
        days = found.setdefault((one.measure, one.side), [])
        if days and days[-1][0] == day:
            days.pop()
        days.append((day, one.value))
    order = list(Measure)
    return tuple(
        Change(measure, side, days[0], days[-1])
        for (measure, side), days in sorted(
            found.items(), key=lambda item: (order.index(item[0][0]), item[0][1] or "")
        )
    )


def lifts_of(entries: Iterable[tuple[date, Done]], today: date) -> tuple[list[Lift], int]:
    """The exercises he did on more than one day, the ones he did most first, and how
    many he did on one day only."""
    by_exercise = history((day, one) for day, one in entries if _within(day, today))
    often = [
        Lift(exercise, days[0], days[-1], len(days))
        for exercise, days in by_exercise.items()
        if len(days) > 1
    ]
    often.sort(key=lambda one: (-one.days, one.exercise))
    return often, len(by_exercise) - len(often)


def aerobic_weeks(bouts: Iterable[Bout], today: date) -> tuple[int, ...]:
    """His aerobic minutes a week at a time, oldest first, from the first week he reported
    any in. Weeks are counted back from today. One with none after that is a zero."""
    minutes = [0] * WEEKS
    for one in bouts:
        if _within(one.day, today):
            minutes[(today - one.day) // WEEK] += one.minutes
    while minutes and not minutes[-1]:
        minutes.pop()
    return tuple(reversed(minutes))


def progress(
    *,
    measured: Sequence[tuple[date, Measurement]],
    entries: Sequence[tuple[date, Done]],
    bouts: Sequence[Bout] = (),
    today: date,
) -> Progress:
    """What he reported in the last weeks, set side by side. `measured` and `entries`
    are oldest first, and all three may hold days from before the weeks it looks at."""
    weights = [(day, one.value) for day, one in measured if one.measure is Measure.WEIGHT]
    often, once = lifts_of(entries, today)
    recent = timedelta(days=RECENT_DAYS)
    return Progress(
        weight=weight_of(weights, today),
        measures=changes(measured, today),
        lifts=tuple(often[:MOST_LIFTS]),
        more_lifts=max(len(often) - MOST_LIFTS, 0),
        done_once=once,
        trained_days=len({day for day, _ in entries if _within(day, today, recent)}),
        aerobic=aerobic_weeks(bouts, today),
    )
