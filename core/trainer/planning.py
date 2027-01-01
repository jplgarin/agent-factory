"""From what the trainer knows of him to the plan of his cycle (docs/TRAINER.md).

The plan is not kept. It is worked out from his profile every time it is asked for, so
it is always the plan for what is true of him now: other shifts, less time, a sore
shoulder or another place to train change it the moment the profile changes, and
nothing has to be set up again.

A session is lifting first, and then aerobic work and stretching in the minutes kept for
them (core/trainer/conditioning.py). The lifting is planned for the minutes that are
left. Where it cannot be cut that far, what follows gives way to it, so the only session
that runs past the time he has is one whose lifting alone does, and the plan names it.

A day with no session is a day of rest, unless he has said how many aerobic minutes he
can do on one. Then some of them hold aerobic work and nothing else.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date

from core.trainer.conditioning import (
    NO_OWN_DAYS,
    Conditioning,
    Follows,
    OwnDays,
    Wishes,
    conditioning,
    held_to,
    most,
    own_days,
    wishes,
)
from core.trainer.log import Bout, aerobic_by_cycle, cycles_trained
from core.trainer.models import Profile, Routine
from core.trainer.plan import Brief, Session, Split, StrengthPlan, shortened, strength_plan
from core.trainer.profile import Topic, missing
from core.trainer.schedule import Placement, placement

_SPLITS = {
    Routine.FULL_BODY: Split.FULL_BODY,
    Routine.PUSH_PULL_LEGS: Split.PUSH_PULL_LEGS,
    Routine.UPPER_LOWER: Split.UPPER_LOWER,
}


@dataclass(frozen=True, slots=True)
class CyclePlan:
    placement: Placement
    strength: StrengthPlan
    # What follows the lifting in each session, and the aerobic work of the other days.
    conditioning: Conditioning
    # He left the routine to the trainer. Two plans with the same sessions on the same
    # days are the same plan, whoever chose the routine.
    chosen_for_him: bool = field(compare=False)

    def session_at(self, day: int) -> Session | None:
        """The session of a day of the cycle, counted from its first day of work as zero."""
        if day not in self.placement.days:
            return None
        return self.strength.sessions[self.placement.days.index(day)]

    def follows_at(self, day: int) -> Follows:
        """What follows the lifting on a day of the cycle. Nothing, on a day with no
        session."""
        if day not in self.placement.days:
            return Follows()
        return self.conditioning.sessions[self.placement.days.index(day)]

    def aerobic_at(self, day: int) -> int:
        """The aerobic minutes that a day of the cycle with no lifting has of its own.
        None on a day that holds a session, whatever follows it."""
        return next((one.aerobic_min for one in self.conditioning.days if one.day == day), 0)

    def cut_to(self, day: int, minutes: int) -> tuple[Session, Follows]:
        """The session of a day of the cycle and what follows it, on a day he has only
        these minutes. `day` holds a session."""
        index = self.placement.days.index(day)
        follows = self.conditioning.cut(index, minutes)
        session = shortened(self.strength.sessions[index], minutes - follows.minutes)
        # Where the lifting could not be cut that far, what follows gives way to it.
        return session, held_to(follows, max(minutes - session.minutes, 0))


def _kept(
    minutes: Sequence[int], asked: Wishes, rooms: Sequence[Follows], first: Conditioning
) -> list[int]:
    """The minutes each session keeps from the lifting. With no wish of his it is the
    share, whatever of it is in use, so the lifting stays the same from cycle to cycle.
    It is less than the share where the aerobic work will never need all of it, because
    the days with no lifting hold it: then the lifting has the rest from the first day.
    When he has asked for more aerobic work than the share holds, the lifting gives its
    minutes up only as that work comes to need them, and never more than he asked for."""
    shares = [
        most(one, replace(asked, aerobic=None), turn=turn) for turn, one in enumerate(minutes)
    ]
    return [
        min(room.minutes, max(share.stretch_min + min(share.aerobic_min, end), planned.minutes))
        for room, share, planned, end in zip(
            rooms, shares, first.sessions, first.in_the_end, strict=True
        )
    ]


def own_day_minutes(profile: Profile) -> tuple[int, int]:
    """The aerobic minutes he says he can do on a day of work and on a day off that have
    no session. None until he says."""
    return profile.aerobic_work_day_minutes or 0, profile.aerobic_off_day_minutes or 0


def _own_days(profile: Profile, where: Placement) -> OwnDays:
    """The days with no session that aerobic work may go on, by what he said he can do
    on them. None while he has said nothing of it, and none where no day holds a
    session: aerobic work alone is no plan of this trainer's."""
    if profile.cycle is None or not where.days:
        return NO_OWN_DAYS
    on_work, on_off = own_day_minutes(profile)
    return own_days(
        {
            day: on_work if day < profile.cycle.work_days else on_off
            for day in range(where.length)
            if day not in where.days
        },
        lifts=where.days,
        cycle_days=where.length,
        at_most=profile.aerobic_days,
    )


def lacks(profile: Profile) -> tuple[Topic, ...]:
    """What still has to be known of him before a plan can be made."""
    return missing(profile)


def day_in_cycle(profile: Profile, on: date) -> int | None:
    """Which day of his cycle a date is, from zero, or None while his cycle is not known."""
    if profile.cycle is None:
        return None
    length = profile.cycle.work_days + profile.cycle.off_days
    return (on - profile.cycle.first_work_day).days % length


def _placed(profile: Profile) -> Placement | None:
    """The days of his cycle that hold a session, or None while something of him is still
    missing."""
    if (
        lacks(profile)
        or profile.cycle is None
        or profile.work_day_minutes is None
        or profile.off_day_minutes is None
    ):
        return None
    return placement(
        profile.cycle,
        work_minutes=profile.work_day_minutes,
        off_minutes=profile.off_day_minutes,
        wanted=profile.training_days,
    )


@dataclass(frozen=True, slots=True)
class Past:
    """What he has done, as far as his plan rises with it."""

    # The days he reported sets on.
    trained: tuple[date, ...] = ()
    # The aerobic work he reported.
    bouts: tuple[Bout, ...] = ()


NO_PAST = Past()


def cycles_of(profile: Profile, past: Past, today: date) -> int:
    """How many cycles before the one today falls in he trained in. Counted by the cycle
    he has now."""
    where = _placed(profile)
    if profile.cycle is None or where is None:
        return 0
    return cycles_trained(profile.cycle, past.trained, today, sessions=len(where.days))


def plan_of(profile: Profile, past: Past, today: date) -> CyclePlan | None:
    """The plan of the cycle today falls in, risen with what he did in the ones before."""
    if profile.cycle is None:
        return None
    return cycle_plan(
        profile,
        cycles_done=cycles_of(profile, past, today),
        aerobic_done=aerobic_by_cycle(profile.cycle, past.bouts, today),
    )


def cycle_plan(
    profile: Profile, *, cycles_done: int = 0, aerobic_done: Sequence[int] = ()
) -> CyclePlan | None:
    """The plan of his cycle, or None while something of him is still missing.
    `cycles_done`: the cycles he has trained in, which the weekly sets and the stretching
    rise with. `aerobic_done`: the aerobic minutes of each cycle he reported any in,
    oldest first, which the aerobic work rises with."""
    where = _placed(profile)
    if where is None or profile.goal is None or profile.experience is None:
        return None
    asked = wishes(
        aerobic=profile.aerobic_session_minutes,
        tight=profile.tight,
        sessions=len(where.days),
        cycle_days=where.length,
        cycles_done=cycles_done,
    )
    rooms = [most(minutes, asked, turn=turn) for turn, minutes in enumerate(where.minutes)]
    following = conditioning(
        rooms,
        cycle_days=where.length,
        now_a_week=profile.aerobic_week_minutes,
        asked=asked,
        own=_own_days(profile, where),
        did=aerobic_done,
    )
    brief = Brief(
        goal=profile.goal,
        experience=profile.experience,
        equipment=frozenset(profile.equipment),
        sore=frozenset(one.area for one in profile.limitations),
        minutes=tuple(
            minutes - kept
            for minutes, kept in zip(
                where.minutes, _kept(where.minutes, asked, rooms, following), strict=True
            )
        ),
        cycle_days=where.length,
        split=Split.AUTO if profile.routine is None else _SPLITS[profile.routine],
        back_to_back=where.back_to_back,
        focus=frozenset(profile.focus),
        cycles_done=cycles_done,
    )
    strength = strength_plan(brief)
    return CyclePlan(
        placement=where,
        strength=strength,
        # Where the lifting could not be cut to its part, what follows gives way.
        conditioning=following.held(
            [
                max(minutes - session.minutes, 0)
                for minutes, session in zip(where.minutes, strength.sessions, strict=True)
            ],
            cycle_days=where.length,
        ),
        chosen_for_him=profile.routine is None,
    )
