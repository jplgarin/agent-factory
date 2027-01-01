"""A session he cannot do on its day, done on another (docs/TRAINER.md).

His plan is a cycle that repeats, and is worked out from his profile every time it is
asked for. A move is the one thing said of a date and not of the cycle: the session the
plan puts on one date is done on another, that once. It is two dates and nothing else,
kept with his profile once he has said yes to it, and the plan stays as it was.

A move holds only while it still makes sense. If the plan no longer has a session on the
first date, or has one of its own on the second, or he has no time there any more, the
move is as if it were not there. So nothing has to be put right when his shifts change.

Which day is offered is code's to say (rule `moved_session`), and he can name another.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from core.trainer.conditioning import Follows
from core.trainer.models import DAYS_IN_A_WEEK, Move, Profile
from core.trainer.plan import Kind, Session
from core.trainer.planning import CyclePlan, day_in_cycle
from core.trainer.schedule import SHORTEST_SESSION_MIN, longest_run

# The rule this module applies, by its name in core/trainer/evidence.py.
USES = ("moved_session",)

# As many days running as a move may leave him with, where his plan has no more: what
# the study the rule rests on tried.
DAYS_RUNNING = 3
DAY = timedelta(days=1)
# How far from its own day a session is offered. Further, and what it made up for is
# another week's. Ours, and he can still ask for a day that is further.
OFFERED_WITHIN = DAY * DAYS_IN_A_WEEK


class Why(StrEnum):
    """Why a session is not moved."""

    # The day he names holds no session.
    NO_SESSION = "no_session"
    # It holds aerobic work and no lifting, and that is let go and not moved.
    AEROBIC = "aerobic"
    # He reported sets on it, so it was done.
    TRAINED = "trained"
    # No other day will do.
    NOWHERE = "nowhere"
    # What is wrong with the day he asked to move it to.
    PAST = "past"
    TAKEN = "taken"
    NO_TIME = "no_time"
    TOO_FAR = "too_far"
    # Something else he said waits for his yes, and he is asked one thing at a time.
    WAITS = "waits"


@dataclass(frozen=True, slots=True)
class Held:
    """The session of a date, as it is done on it."""

    # The date his plan puts it on. Another one, if it was moved here.
    planned: date
    session: Session
    follows: Follows
    # The minutes it was cut to, or None if it is whole.
    cut_to: int | None = None


@dataclass(frozen=True, slots=True)
class Offer:
    """A move that can be made, and what he should know of it before he says yes."""

    move: Move
    # The date the session was to be done on, which is not where the plan puts it if it
    # had been moved before.
    missed: date
    kind: Kind
    # How many days running he would train with it.
    running: int
    # More of them than the trainer would have chosen.
    crowded: bool
    # The minutes the session is cut to on its new day, or None if it is whole.
    cut_to: int | None
    # The aerobic minutes that day has of its own. The session takes their place.
    aerobic_min: int = 0


def minutes_on(profile: Profile, on: date) -> int:
    """The minutes he has on a date, by the kind of day it is in his cycle."""
    place = day_in_cycle(profile, on)
    if place is None or profile.cycle is None:
        return 0
    worked = place < profile.cycle.work_days
    return (profile.work_day_minutes if worked else profile.off_day_minutes) or 0


def _planned(profile: Profile, plan: CyclePlan, on: date) -> bool:
    """Whether his plan, with no move, has a session on a date."""
    return day_in_cycle(profile, on) in plan.placement.days


def holds(profile: Profile, plan: CyclePlan, move: Move) -> bool:
    """Whether a move still makes sense with the plan he has now."""
    return (
        _planned(profile, plan, move.day)
        and not _planned(profile, plan, move.to)
        and minutes_on(profile, move.to) >= SHORTEST_SESSION_MIN
    )


def in_force(profile: Profile, plan: CyclePlan) -> tuple[Move, ...]:
    return tuple(one for one in profile.moves if holds(profile, plan, one))


def to_come(profile: Profile, plan: CyclePlan, today: date) -> tuple[Move, ...]:
    """The moves that still say something of today or of a day after it."""
    return tuple(one for one in in_force(profile, plan) if max(one.day, one.to) >= today)


def moved_from(profile: Profile, plan: CyclePlan, on: date) -> Move | None:
    """The move that took the session of a date away, or None."""
    return next((one for one in in_force(profile, plan) if one.day == on), None)


def _origin(profile: Profile, plan: CyclePlan, on: date) -> date | None:
    """The date his plan gives the session he does on `on`, or None if he does none."""
    for one in in_force(profile, plan):
        if one.to == on:
            return one.day
        if one.day == on:
            return None
    return on if _planned(profile, plan, on) else None


def _as_done(
    profile: Profile, plan: CyclePlan, planned: date, on: date, minutes: int | None
) -> Held:
    """The session the plan gives `planned`, as it is done on `on`. Cut to `minutes` if
    he said he has only those, and to the minutes of `on` if that is not its own day."""
    place = plan.placement.days.index(day_in_cycle(profile, planned) or 0)
    session, follows = plan.strength.sessions[place], plan.conditioning.sessions[place]
    room = [] if minutes is None else [minutes]
    if planned != on:
        room.append(minutes_on(profile, on))
    least = min(room, default=None)
    if least is None or least >= session.minutes + follows.minutes:
        return Held(planned, session, follows)
    session, follows = plan.cut_to(plan.placement.days[place], least)
    return Held(planned, session, follows, cut_to=least)


def held_on(
    profile: Profile, plan: CyclePlan, on: date, *, minutes: int | None = None
) -> Held | None:
    """The session he does on a date, moves and all, or None if he does none.
    `minutes`: what he has that day, when it is not what his days usually give."""
    planned = _origin(profile, plan, on)
    return None if planned is None else _as_done(profile, plan, planned, on, minutes)


def aerobic_on(profile: Profile, plan: CyclePlan, on: date) -> int:
    """The aerobic minutes a date has of its own, on a day with no lifting. None on one
    that holds a session, moved there or not: the session takes their place."""
    place = day_in_cycle(profile, on)
    if place is None or _origin(profile, plan, on) is not None:
        return 0
    return plan.aerobic_at(place)


def _running(days: Collection[date], on: date) -> int:
    """How many days running he lifts, counting `on`."""
    first, last = on, on
    while first - DAY in days:
        first -= DAY
    while last + DAY in days:
        last += DAY
    return (last - first).days + 1


def _most_running(plan: CyclePlan) -> int:
    """The most days running a move may leave: as many as his plan has, or three."""
    length, days = plan.placement.length, set(plan.placement.days)
    longest = longest_run(days, length)
    # A cycle he trains on every day of has no more days running than it has days.
    return longest if len(days) == length else max(longest, DAYS_RUNNING)


def moved(
    profile: Profile,
    plan: CyclePlan,
    *,
    missed: date,
    today: date,
    to: date | None = None,
    trained: Collection[date] = (),
    barred: Collection[date] = (),
) -> Offer | Why:
    """Where the session of `missed` can go. To the day he asks for, if it can hold it,
    or to the best there is. Rule `moved_session`.

    `trained`: the days he reported sets on. `barred`: other days he has just said he
    cannot train on."""
    planned = _origin(profile, plan, missed)
    if planned is None:
        return Why.AEROBIC if aerobic_on(profile, plan, missed) else Why.NO_SESSION
    if missed in trained:
        return Why.TRAINED
    length = plan.placement.length
    # Every day he trains on around it, without the one he misses.
    near = (missed + DAY * apart for apart in range(-2 * length, 2 * length + 1))
    others = {one for one in near if one != missed and _origin(profile, plan, one) is not None}

    own = _as_done(profile, plan, planned, planned, None)
    usual = own.session.minutes + own.follows.minutes

    def wrong(on: date) -> Why | None:
        if on < today:
            return Why.PAST
        if abs(on - planned) >= DAY * length:
            # From there on it is that session's turn again.
            return Why.TOO_FAR
        if on in others or on in trained or (on != planned and _planned(profile, plan, on)):
            return Why.TAKEN
        return Why.NO_TIME if minutes_on(profile, on) < SHORTEST_SESSION_MIN else None

    most = _most_running(plan)
    if to is None:
        # The days he said he cannot train on stay out, and so does the one its session
        # was taken from before.
        cannot = {missed, *barred, *(one.day for one in profile.moves)}
        week = range(-OFFERED_WITHIN.days, OFFERED_WITHIN.days + 1)
        free = [
            one
            for one in (missed + DAY * apart for apart in week)
            if one not in cannot and wrong(one) is None and _running(others, one) <= most
        ]
        if not free:
            return Why.NOWHERE
        # The most rest on both sides, then the fewest days running, then the most of the
        # session, then a day with nothing on it, then the nearest.
        to = max(
            free,
            key=lambda one: (
                min((abs(one - other).days for other in others), default=length),
                -_running(others, one),
                min(minutes_on(profile, one), usual),
                not aerobic_on(profile, plan, one),
                -abs((one - missed).days),
                -one.toordinal(),
            ),
        )
    else:
        problem = Why.TAKEN if to == missed else wrong(to)
        if problem is not None:
            return problem
    running = _running(others, to)
    return Offer(
        move=Move(day=planned, to=to),
        missed=missed,
        kind=own.session.kind,
        running=running,
        crowded=running > most,
        cut_to=_as_done(profile, plan, planned, to, None).cut_to,
        aerobic_min=aerobic_on(profile, plan, to),
    )
