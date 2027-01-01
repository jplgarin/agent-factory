"""What the trainer knows of its user, as data (docs/TRAINER.md).

Nothing here is free text. Every field is a number, a date or one of a fixed list of
words. So what a model read out of a sentence can be checked by code, and nothing a
sentence said can be kept and come back later as if it were the system's own words.
"""

from datetime import date, timedelta
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

# How long one stretch of days of work, or of days off, may be.
MAX_BLOCK_DAYS = 14
DAYS_IN_A_WEEK = 7
MAX_MINUTES = 240
MIN_HEIGHT_CM, MAX_HEIGHT_CM = 120, 230
MAX_LIMITATIONS = 9


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Goal(StrEnum):
    BUILD_MUSCLE = "build_muscle"
    LOSE_FAT = "lose_fat"
    RECOMPOSITION = "recomposition"
    STRENGTH = "strength"
    FITNESS = "fitness"


class Experience(StrEnum):
    BEGINNER = "beginner"
    INTERMEDIATE = "intermediate"
    ADVANCED = "advanced"


class Equipment(StrEnum):
    # He trains with no equipment at all. Said, and not the same as not having said.
    BODYWEIGHT = "bodyweight"
    DUMBBELLS = "dumbbells"
    BARBELL = "barbell"
    BENCH = "bench"
    RACK = "rack"
    PULLUP_BAR = "pullup_bar"
    BANDS = "bands"
    KETTLEBELL = "kettlebell"
    CABLES = "cables"
    MACHINES = "machines"
    # A gym with all of the above.
    GYM = "gym"


class Area(StrEnum):
    NECK = "neck"
    SHOULDER = "shoulder"
    ELBOW = "elbow"
    WRIST = "wrist"
    UPPER_BACK = "upper_back"
    LOWER_BACK = "lower_back"
    HIP = "hip"
    KNEE = "knee"
    ANKLE = "ankle"


class Side(StrEnum):
    LEFT = "left"
    RIGHT = "right"
    BOTH = "both"


class Limitation(_Model):
    """A part of the body that hurts or that he has to look after."""

    area: Area
    side: Side = Side.BOTH


class Shifts(_Model):
    """How many days of work and how many off follow each other. Without a day to count
    from it says how his time is shaped and not where today falls in it."""

    work_days: int = Field(ge=1, le=MAX_BLOCK_DAYS)
    off_days: int = Field(ge=1, le=MAX_BLOCK_DAYS)


class Routine(StrEnum):
    """A way of sharing the work between sessions that he can ask for by name."""

    FULL_BODY = "full_body"
    PUSH_PULL_LEGS = "push_pull_legs"
    UPPER_LOWER = "upper_lower"


# How many days of a cycle he can ask to train on.
class Tight(StrEnum):
    """A muscle he can say is tight, and that is stretched for it."""

    HAMSTRINGS = "hamstrings"
    HIP_FLEXORS = "hip_flexors"
    QUADS = "quads"
    CALVES = "calves"
    GLUTES = "glutes"
    ADDUCTORS = "adductors"
    CHEST = "chest"
    SHOULDERS = "shoulders"
    LATS = "lats"


MAX_TRAINING_DAYS = 6
# How many muscle groups he can ask to bring up at once. More than two is no priority.
MAX_FOCUS = 2
# How many muscles he can have stretched at once. The time for it is short.
MAX_TIGHT = 3
# More aerobic minutes in a week than this was misread.
MAX_AEROBIC_WEEK_MIN = 1200
# The most days of a cycle with no lifting that he can ask for aerobic work on.
MAX_AEROBIC_DAYS = 2 * MAX_BLOCK_DAYS


class Muscle(StrEnum):
    CHEST = "chest"
    BACK = "back"
    SHOULDERS = "shoulders"
    BICEPS = "biceps"
    TRICEPS = "triceps"
    QUADS = "quads"
    HAMSTRINGS = "hamstrings"
    GLUTES = "glutes"
    CALVES = "calves"
    CORE = "core"


class Cycle(_Model):
    """How his days of work and his days off follow each other, and where the count
    starts. A week of five and two is one of these, and so is four and four."""

    work_days: int = Field(ge=1, le=MAX_BLOCK_DAYS)
    off_days: int = Field(ge=1, le=MAX_BLOCK_DAYS)
    # Any first day of a stretch of work, past or to come.
    first_work_day: date


# How many moved sessions are kept at once, and how long after its day one is.
MAX_MOVES = 8
MOVE_KEPT = timedelta(days=2 * MAX_BLOCK_DAYS)


class Move(_Model):
    """A session done on another date, once: the date his plan puts it on, and the date
    he does it (core/trainer/moves.py)."""

    day: date
    to: date


class Profile(_Model):
    """What the trainer knows of one user. A field that is empty was never said."""

    goal: Goal | None = None
    experience: Experience | None = None
    equipment: tuple[Equipment, ...] = ()
    # How long he can train on a day he works and on a day off. Zero is an answer.
    work_day_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    off_day_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    limitations: tuple[Limitation, ...] = Field(default=(), max_length=MAX_LIMITATIONS)
    # He said what has to be looked after, or that nothing has. Without this an empty
    # list would read as a body with no limits, which nobody said.
    limitations_known: bool = False
    cycle: Cycle | None = None
    # His shifts as he gave them, while the day they are counted from is still to come.
    shifts: Shifts | None = None
    height_cm: int | None = Field(default=None, ge=MIN_HEIGHT_CM, le=MAX_HEIGHT_CM)
    # On how many days of a cycle he wants to train, and the routine he asked for. Empty
    # means he left both to the trainer.
    training_days: int | None = Field(default=None, ge=1, le=MAX_TRAINING_DAYS)
    routine: Routine | None = None
    # The muscle groups he asked to bring up, the one he asked for last at the end.
    focus: tuple[Muscle, ...] = Field(default=(), max_length=MAX_FOCUS)
    # The aerobic minutes a week he did before the plan. Zero is an answer, and empty
    # means he has not said.
    aerobic_week_minutes: int | None = Field(default=None, ge=0, le=MAX_AEROBIC_WEEK_MIN)
    # The most aerobic minutes he wants in a session, in place of the share that is kept
    # for them. Zero is an answer: none.
    aerobic_session_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    # The most aerobic minutes he can do on a day of work, and on a day off, that has no
    # lifting. They are no time for a session. Zero is an answer, and until he says
    # anything there are none.
    aerobic_work_day_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    aerobic_off_day_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    # On how many of those days of a cycle he wants it at most. Empty means he left it to
    # the trainer. On none is said by minutes of zero.
    aerobic_days: int | None = Field(default=None, ge=1, le=MAX_AEROBIC_DAYS)
    # The muscles he says are tight, the one he named last at the end.
    tight: tuple[Tight, ...] = Field(default=(), max_length=MAX_TIGHT)
    # The sessions he moved to another date, the one he moved last at the end.
    moves: tuple[Move, ...] = Field(default=(), max_length=MAX_MOVES)

    @field_validator("equipment")
    @classmethod
    def _each_once_in_one_order(cls, value: tuple[Equipment, ...]) -> tuple[Equipment, ...]:
        return tuple(sorted(set(value)))


class ProfilePatch(_Model):
    """What one message says about him. A field that is empty says nothing."""

    goal: Goal | None = None
    experience: Experience | None = None
    equipment_add: tuple[Equipment, ...] = ()
    equipment_remove: tuple[Equipment, ...] = ()
    work_day_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    off_day_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    limitations_add: tuple[Limitation, ...] = Field(default=(), max_length=MAX_LIMITATIONS)
    limitations_remove: tuple[Limitation, ...] = Field(default=(), max_length=MAX_LIMITATIONS)
    # He said that nothing hurts.
    no_limitations: bool = False
    cycle: Cycle | None = None
    shifts: Shifts | None = None
    # A first day of a stretch of work, given on its own.
    first_work_day: date | None = None
    height_cm: int | None = Field(default=None, ge=MIN_HEIGHT_CM, le=MAX_HEIGHT_CM)
    training_days: int | None = Field(default=None, ge=1, le=MAX_TRAINING_DAYS)
    routine: Routine | None = None
    focus_add: tuple[Muscle, ...] = Field(default=(), max_length=len(Muscle))
    focus_remove: tuple[Muscle, ...] = Field(default=(), max_length=len(Muscle))
    aerobic_week_minutes: int | None = Field(default=None, ge=0, le=MAX_AEROBIC_WEEK_MIN)
    aerobic_session_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    aerobic_work_day_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    aerobic_off_day_minutes: int | None = Field(default=None, ge=0, le=MAX_MINUTES)
    aerobic_days: int | None = Field(default=None, ge=1, le=MAX_AEROBIC_DAYS)
    tight_add: tuple[Tight, ...] = Field(default=(), max_length=len(Tight))
    tight_remove: tuple[Tight, ...] = Field(default=(), max_length=len(Tight))
    # A session to do on another date. No message fills this in: code chooses it, from a
    # day he cannot train on (core/trainer/moves.py).
    move: Move | None = None
