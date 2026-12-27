"""What follows the lifting in a session: aerobic work and stretching (docs/TRAINER.md).

A quarter of the minutes of a session is kept for it. Stretching comes out of that
quarter first, for the muscles he says are tight and for no other, and aerobic work has
the rest. Both start low and rise with the cycles he trains in, by the rules of
core/trainer/progression.py, until his sessions have no more room. What does not fit is
counted and told, and never squeezed in.

The quarter is ours, so it is his to change: he can say how many aerobic minutes he
wants in a session, more or fewer or none, and the lifting has what that leaves.

Nothing here is kept. It is worked out from his profile each time, as the lifting is.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from core.trainer.models import DAYS_IN_A_WEEK, Tight
from core.trainer.progression import STRETCH_HOLD_S, cardio_minutes, stretch_holds
from core.trainer.schedule import SHORTEST_SESSION_MIN

# The rules this module applies, by their names in core/trainer/evidence.py.
USES = ("session_share", "concurrent", "aerobic_effort")

# Rule `session_share`: one part in this many of a session is kept for what follows the
# lifting, and one part in this many of that is the most that stretching takes.
SHARE = 4
STRETCH_SHARE = 4
SHORTEST_BLOCK_MIN = 5
# A muscle is stretched on one side and then on the other.
SIDES = 2
# Rule `aerobic_effort`: moderate, as he is told it, out of 10.
MODERATE = (5, 6)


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
class Conditioning:
    """The aerobic work and the stretching of a cycle, a session at a time.

    Two of these with the same sessions are the same: the rest says where the sessions
    came from and where they are going, and changes nothing he does."""

    sessions: tuple[Follows, ...]
    # The aerobic minutes a week the rule asks for this far into the plan, and the
    # minutes a week his sessions hold.
    asked_week: int = field(compare=False)
    held_week: int = field(compare=False)
    # No session has room for a minute more.
    full: bool = field(compare=False)
    wishes: Wishes = field(compare=False)
    # He has not said how much he does now, so it starts as for somebody who does none.
    start_assumed: bool = field(compare=False)

    def held(self, left: Sequence[int], *, cycle_days: int) -> "Conditioning":
        """The same, with each session held to the minutes its lifting leaves. Whether
        the sessions are full is still told by the room he gave them, not by this."""
        sessions = tuple(held_to(one, room) for one, room in zip(self.sessions, left, strict=True))
        a_cycle = sum(one.aerobic_min for one in sessions)
        return replace(
            self, sessions=sessions, held_week=a_cycle * DAYS_IN_A_WEEK // max(cycle_days, 1)
        )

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


def _spread(total: int, rooms: Sequence[int]) -> list[int]:
    """So many minutes over the sessions, the same in each as far as their room goes.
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


def conditioning(
    rooms: Sequence[Follows],
    *,
    cycle_days: int,
    now_a_week: int | None,
    asked: Wishes | None = None,
    cycles_done: int = 0,
) -> Conditioning:
    """What follows the lifting in each session of his cycle. `rooms` are the most each
    session holds, in order, as `most` gives it. `now_a_week` is the aerobic work he did
    before the plan, or None if he has not said."""
    week = cardio_minutes(now_a_week or 0, cycles_done)
    left = [one.aerobic_min for one in rooms]
    given = [_block(one) for one in _spread(week * cycle_days // DAYS_IN_A_WEEK, left)]
    return Conditioning(
        sessions=tuple(
            Follows(aerobic_min=aerobic, stretches=one.stretches)
            for aerobic, one in zip(given, rooms, strict=True)
        ),
        asked_week=week,
        held_week=sum(given) * DAYS_IN_A_WEEK // max(cycle_days, 1),
        full=given == left,
        wishes=asked or Wishes(),
        start_assumed=now_a_week is None,
    )
