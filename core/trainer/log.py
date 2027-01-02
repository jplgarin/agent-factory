"""What he did, and what follows from it (docs/TRAINER.md).

He reports the sets of an exercise with numbers alone, by the place the exercise has in
the day's session: `1 80 8 8 8 7` is the first exercise, 80 kg, and the repetitions of
each set. And his aerobic work by its minutes: `cardio 30`. Code reads both, so the
commonest things he tells the trainer cost nothing, take no time, and cannot be read
wrong by a model.

From what he lifted, code proposes the load for next time (rule `progression` in
core/trainer/evidence.py). From the cycles he trained in rise the weekly sets, and from
the aerobic work of each cycle the minutes of the next. Nothing here is a model's.
"""

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.trainer.exercises import BY_ID, MAIN, Exercise
from core.trainer.measures import fold
from core.trainer.models import Cycle, Equipment
from core.trainer.progression import next_load

# The rules this module applies, by their names in core/trainer/evidence.py. The load
# itself is raised by rule `progression` and aerobic work by rule `aerobic_cycles`, which
# core/trainer/progression.py applies.
USES = ("smallest_step", "cycles_trained")

MAX_LOAD_KG = Decimal(500)
MAX_REPS = 100
# The seconds of one set of an exercise that is held.
MAX_HOLD_S = 600
# The sets of one exercise in one message, and the exercises in one message.
MAX_SETS_REPORTED = 10
MAX_EXERCISES_REPORTED = 12
HUNDREDTH = Decimal("0.01")
# How far back what he did is looked at. An exercise he has not done for longer starts
# again as if for the first time. Ours.
HISTORY = timedelta(days=90)
# Rule `smallest_step`: the least he can add to each kind of load, in kilos. Ours: gyms
# differ, and the load he reports next time is the one that counts.
STEP_KG: dict[Equipment, Decimal] = {
    Equipment.BARBELL: Decimal("2.5"),
    Equipment.DUMBBELLS: Decimal(2),
    Equipment.KETTLEBELL: Decimal(4),
    Equipment.CABLES: Decimal("2.5"),
    Equipment.MACHINES: Decimal(5),
}
OTHER_STEP_KG = Decimal("2.5")
# Rule `cycles_trained`: a cycle counts when he reported sets on this many of its days.
DAYS_FOR_A_CYCLE = 2
# The most minutes of aerobic work he can report at once, and how far back its day may lie.
# More, or further, and it was misread. Ours.
MAX_BOUT_MIN = 600
BOUT_REACH = timedelta(days=14)
# The bouts of aerobic work in one message.
MAX_BOUTS_REPORTED = 12


class Done(BaseModel):
    """The sets of one exercise, as he did them."""

    model_config = ConfigDict(frozen=True)

    exercise: str
    # What he added to his own weight. Zero is the exercise done with nothing.
    load_kg: Decimal = Field(ge=0, le=MAX_LOAD_KG)
    # The repetitions of each set, or its seconds for an exercise that is held.
    reps: tuple[int, ...] = Field(min_length=1, max_length=MAX_SETS_REPORTED)

    @model_validator(mode="after")
    def _could_be_done(self) -> "Done":
        known = BY_ID.get(self.exercise)
        if known is None:
            raise ValueError("no exercise of the list has this name")
        most = MAX_HOLD_S if known.hold else MAX_REPS
        if any(not 1 <= one <= most for one in self.reps):
            raise ValueError("a set has a number that cannot be its repetitions")
        return self


def done(exercise: str, load_kg: Decimal | float | str, reps: Sequence[int]) -> Done | None:
    """The sets of an exercise, or None if a number of them cannot be right."""
    try:
        load = Decimal(str(load_kg)).quantize(HUNDREDTH)
        return Done(exercise=exercise, load_kg=load, reps=tuple(reps))
    except (ValueError, InvalidOperation):
        return None


@dataclass(frozen=True, slots=True)
class Numbered:
    """Sets reported in the short form, by the place of the exercise in the session."""

    number: int
    load_kg: Decimal
    reps: tuple[int, ...]


# `1 80 8 8 8 7`: the exercise, the kilos, the repetitions of each set. A colon or a full
# stop may follow the exercise and `kg` the kilos. A comma in the kilos is a decimal, so
# what parts the kilos from the first set is a space or an `x`, never a comma.
_NUMBERED = re.compile(
    r"^(\d{1,2})[.:)]?\s+(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:kg|kilos)?"
    r"([\sx]+\d{1,3}(?:[\s,x]+\d{1,3}){0,9})$"
)


def quick_sets(text: str) -> Numbered | None:
    """Sets in the short form, or None if the message is not in that form."""
    match = _NUMBERED.match(fold(text).rstrip(" .!"))
    if match is None:
        return None
    reps = tuple(int(one) for one in re.findall(r"\d+", match.group(3)))
    return Numbered(int(match.group(1)), Decimal(match.group(2).replace(",", ".")), reps)


class Bout(BaseModel):
    """Aerobic work he did on a day. Its minutes count, however few and however he did
    them: rule `aerobic_effort` gives no least length."""

    model_config = ConfigDict(frozen=True)

    day: date
    minutes: int = Field(ge=1, le=MAX_BOUT_MIN)


def bout(day: date, minutes: int, *, today: date) -> Bout | None:
    """Aerobic work he says he did, or None if its day or its minutes cannot be right."""
    if not timedelta(0) <= today - day <= BOUT_REACH or not 1 <= minutes <= MAX_BOUT_MIN:
        return None
    return Bout(day=day, minutes=minutes)


@dataclass(frozen=True, slots=True)
class Timed:
    """Aerobic work reported in the short form, by its minutes."""

    minutes: int
    days_ago: int


_DAYS_AGO = {"hoy": 0, "today": 0, "ayer": 1, "yesterday": 1}
_A_DAY = "|".join(_DAYS_AGO)
# `cardio 30`, and `cardio 30 ayer` when it was yesterday.
_TIMED = re.compile(
    rf"^(?:({_A_DAY}) )?cardio ?:? ?(\d{{1,4}}) ?(?:min|minutos|minutes)?(?: ({_A_DAY}))?$"
)


def quick_aerobic(text: str) -> Timed | None:
    """Aerobic work in the short form, or None if the message is not in that form. What he
    wants to do, or does in a week, is never in it: those are sentences."""
    match = _TIMED.match(fold(text).rstrip(" .!"))
    if match is None or (match.group(1) and match.group(3)):
        return None
    when = match.group(1) or match.group(3) or "hoy"
    return Timed(int(match.group(2)), _DAYS_AGO[when])


@dataclass(frozen=True, slots=True)
class Day:
    """An exercise on one day: the heaviest load he used and every set at that load.
    Lighter sets of the same day are how he warmed up, and count for nothing here."""

    day: date
    load_kg: Decimal
    reps: tuple[int, ...]


def history(entries: Iterable[tuple[date, Done]]) -> dict[str, list[Day]]:
    """What he did of each exercise, a day at a time, oldest first."""
    by_day: dict[tuple[str, date], list[Done]] = {}
    for day, one in entries:
        by_day.setdefault((one.exercise, day), []).append(one)
    found: dict[str, list[Day]] = {}
    for (exercise, day), reported in sorted(by_day.items(), key=lambda item: item[0][1]):
        load = max(one.load_kg for one in reported)
        reps = tuple(rep for one in reported if one.load_kg == load for rep in one.reps)
        found.setdefault(exercise, []).append(Day(day, load, reps))
    return found


def step_of(exercise: Exercise) -> Decimal:
    """The least he can add to an exercise: the largest step of what it is loaded with."""
    steps = [STEP_KG[one] for one in exercise.needs if one in STEP_KG]
    return max(steps, default=OTHER_STEP_KG)


@dataclass(frozen=True, slots=True)
class Proposal:
    """What he did last of an exercise, and the load for next time."""

    last: Day
    load_kg: Decimal

    @property
    def up(self) -> bool:
        return self.load_kg > self.last.load_kg


def proposal(days: Sequence[Day], exercise: Exercise, *, top: int) -> Proposal | None:
    """The load for the next time he does an exercise, from the days he did it, oldest
    first. `top` is the top of the range of repetitions his plan gives it. None if he
    has not done it."""
    if not days:
        return None
    last = days[-1]
    # Only the sessions at the load he used last say whether that load is mastered.
    at_this_load: list[Sequence[int]] = []
    for one in reversed(days):
        if one.load_kg != last.load_kg:
            break
        at_this_load.insert(0, one.reps)
    load = next_load(
        last.load_kg,
        at_this_load,
        top=top,
        small=exercise.pattern not in MAIN,
        step_kg=step_of(exercise),
    )
    return Proposal(last, load)


def _cycle_of(cycle: Cycle, day: date) -> int:
    """Which cycle a day falls in, counted from the one that starts on his first day of
    work. Negative before it."""
    return (day - cycle.first_work_day).days // (cycle.work_days + cycle.off_days)


def cycles_trained(cycle: Cycle, days: Iterable[date], today: date, *, sessions: int) -> int:
    """How many cycles before the one today falls in he trained in: the ones in which he
    reported sets on at least two days, or on one where his plan has one session."""
    this = _cycle_of(cycle, today)
    per_cycle = Counter(_cycle_of(cycle, day) for day in set(days))
    needed = max(1, min(DAYS_FOR_A_CYCLE, sessions))
    return sum(1 for index, count in per_cycle.items() if index < this and count >= needed)


def aerobic_by_cycle(cycle: Cycle, bouts: Iterable[Bout], today: date) -> tuple[int, ...]:
    """The aerobic minutes he reported in each cycle before the one today falls in, oldest
    first. One with none is left out. After as long with none as an exercise is remembered
    for, it starts again. Rule `aerobic_cycles`."""
    standing: list[Bout] = []
    for one in sorted(bouts, key=lambda one: one.day):
        if standing and one.day - standing[-1].day > HISTORY:
            standing.clear()
        standing.append(one)
    if standing and today - standing[-1].day > HISTORY:
        return ()
    minutes: Counter[int] = Counter()
    for one in standing:
        minutes[_cycle_of(cycle, one.day)] += one.minutes
    this = _cycle_of(cycle, today)
    return tuple(total for index, total in sorted(minutes.items()) if index < this)


def aerobic_this_cycle(cycle: Cycle, bouts: Iterable[Bout], today: date) -> int:
    """The aerobic minutes he reported in the cycle today falls in."""
    this = _cycle_of(cycle, today)
    return sum(one.minutes for one in bouts if _cycle_of(cycle, one.day) == this)
