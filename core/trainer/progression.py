"""How the work rises from one cycle to the next (docs/TRAINER.md).

Four kinds of work, each with its own rule in core/trainer/evidence.py. The load of a
lift goes up when what he did says it can, and so do aerobic minutes. Stretching and
jumps go up a little every cycle, to a ceiling. Where a source gives the figure it is the
source's, and where it does not the figure is ours and the rule says so.
"""

from collections.abc import Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from core.trainer.models import DAYS_IN_A_WEEK

# The rules this module applies, by their names in core/trainer/evidence.py.
USES = (
    "progression",
    "no_deload",
    "cardio_target",
    "cardio_progression",
    "aerobic_cycles",
    "longest_run",
    "intervals",
    "stretching",
    "agility",
)

# Rule `progression`: the load goes up by 2 to 10%, the smaller step for small muscles.
SMALL_STEP = Decimal("0.025")
LARGE_STEP = Decimal("0.05")
MOST = Decimal("0.10")
# How many sessions running he has to reach the top of the range in.
SESSIONS_AT_THE_TOP = 2

# Rule `cardio_target`: minutes a week of moderate effort, a vigorous one counting as two.
CARDIO_AIM_MIN = 150
VIGOROUS_COUNTS = 2
# Rule `cardio_progression`: a tenth more after each cycle he did them in. Where he starts
# from nothing, and the tenth itself, are ours.
CARDIO_RISE = Decimal("1.10")
CARDIO_FROM_NOTHING_MIN = 40
# Rule `aerobic_cycles`: the part of a cycle's aerobic minutes that counts as having done
# them. Ours.
ENOUGH_AEROBIC = Decimal("0.75")
# Rule `intervals`: one session of intervals once he does this much a week. Ours.
INTERVALS_FROM_MIN = 90
# Rule `longest_run`: a run is at most this much longer than his longest in 30 days.
LONGEST_RUN_RISE = Decimal("1.10")

# Rule `stretching`: minutes a week for a muscle, and in one session. The ceilings are
# the source's. The start and the rise are ours.
STRETCH_START_MIN, STRETCH_WEEK_MAX_MIN, STRETCH_SESSION_MAX_MIN = 2, 8, 3
# One hold of a stretch. The longest the source gives for one.
STRETCH_HOLD_S = 30
# Rule `agility`: jumps and changes of direction in a session. All of it is ours.
CONTACTS_START, CONTACTS_MAX = 30, 80
CONTACTS_RISE = Decimal("1.10")
AGILITY_SESSIONS_A_CYCLE = 2


def next_load(
    load_kg: Decimal,
    recent: Sequence[Sequence[int]],
    *,
    top: int,
    small: bool,
    step_kg: Decimal,
) -> Decimal:
    """The load for next time. `recent` is the repetitions of each set in his last
    sessions of this exercise at this load, newest last.

    It goes up only if every set of the last two sessions reached the top of the range.
    Then by the smallest thing he can add that is at least the rule's share, and never
    by more than a tenth unless one step of his plates is more than that.
    """
    last = recent[-SESSIONS_AT_THE_TOP:]
    earned = len(last) == SESSIONS_AT_THE_TOP and all(
        sets and all(reps >= top for reps in sets) for sets in last
    )
    if not earned or load_kg <= 0 or step_kg <= 0:
        return load_kg
    wanted = load_kg * (SMALL_STEP if small else LARGE_STEP)
    steps = max((wanted / step_kg).to_integral_value(rounding=ROUND_CEILING), Decimal(1))
    most = (load_kg * MOST / step_kg).to_integral_value(rounding=ROUND_FLOOR)
    return load_kg + step_kg * max(min(steps, most), Decimal(1))


def cardio_minutes(now_a_week: int, cycles_done: int) -> int:
    """The moderate minutes a week to aim at this cycle, from what he did before the
    plan began. `cycles_done`: the cycles he did them in. Somebody who already does more
    than the aim keeps what he does."""
    start = now_a_week if now_a_week > 0 else CARDIO_FROM_NOTHING_MIN
    if start >= CARDIO_AIM_MIN:
        return start
    return min(int(start * CARDIO_RISE ** max(cycles_done, 0)), CARDIO_AIM_MIN)


def cardio_end(now_a_week: int) -> int:
    """Where the weekly minutes stop rising: the aim, or what he did before the plan if
    that was more."""
    return max(now_a_week, CARDIO_AIM_MIN)


def kept_up(did: int, planned: int) -> bool:
    """Whether he did enough of the aerobic minutes of a cycle for the next ones to rise."""
    return planned > 0 and did >= planned * ENOUGH_AEROBIC


def moderate_minutes(moderate: int, vigorous: int) -> int:
    """Minutes of both kinds as minutes of moderate effort."""
    return moderate + vigorous * VIGOROUS_COUNTS


def with_intervals(minutes_a_week: int) -> bool:
    """Whether one of the cycle's aerobic sessions is intervals."""
    return minutes_a_week >= INTERVALS_FROM_MIN


def longest_run(longest_in_30_days: Decimal) -> Decimal:
    """The longest he should run in one go, in the unit he gave."""
    return (longest_in_30_days * LONGEST_RUN_RISE).quantize(Decimal("0.1"), rounding=ROUND_FLOOR)


def stretch_minutes(cycles_done: int) -> int:
    """Minutes of static stretching a week for each muscle that needs it."""
    return min(STRETCH_START_MIN + max(cycles_done, 0), STRETCH_WEEK_MAX_MIN)


def stretch_holds(cycles_done: int, *, sessions: int, cycle_days: int) -> int:
    """How many holds a muscle is given in each session of his cycle: the week's minutes
    spread over his sessions in whole holds. Never more in a session than its ceiling,
    and one at least, since less than a hold is no stretch."""
    if sessions <= 0 or cycle_days <= 0:
        return 0
    a_week = stretch_minutes(cycles_done) * 60
    each = a_week * cycle_days // (DAYS_IN_A_WEEK * sessions * STRETCH_HOLD_S)
    return max(1, min(each, STRETCH_SESSION_MAX_MIN * 60 // STRETCH_HOLD_S))


def contacts(cycles_done: int) -> int:
    """Jumps and changes of direction in one session, this far into the plan."""
    risen = Decimal(CONTACTS_START) * CONTACTS_RISE ** max(cycles_done, 0)
    return min(int(risen), CONTACTS_MAX)
