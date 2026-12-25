"""Where a day falls in his cycle of work and days off (docs/TRAINER.md).

A person who works four days and rests four has no Monday. What he does today goes by
the cycle and not by the week, so this is what the trainer counts in.
"""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from core.trainer.models import Cycle


class DayKind(StrEnum):
    WORK = "work"
    OFF = "off"


@dataclass(frozen=True, slots=True)
class CycleDay:
    kind: DayKind
    # Which day of its stretch it is, from one.
    day: int
    # How many days the stretch has.
    of: int


def day_of(cycle: Cycle, on: date) -> CycleDay:
    """Where `on` falls. The count runs both ways from the first day of work he gave, so
    a day before it has its place too."""
    place = (on - cycle.first_work_day).days % (cycle.work_days + cycle.off_days)
    if place < cycle.work_days:
        return CycleDay(DayKind.WORK, place + 1, cycle.work_days)
    return CycleDay(DayKind.OFF, place - cycle.work_days + 1, cycle.off_days)
