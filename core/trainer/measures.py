"""What he measures of his body, and how it is read (docs/TRAINER.md).

A number is taken only if it can be that measure: a weight of 800 is a slip of the
finger and not a fact. And one number says little. A body's weight moves from one day to
the next with water and food, so what is read is the mean of a week, with how many days
it is made of. A day without a measure is a gap and never a zero.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from core.trainer.models import Side

TENTH = Decimal("0.1")
WEEK = timedelta(days=7)


class Measure(StrEnum):
    WEIGHT = "weight"
    WAIST = "waist"
    CHEST = "chest"
    ARM = "arm"
    THIGH = "thigh"
    HIPS = "hips"
    # What a scale estimates. Kept as what the scale said, and read as a trend only.
    BODY_FAT = "body_fat"
    MUSCLE_MASS = "muscle_mass"
    VISCERAL_FAT = "visceral_fat"


class Unit(StrEnum):
    KG = "kg"
    CM = "cm"
    PERCENT = "%"
    # The number a scale shows for visceral fat. Its maker's own, with no unit.
    INDEX = "index"


UNITS: dict[Measure, Unit] = {
    Measure.WEIGHT: Unit.KG,
    Measure.WAIST: Unit.CM,
    Measure.CHEST: Unit.CM,
    Measure.ARM: Unit.CM,
    Measure.THIGH: Unit.CM,
    Measure.HIPS: Unit.CM,
    Measure.BODY_FAT: Unit.PERCENT,
    Measure.MUSCLE_MASS: Unit.KG,
    Measure.VISCERAL_FAT: Unit.INDEX,
}
# What an adult's body can measure. Outside it the number is not that measure.
BOUNDS: dict[Measure, tuple[int, int]] = {
    Measure.WEIGHT: (30, 300),
    Measure.WAIST: (40, 200),
    Measure.CHEST: (50, 200),
    Measure.ARM: (15, 70),
    Measure.THIGH: (25, 110),
    Measure.HIPS: (50, 200),
    Measure.BODY_FAT: (2, 70),
    Measure.MUSCLE_MASS: (10, 150),
    Measure.VISCERAL_FAT: (1, 60),
}
# What is measured on one side of the body.
SIDED = frozenset({Measure.ARM, Measure.THIGH})


class Measurement(BaseModel):
    """One measure he gave, already checked to be one that measure can have."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    measure: Measure
    value: Decimal
    side: Side | None = None


def measurement(
    measure: Measure, value: Decimal | float | str, side: Side | None = None
) -> Measurement | None:
    """The measure as it is kept, to one decimal, or None if the number cannot be it."""
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    low, high = BOUNDS[measure]
    if not number.is_finite() or not low <= number <= high:
        return None
    return Measurement(
        measure=measure,
        # Rounded as a person rounds: 80,45 is 80,5.
        value=number.quantize(TENTH, rounding=ROUND_HALF_UP),
        side=side if measure in SIDED and side is not Side.BOTH else None,
    )


@dataclass(frozen=True, slots=True)
class Stated:
    """What a message stated in the short form."""

    measurements: tuple[Measurement, ...]
    # Measures it named with a number that cannot be theirs.
    doubtful: tuple[Measure, ...]


def fold(text: str) -> str:
    """A text as it is compared: no case, no accents, one space between words."""
    spread = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(c for c in spread if not unicodedata.combining(c)).split())


_NAMES: dict[str, Measure] = {
    "peso": Measure.WEIGHT,
    "weight": Measure.WEIGHT,
    "cintura": Measure.WAIST,
    "waist": Measure.WAIST,
    "pecho": Measure.CHEST,
    "chest": Measure.CHEST,
    "brazo": Measure.ARM,
    "biceps": Measure.ARM,
    "arm": Measure.ARM,
    "muslo": Measure.THIGH,
    "pierna": Measure.THIGH,
    "thigh": Measure.THIGH,
    "cadera": Measure.HIPS,
    "hips": Measure.HIPS,
    "grasa": Measure.BODY_FAT,
    "musculo": Measure.MUSCLE_MASS,
    "visceral": Measure.VISCERAL_FAT,
}
_SIDES = {
    "izquierdo": Side.LEFT,
    "izquierda": Side.LEFT,
    "left": Side.LEFT,
    "derecho": Side.RIGHT,
    "derecha": Side.RIGHT,
    "right": Side.RIGHT,
}
_ONE = re.compile(
    r"^([a-z]+)(?: (izquierd[oa]|derech[oa]|left|right))?"
    r" ?:? ?(\d{1,3}(?:[.,]\d{1,2})?) ?(kg|kilos|cm|%)?$"
)
# Between two measures: a comma or a semicolon before a word, or `y`, or `and`.
_BETWEEN = re.compile(r" ?[;,] ?(?=[a-z])| y | and ")


def quick(text: str) -> Stated | None:
    """What a message in the short form states: `peso 80,4`, or several of them joined by
    commas or by `y`. None if the message is not in that form, whatever it is about.

    Read by code alone. So the commonest thing he tells the trainer costs nothing, takes
    no time, and cannot be read wrong by a model.
    """
    found: list[Measurement] = []
    doubtful: list[Measure] = []
    # A full stop at the end is how a telephone ends a sentence, and says nothing.
    for part in _BETWEEN.split(fold(text).rstrip(" .!")):
        match = _ONE.match(part)
        measure = _NAMES.get(match.group(1)) if match else None
        if match is None or measure is None:
            return None
        unit = "kg" if match.group(4) == "kilos" else match.group(4)
        if unit is not None and unit != UNITS[measure].value:
            return None
        taken = measurement(measure, match.group(3).replace(",", "."), _SIDES.get(match.group(2)))
        if taken is None:
            doubtful.append(measure)
        else:
            found.append(taken)
    return Stated(tuple(found), tuple(doubtful))


def week_mean(points: Iterable[tuple[date, Decimal]], today: date) -> tuple[Decimal, int] | None:
    """The mean of the seven days that end today, and how many of them hold a measure.

    Each day counts once, however many times he measured on it: a day with three
    weigh-ins must not weigh three times as much as a day with one.
    """
    days: dict[date, list[Decimal]] = {}
    for day, value in points:
        if timedelta(0) <= today - day < WEEK:
            days.setdefault(day, []).append(value)
    if not days:
        return None
    means = [sum(values, Decimal(0)) / len(values) for values in days.values()]
    return (sum(means, Decimal(0)) / len(means)).quantize(TENTH), len(means)
