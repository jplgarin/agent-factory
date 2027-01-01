"""How what the user says changes what the trainer knows of him (docs/TRAINER.md).

One rule decides it, and it is the same for everything he can say:

- what fills in something the trainer did not know is taken at once;
- what makes the trainer go more carefully is taken at once: a part of the body that
  hurts, less equipment;
- what replaces something he said before, or takes a limit away, is shown back to him
  and waits for his yes.

A model reads the sentence and code applies this rule. So a sentence that was read wrong
can add to what the trainer knows, which he sees and corrects, and cannot quietly take a
limit away.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from core.trainer.models import (
    MAX_FOCUS,
    MAX_MOVES,
    MAX_TIGHT,
    MOVE_KEPT,
    Cycle,
    Move,
    Profile,
    ProfilePatch,
    Shifts,
)


class Topic(StrEnum):
    """What a thing he said is about."""

    GOAL = "goal"
    EXPERIENCE = "experience"
    EQUIPMENT = "equipment"
    WORK_MINUTES = "work_day_minutes"
    OFF_MINUTES = "off_day_minutes"
    LIMITATION = "limitation"
    NO_LIMITATIONS = "no_limitations"
    CYCLE = "cycle"
    # His shifts, with no day to count them from yet.
    SHIFTS = "shifts"
    HEIGHT = "height_cm"
    TRAINING_DAYS = "training_days"
    ROUTINE = "routine"
    # A muscle group he asks to bring up.
    FOCUS = "focus"
    # The aerobic minutes a week he does now.
    AEROBIC = "aerobic_week_minutes"
    # The most aerobic minutes he wants in a session.
    AEROBIC_SESSION = "aerobic_session_minutes"
    # The most he can do on a day of work, and on a day off, with no lifting.
    AEROBIC_WORK_DAY = "aerobic_work_day_minutes"
    AEROBIC_OFF_DAY = "aerobic_off_day_minutes"
    # On how many of those days he wants it.
    AEROBIC_DAYS = "aerobic_days"
    # A muscle he says is tight.
    TIGHT = "tight"
    # A session done on another date.
    MOVE = "move"


# What he can say of aerobic work on the days with no lifting.
OWN_DAY_TOPICS = (Topic.AEROBIC_WORK_DAY, Topic.AEROBIC_OFF_DAY, Topic.AEROBIC_DAYS)


@dataclass(frozen=True, slots=True)
class Said:
    """One thing a message said, for telling it back to him."""

    topic: Topic
    value: object
    removed: bool = False


@dataclass(frozen=True, slots=True)
class Change:
    """What became of one message about him."""

    # His profile with what was taken at once.
    now: Profile
    took: tuple[Said, ...]
    # What waits for his yes, or None.
    asks: ProfilePatch | None
    asking: tuple[Said, ...]

    @property
    def nothing(self) -> bool:
        return not self.took and self.asks is None


# What is said once and replaced only with his yes.
_SAID_ONCE = (
    ("goal", Topic.GOAL),
    ("experience", Topic.EXPERIENCE),
    ("cycle", Topic.CYCLE),
)
# What is taken at once whenever it changes.
_FIGURES = (
    ("work_day_minutes", Topic.WORK_MINUTES),
    ("off_day_minutes", Topic.OFF_MINUTES),
    ("height_cm", Topic.HEIGHT),
    # How he likes to train. No limit of his hangs on either, and the plan he is shown
    # is made from them the moment they change.
    ("training_days", Topic.TRAINING_DAYS),
    ("routine", Topic.ROUTINE),
    # Where his aerobic work starts from. More or less of it takes no limit away.
    ("aerobic_week_minutes", Topic.AEROBIC),
    # How a session of his is divided is how he likes to train, and so is what he does
    # on the days with no session.
    ("aerobic_session_minutes", Topic.AEROBIC_SESSION),
    ("aerobic_work_day_minutes", Topic.AEROBIC_WORK_DAY),
    ("aerobic_off_day_minutes", Topic.AEROBIC_OFF_DAY),
    ("aerobic_days", Topic.AEROBIC_DAYS),
)
# What he asks for a few of at a time: the field, what adds to it and what takes from
# it, and how many it holds.
_A_FEW = (
    ("focus", "focus_add", "focus_remove", MAX_FOCUS, Topic.FOCUS),
    ("tight", "tight_add", "tight_remove", MAX_TIGHT, Topic.TIGHT),
)


def _shifts_of(cycle: Cycle | None) -> Shifts | None:
    return None if cycle is None else Shifts(work_days=cycle.work_days, off_days=cycle.off_days)


def _same_days(one: Cycle, other: Cycle | None) -> bool:
    """Whether two cycles put the same days of work on the same dates."""
    if other is None or _shifts_of(one) != _shifts_of(other):
        return False
    return (one.first_work_day - other.first_work_day).days % (one.work_days + one.off_days) == 0


def with_cycle(profile: Profile, patch: ProfilePatch) -> ProfilePatch:
    """What a message says about his shifts, put together with what is known.

    He may give his shifts and the day they are counted from in one message, or in two.
    The two halves make a cycle as soon as both are there. A half with nothing to go
    with is kept as it is: shifts wait for their day, and a day with no shifts says
    nothing. The day is never guessed: other shifts are not counted from the day the
    old ones were, because a week of work that starts on the wrong day is a wrong plan
    that looks right.
    """
    if patch.cycle is not None:
        return patch.model_copy(update={"shifts": None, "first_work_day": None})
    # The shifts that wait for their day are the newest he gave.
    shifts = patch.shifts or profile.shifts or _shifts_of(profile.cycle)
    start = patch.first_work_day
    if shifts is None or start is None:
        return patch.model_copy(update={"first_work_day": None})
    made = Cycle(work_days=shifts.work_days, off_days=shifts.off_days, first_work_day=start)
    if _same_days(made, profile.cycle):
        # The cycle he already has, said with another of its first days.
        return patch.model_copy(update={"shifts": None, "first_work_day": None})
    return patch.model_copy(update={"cycle": made, "shifts": None, "first_work_day": None})


def change(profile: Profile, patch: ProfilePatch) -> Change:
    """Apply what one message says to what is known, by the rule above."""
    patch = with_cycle(profile, patch)
    fields: dict[str, Any] = {}
    took: list[Said] = []
    waits: dict[str, Any] = {}

    for name, topic in _SAID_ONCE:
        value, known = getattr(patch, name), getattr(profile, name)
        if value is None or value == known:
            continue
        if known is None:
            fields[name] = value
            took.append(Said(topic, value))
        else:
            waits[name] = value

    if patch.shifts is not None:
        if patch.shifts == _shifts_of(profile.cycle):
            # The shifts he has, said again. Any others that waited for a day go.
            fields["shifts"] = None
        elif patch.shifts != profile.shifts:
            # Kept beside the cycle he has, which holds until these have their day.
            fields["shifts"] = patch.shifts
            took.append(Said(Topic.SHIFTS, patch.shifts))

    for name, topic in _FIGURES:
        value = getattr(patch, name)
        if value is not None and value != getattr(profile, name):
            fields[name] = value
            took.append(Said(topic, value))

    owned = set(profile.equipment)
    added = [one for one in dict.fromkeys(patch.equipment_add) if one not in owned]
    dropped = [
        one
        for one in dict.fromkeys(patch.equipment_remove)
        if one in owned and one not in patch.equipment_add
    ]
    if added or dropped:
        fields["equipment"] = tuple(sorted((owned | set(added)) - set(dropped)))
        took += [Said(Topic.EQUIPMENT, one) for one in added]
        took += [Said(Topic.EQUIPMENT, one, removed=True) for one in dropped]

    # Rules `focus` and `stretching`: taken at once, as how he likes to train is. A few
    # at most: one more takes the place of the one he asked for longest ago, and that
    # is said.
    for name, adds, removes, most, topic in _A_FEW:
        before, add = list(getattr(profile, name)), getattr(patch, adds)
        asked = [one for one in dict.fromkeys(add) if one not in before]
        left = [one for one in before if one not in getattr(patch, removes) or one in add]
        wanted = (*left, *asked)[-most:]
        if wanted != getattr(profile, name):
            fields[name] = wanted
            took += [Said(topic, one) for one in wanted if one not in before]
            took += [Said(topic, one, removed=True) for one in before if one not in wanted]

    held = list(profile.limitations)
    new = [one for one in dict.fromkeys(patch.limitations_add) if one not in held]
    if new:
        fields["limitations"] = (*held, *new)
        fields["limitations_known"] = True
        took += [Said(Topic.LIMITATION, one) for one in new]
    gone = [one for one in held if one in patch.limitations_remove]
    if patch.no_limitations and not patch.limitations_add:
        if held:
            # Nothing hurts any more: every limit he gave would go, so he is asked.
            gone = held
        elif not profile.limitations_known:
            fields["limitations_known"] = True
            took.append(Said(Topic.NO_LIMITATIONS, True))
    if gone:
        waits["limitations_remove"] = tuple(gone)
    if patch.move is not None:
        # His plan as he knows it changes for two dates, so he is asked.
        waits["move"] = patch.move
    if fields.get("cycle") is not None:
        # The day arrived: the shifts that waited for it are part of the cycle now.
        fields["shifts"] = None
    asks = ProfilePatch.model_validate(waits) if waits else None
    return Change(
        now=profile.model_copy(update=fields),
        took=tuple(took),
        asks=asks,
        asking=() if asks is None else asked_about(asks),
    )


def asked_about(asks: ProfilePatch) -> tuple[Said, ...]:
    """What a change that waits for his yes would do, for telling it to him."""
    replaced = [
        Said(topic, getattr(asks, name))
        for name, topic in _SAID_ONCE
        if getattr(asks, name) is not None
    ]
    lifted = [Said(Topic.LIMITATION, one, removed=True) for one in asks.limitations_remove]
    moved = [] if asks.move is None else [Said(Topic.MOVE, asks.move)]
    return (*replaced, *lifted, *moved)


def with_move(moves: tuple[Move, ...], new: Move) -> tuple[Move, ...]:
    """His moved sessions with one more. One session has one place, so a second move of
    it takes the place of the first, and one that takes it back to its own day leaves
    none. The ones that are long past go."""
    kept = [
        one for one in moves if one.day != new.day and max(one.day, one.to) >= new.day - MOVE_KEPT
    ]
    return tuple(kept if new.to == new.day else [*kept, new])[-MAX_MOVES:]


def confirmed(profile: Profile, asks: ProfilePatch) -> Profile:
    """His profile once he has said yes to what was waiting."""
    fields: dict[str, Any] = {
        name: getattr(asks, name) for name, _ in _SAID_ONCE if getattr(asks, name) is not None
    }
    if fields.get("cycle") is not None:
        fields["shifts"] = None
        # They were dates of the plan he had. The new one has sessions of its own.
        fields["moves"] = ()
    if asks.move is not None:
        fields["moves"] = with_move(profile.moves, asks.move)
    if asks.limitations_remove:
        fields["limitations"] = tuple(
            one for one in profile.limitations if one not in asks.limitations_remove
        )
        fields["limitations_known"] = True
    return profile.model_copy(update=fields)


# What the trainer asks for, in the order it asks.
ASKED_IN_ORDER = (
    Topic.GOAL,
    Topic.EXPERIENCE,
    Topic.EQUIPMENT,
    Topic.WORK_MINUTES,
    Topic.LIMITATION,
    Topic.CYCLE,
)
# How many things are asked for in one message.
MAX_QUESTIONS = 3


def missing(profile: Profile) -> tuple[Topic, ...]:
    """What the trainer still has to be told before it can plan, in the order it asks."""
    unknown = {
        Topic.GOAL: profile.goal is None,
        Topic.EXPERIENCE: profile.experience is None,
        Topic.EQUIPMENT: not profile.equipment,
        Topic.WORK_MINUTES: profile.work_day_minutes is None or profile.off_day_minutes is None,
        Topic.LIMITATION: not profile.limitations_known,
        Topic.CYCLE: profile.cycle is None,
    }
    return tuple(topic for topic in ASKED_IN_ORDER if unknown[topic])


def awaits_a_day(profile: Profile) -> bool:
    """Whether he gave shifts that still wait for the day they are counted from."""
    return profile.shifts is not None


def to_ask(profile: Profile) -> tuple[Topic, ...]:
    """What to ask him next: what a plan still needs, and then the day his new shifts
    start, if he gave shifts and no day."""
    return missing(profile) or ((Topic.CYCLE,) if awaits_a_day(profile) else ())


def turned_down(profile: Profile, asks: ProfilePatch) -> Profile:
    """His profile once he has said no to what was waiting. Shifts that waited for the
    cycle he turned down go with it, so that he is not asked for their day again."""
    if asks.cycle is not None and profile.shifts is not None:
        return profile.model_copy(update={"shifts": None})
    return profile
