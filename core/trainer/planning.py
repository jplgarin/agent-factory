"""From what the trainer knows of him to the plan of his cycle (docs/TRAINER.md).

The plan is not kept. It is worked out from his profile every time it is asked for, so
it is always the plan for what is true of him now: other shifts, less time, a sore
shoulder or another place to train change it the moment the profile changes, and
nothing has to be set up again.
"""

from dataclasses import dataclass, field
from datetime import date

from core.trainer.models import Profile, Routine
from core.trainer.plan import Brief, Session, Split, StrengthPlan, strength_plan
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
    # He left the routine to the trainer. Two plans with the same sessions on the same
    # days are the same plan, whoever chose the routine.
    chosen_for_him: bool = field(compare=False)

    def session_at(self, day: int) -> Session | None:
        """The session of a day of the cycle, counted from its first day of work as zero."""
        if day not in self.placement.days:
            return None
        return self.strength.sessions[self.placement.days.index(day)]


def lacks(profile: Profile) -> tuple[Topic, ...]:
    """What still has to be known of him before a plan can be made."""
    return missing(profile)


def day_in_cycle(profile: Profile, on: date) -> int | None:
    """Which day of his cycle a date is, from zero, or None while his cycle is not known."""
    if profile.cycle is None:
        return None
    length = profile.cycle.work_days + profile.cycle.off_days
    return (on - profile.cycle.first_work_day).days % length


def cycle_plan(profile: Profile, *, cycles_done: int = 0) -> CyclePlan | None:
    """The plan of his cycle, or None while something of him is still missing.
    `cycles_done`: the cycles he has trained in, which the weekly sets rise with."""
    if (
        lacks(profile)
        or profile.cycle is None
        or profile.goal is None
        or profile.experience is None
        or profile.work_day_minutes is None
        or profile.off_day_minutes is None
    ):
        return None
    where = placement(
        profile.cycle,
        work_minutes=profile.work_day_minutes,
        off_minutes=profile.off_day_minutes,
        wanted=profile.training_days,
    )
    brief = Brief(
        goal=profile.goal,
        experience=profile.experience,
        equipment=frozenset(profile.equipment),
        sore=frozenset(one.area for one in profile.limitations),
        minutes=where.minutes,
        cycle_days=where.length,
        split=Split.AUTO if profile.routine is None else _SPLITS[profile.routine],
        back_to_back=where.back_to_back,
        focus=frozenset(profile.focus),
        cycles_done=cycles_done,
    )
    return CyclePlan(
        placement=where, strength=strength_plan(brief), chosen_for_him=profile.routine is None
    )
