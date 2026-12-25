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

from core.trainer.models import Profile, ProfilePatch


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
    HEIGHT = "height_cm"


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
_SAID_ONCE = (("goal", Topic.GOAL), ("experience", Topic.EXPERIENCE), ("cycle", Topic.CYCLE))
# What is taken at once whenever it changes.
_FIGURES = (
    ("work_day_minutes", Topic.WORK_MINUTES),
    ("off_day_minutes", Topic.OFF_MINUTES),
    ("height_cm", Topic.HEIGHT),
)


def change(profile: Profile, patch: ProfilePatch) -> Change:
    """Apply what one message says to what is known, by the rule above."""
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
    return (*replaced, *lifted)


def confirmed(profile: Profile, asks: ProfilePatch) -> Profile:
    """His profile once he has said yes to what was waiting."""
    fields: dict[str, Any] = {
        name: getattr(asks, name) for name, _ in _SAID_ONCE if getattr(asks, name) is not None
    }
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
