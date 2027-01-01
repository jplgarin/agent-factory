"""The aerobic work and the stretching of a cycle (docs/TRAINER.md).

A quarter of the minutes of a session is kept for what follows the lifting. Stretching
comes out of that quarter first, for the muscles he says are tight and for no other, and
aerobic work has the rest. Both start low and rise by the rules of
core/trainer/progression.py until there is no more room: stretching with the cycles he
trains in, and aerobic work after the ones he did it in. What does not fit is counted and
told, and never squeezed in.

The quarter is ours, so it is his to change: he can say how many aerobic minutes he
wants in a session, more or fewer or none, and the lifting has what that leaves.

Aerobic work can have days of its own as well, among the ones with no lifting. It has
none until he says how many minutes he can do on such a day. Then it goes there first,
and only what those days do not hold follows the lifting.

Nothing here is kept. It is worked out from his profile each time, as the lifting is.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum

from core.trainer.models import DAYS_IN_A_WEEK, Area, Tight
from core.trainer.progression import (
    STRETCH_HOLD_S,
    cardio_end,
    cardio_minutes,
    kept_up,
    stretch_holds,
)
from core.trainer.schedule import SHORTEST_SESSION_MIN, longest_run

# The rules this module applies, by their names in core/trainer/evidence.py.
USES = ("session_share", "concurrent", "aerobic_effort", "aerobic_days", "aerobic_ways")

# Rule `session_share`: one part in this many of a session is kept for what follows the
# lifting, and one part in this many of that is the most that stretching takes.
SHARE = 4
STRETCH_SHARE = 4
SHORTEST_BLOCK_MIN = 5
# A muscle is stretched on one side and then on the other.
SIDES = 2
# Rule `aerobic_effort`: moderate, as he is told it, out of 10.
MODERATE = (5, 6)


class Way(StrEnum):
    """A way of doing aerobic work, for him to choose among."""

    WALK = "walk"
    BIKE = "bike"
    ELLIPTICAL = "elliptical"
    ROW = "row"
    RUN = "run"


# Rule `aerobic_ways`: the parts of the body each one asks the most of, and is left out
# for when they hurt. The bicycle is left out for none, so there is always one to offer.
_LOADS: dict[Way, frozenset[Area]] = {
    Way.WALK: frozenset({Area.ANKLE}),
    Way.BIKE: frozenset(),
    Way.ELLIPTICAL: frozenset({Area.ANKLE}),
    Way.ROW: frozenset(
        {
            Area.KNEE,
            Area.HIP,
            Area.LOWER_BACK,
            Area.UPPER_BACK,
            Area.SHOULDER,
            Area.ELBOW,
            Area.WRIST,
        }
    ),
    Way.RUN: frozenset({Area.KNEE, Area.ANKLE, Area.HIP, Area.LOWER_BACK}),
}


def ways(sore: Collection[Area] = ()) -> tuple[Way, ...]:
    """The ways of doing aerobic work that suit what hurts."""
    return tuple(way for way in Way if not _LOADS[way] & set(sore))


@dataclass(frozen=True, slots=True)
class Stretch:
    muscle: Tight
    # How many times it is held on each side.
    holds: int


@dataclass(frozen=True, slots=True)
class Follows:
    """What follows the lifting in one session. Aerobic work first, then stretching."""

    aerobic_min: int = 0
    stretches: tuple[Stretch, ...] = ()

    @property
    def stretch_min(self) -> int:
        seconds = sum(one.holds for one in self.stretches) * STRETCH_HOLD_S * SIDES
        return -(-seconds // 60)

    @property
    def minutes(self) -> int:
        return self.aerobic_min + self.stretch_min


@dataclass(frozen=True, slots=True)
class Wishes:
    """What he has said of what follows the lifting, with what the rule makes of it."""

    # The most aerobic minutes he wants in a session. None while he has not said, and
    # then it is what the share that is kept leaves.
    aerobic: int | None = None
    tight: tuple[Tight, ...] = ()
    # The holds the rule gives each tight muscle in a session.
    holds: int = 0


@dataclass(frozen=True, slots=True)
class OwnDay:
    """A day of the cycle with no lifting and aerobic minutes of its own."""

    # Counted from his first day of work as zero, as the days of his sessions are.
    day: int
    aerobic_min: int


@dataclass(frozen=True, slots=True)
class OwnDays:
    """The days with no lifting that aerobic work may go on."""

    # In the order they come into use, each with the most minutes he can do on it.
    rooms: tuple[OwnDay, ...] = ()
    # The days of every cycle that are left with nothing so that he rests, when that is
    # what keeps aerobic work off a day he gave minutes for. Zero when nothing is kept off.
    rest: int = 0


NO_OWN_DAYS = OwnDays()


@dataclass(frozen=True, slots=True)
class Conditioning:
    """The aerobic work and the stretching of a cycle, a session and a day at a time.

    Two of these with the same sessions and the same days are the same: the rest says
    where they came from and where they are going, and changes nothing he does."""

    sessions: tuple[Follows, ...]
    # The days with no lifting that hold aerobic work now, in the order of the cycle.
    days: tuple[OwnDay, ...]
    # The aerobic minutes a week the rule asks for this far into the plan, and the
    # minutes a week his sessions and those days hold.
    asked_week: int = field(compare=False)
    held_week: int = field(compare=False)
    # Neither a session nor a day of its own has room for a minute more.
    full: bool = field(compare=False)
    wishes: Wishes = field(compare=False)
    own: OwnDays = field(compare=False)
    # The aerobic minutes each session has once the weekly minutes have risen as far as
    # they go. What is kept of a session past that is never used for it.
    in_the_end: tuple[int, ...] = field(compare=False)
    # He has not said how much he does now, so it starts as for somebody who does none.
    start_assumed: bool = field(compare=False)
    # The cycles he did his aerobic work in, each of which raised it.
    risen: int = field(compare=False)

    @property
    def a_cycle(self) -> int:
        """The aerobic minutes of a whole cycle."""
        return sum(one.aerobic_min for one in (*self.sessions, *self.days))

    def held(self, left: Sequence[int], *, cycle_days: int) -> "Conditioning":
        """The same, with each session held to the minutes its lifting leaves. Whether
        there is room for more is still told by the room he gave, not by this."""
        sessions = tuple(held_to(one, room) for one, room in zip(self.sessions, left, strict=True))
        return replace(self, sessions=sessions, held_week=_a_week(sessions, self.days, cycle_days))

    def cut(self, index: int, minutes: int) -> Follows:
        """What follows the lifting of a session on a day he has only these minutes:
        what a day that short holds, and never more than was planned."""
        planned, today = self.sessions[index], most(minutes, self.wishes, turn=index)
        return Follows(
            aerobic_min=_block(min(planned.aerobic_min, today.aerobic_min)),
            stretches=today.stretches,
        )


def kept(minutes: int) -> int:
    """The minutes of a session kept for what follows the lifting. None, when the
    lifting would be left with less than a session needs."""
    share = minutes // SHARE
    return share if minutes - share >= SHORTEST_SESSION_MIN else 0


def lifting(minutes: int) -> int:
    """The minutes of a session that the lifting has."""
    return minutes - kept(minutes)


def _block(minutes: int) -> int:
    return minutes if minutes >= SHORTEST_BLOCK_MIN else 0


def _stretches(room: int, tight: Sequence[Tight], holds: int, *, turn: int) -> tuple[Stretch, ...]:
    """The stretches of one session, in its share of the minutes that follow the
    lifting. Every tight muscle gets the same holds, as many as the rule gives and the
    room allows. Where the room does not hold one hold of each, as many muscles as fit
    are stretched, and `turn` moves on which ones."""
    if not tight or holds <= 0:
        return ()
    room_s = room * 60 // STRETCH_SHARE
    each = min(holds, room_s // (SIDES * STRETCH_HOLD_S * len(tight)))
    if each >= 1:
        return tuple(Stretch(muscle, each) for muscle in tight)
    fit = room_s // (SIDES * STRETCH_HOLD_S)
    start = turn % len(tight)
    in_turn = (*tight[start:], *tight[:start])
    return tuple(Stretch(muscle, 1) for muscle in in_turn[:fit])


def wishes(
    *,
    aerobic: int | None,
    tight: Sequence[Tight],
    sessions: int,
    cycle_days: int,
    cycles_done: int = 0,
) -> Wishes:
    """What he has said, with the holds rule `stretching` gives a tight muscle in each of
    so many sessions this far into the plan."""
    named = tuple(tight)
    holds = stretch_holds(cycles_done, sessions=sessions, cycle_days=cycle_days) if named else 0
    return Wishes(aerobic=aerobic, tight=named, holds=holds)


def most(minutes: int, asked: Wishes, *, turn: int = 0) -> Follows:
    """The most that follows the lifting in a session of so many minutes: its stretches,
    and the room there is for aerobic work. The lifting is planned for the rest."""
    share = kept(minutes)
    stretched = _stretches(share, asked.tight, asked.holds, turn=turn)
    stretching = Follows(stretches=stretched).stretch_min
    if asked.aerobic is None:
        room = share - stretching
    else:
        # He said how much. The lifting gives it up, down to the least a session needs.
        room = min(asked.aerobic, minutes - SHORTEST_SESSION_MIN - stretching)
    return Follows(aerobic_min=_block(max(room, 0)), stretches=stretched)


def held_to(follows: Follows, room: int) -> Follows:
    """What follows the lifting, held to the minutes the lifting leaves. The aerobic work
    gives way first, and the stretching when not even that is enough."""
    stretched = follows.stretches if follows.stretch_min <= room else ()
    left = room - Follows(stretches=stretched).stretch_min
    return Follows(aerobic_min=_block(max(min(follows.aerobic_min, left), 0)), stretches=stretched)


def _a_week(sessions: Sequence[Follows], days: Sequence[OwnDay], cycle_days: int) -> int:
    """The aerobic minutes of a cycle as minutes a week."""
    a_cycle = sum(one.aerobic_min for one in (*sessions, *days))
    return a_cycle * DAYS_IN_A_WEEK // max(cycle_days, 1)


def own_days(
    minutes: Mapping[int, int],
    *,
    lifts: Collection[int],
    cycle_days: int,
    at_most: int | None = None,
) -> OwnDays:
    """The days with no lifting that aerobic work may go on. Rule `aerobic_days`.

    `minutes` is what he says he can do on each day of the cycle that has no session, and
    `at_most` on how many of them he wants it, if he has said.
    The days come into use one at a time: first the one that leaves the fewest days
    running with something to do, then the one longest after the last lifting, then the
    one with the most time. So a day that is in use stays in use when another one joins
    it. One day in seven is left with nothing, and one of every cycle."""
    can = {day: most for day, most in minutes.items() if most >= SHORTEST_BLOCK_MIN}
    busiest = cycle_days - max(cycle_days // DAYS_IN_A_WEEK, 1)
    wanted = len(can) if at_most is None else min(at_most, len(can))
    busy, rooms = set(lifts), list[OwnDay]()

    def since_lifting(day: int) -> int:
        return min(((day - one) % cycle_days for one in lifts), default=cycle_days)

    while len(busy) < busiest and len(rooms) < wanted:
        day = min(
            (one for one in can if one not in busy),
            key=lambda one: (
                longest_run(busy | {one}, cycle_days),
                -since_lifting(one),
                -can[one],
                one,
            ),
        )
        busy.add(day)
        rooms.append(OwnDay(day, can[day]))
    return OwnDays(tuple(rooms), rest=cycle_days - len(busy) if len(rooms) < wanted else 0)


def _spread(total: int, rooms: Sequence[int]) -> list[int]:
    """So many minutes over several places, the same in each as far as their room goes.
    What a short session cannot hold goes to the ones that can."""
    given = [0] * len(rooms)
    left = total
    while left > 0:
        able = [index for index, room in enumerate(rooms) if given[index] < room]
        share = left // len(able) if able else 0
        if share == 0:
            break
        for index in able:
            more = min(share, rooms[index] - given[index])
            given[index] += more
            left -= more
    return given


def _shared(total: int, rooms: Sequence[int], *, least: int) -> list[int]:
    """So many minutes over as many places as can have `least` each, in the order they
    are given, and over one at least. A place with room for less than that has all its
    room counts for."""
    for count in range(len(rooms), 0, -1):
        given = _spread(total, rooms[:count])
        if all(one >= min(least, room) for one, room in zip(given, rooms, strict=False)):
            return [*given, *[0] * (len(rooms) - count)]
    return [_block(min(total, room)) if place == 0 else 0 for place, room in enumerate(rooms)]


def _laid_out(
    total: int, sessions: Sequence[int], own: Sequence[int]
) -> tuple[list[int], list[int]]:
    """The aerobic minutes of a cycle over its sessions and over its days with no
    lifting, by the most each holds. Rule `aerobic_days`: the days with no lifting first,
    as many as can have a session's least each, and the sessions what those have no room
    for. What is lost to whole minutes on a day that has room stays lost."""
    apart = _shared(total, own, least=SHORTEST_SESSION_MIN)
    held = sum(room for room, given in zip(own, apart, strict=True) if given)
    return _shared(max(total - held, 0), sessions, least=SHORTEST_BLOCK_MIN), apart


def conditioning(
    rooms: Sequence[Follows],
    *,
    cycle_days: int,
    now_a_week: int | None,
    asked: Wishes | None = None,
    own: OwnDays = NO_OWN_DAYS,
    did: Sequence[int] = (),
) -> Conditioning:
    """The aerobic work and the stretching of his cycle. `rooms` are the most each
    session holds after its lifting, in order, as `most` gives it, and `own` the days
    with no lifting, as `own_days` does. `now_a_week` is the aerobic work he did before
    the plan, or None if he has not said, and `did` the minutes he reported in each cycle
    since, oldest first."""
    left, apart = [one.aerobic_min for one in rooms], [one.aerobic_min for one in own.rooms]

    def laid_out(risen: int) -> tuple[int, list[int], list[int]]:
        week = cardio_minutes(now_a_week or 0, risen)
        return week, *_laid_out(week * cycle_days // DAYS_IN_A_WEEK, left, apart)

    # Rule `aerobic_cycles`: each cycle is set against what the plan had in it by then.
    risen = 0
    week, given, on_own = laid_out(risen)
    for minutes in did:
        if kept_up(minutes, sum(given) + sum(on_own)):
            risen += 1
            week, given, on_own = laid_out(risen)
    end = cardio_end(now_a_week or 0) * cycle_days // DAYS_IN_A_WEEK
    sessions = tuple(
        Follows(aerobic_min=aerobic, stretches=one.stretches)
        for aerobic, one in zip(given, rooms, strict=True)
    )
    in_use = (
        OwnDay(one.day, minutes) for one, minutes in zip(own.rooms, on_own, strict=True) if minutes
    )
    days = tuple(sorted(in_use, key=lambda one: one.day))
    return Conditioning(
        sessions=sessions,
        days=days,
        asked_week=week,
        held_week=_a_week(sessions, days, cycle_days),
        full=given == left and on_own == apart,
        wishes=asked or Wishes(),
        own=own,
        in_the_end=tuple(_laid_out(end, left, apart)[0]),
        start_assumed=now_a_week is None,
        risen=risen,
    )
