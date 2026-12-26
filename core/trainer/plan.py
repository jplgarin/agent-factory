"""The strength work of one cycle, built by rule (docs/TRAINER.md).

Nothing here is chosen by a model. The same person, with the same library, gets the same
plan, and every choice in it goes back to a rule in core/trainer/evidence.py: which
routine, how many sets, how many repetitions, how close to failure, how long to rest.

What does not fit is left out and said. A movement with no exercise that suits what he
has or what hurts, a session shorter than the plan wants, a muscle that ends up with
fewer sets than the aim: each is a note on the plan, and never squeezed in.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache

from core.trainer.exercises import MAIN, Exercise, Muscle, Pattern, choices
from core.trainer.models import Area, Equipment, Experience, Goal

# The rules this module applies, by their names in core/trainer/evidence.py.
USES = (
    "frequency",
    "volume",
    "load",
    "effort",
    "rest",
    "fits_the_person",
    "full_range",
    "balance",
    "focus",
    "trunk",
)

DAYS_IN_A_WEEK = 7
MAX_SESSIONS = 6
# Sets of one exercise in one session.
MIN_SETS, MAX_SETS = 2, 4
# Rule `volume`: sets a week for a major muscle group. Ten is the source's. The lower
# start for a beginner, the slow rise and the ceiling are ours.
START_SETS = {Experience.BEGINNER: 8, Experience.INTERMEDIATE: 10, Experience.ADVANCED: 10}
CEILING_SETS = 16
CYCLES_FOR_ONE_MORE_SET = 2
# A set that trains a muscle along the way counts as half a set of it.
INDIRECT = Decimal("0.5")
# Calves and trunk aim at half of what the large groups do.
HALF_SHARE = frozenset({Muscle.CALVES, Muscle.CORE})
# Rule `frequency`: how often each muscle group is trained in a cycle.
TIMES_A_CYCLE = 2
# Rule `focus`: the sets a week a muscle group he asks to bring up is aimed at, over
# what the others are.
FOCUS_EXTRA_SETS = 4
# Rule `balance`: a muscle group this close to its aim is not under it.
WITHIN = Decimal("0.5")
# How many sets are taken from one session to make room for one that is missed more,
# and how many such exchanges a plan gets. Both only stop a search that found nothing.
MOST_SETS_FREED, MOST_EXCHANGES = 4, 16

# What a session is assumed to take beside the rests, in seconds.
WARM_UP_S = 360
SET_S = 40
CHANGE_S = 90
# How short a session can be made before it is no session, and how many exercises one
# holds at most.
FEWEST_SLOTS, MOST_SLOTS = 2, 9

P = Pattern


class Split(StrEnum):
    """How the work is shared between the sessions of a cycle."""

    AUTO = "auto"
    FULL_BODY = "full_body"
    PUSH_PULL_LEGS = "push_pull_legs"
    UPPER_LOWER = "upper_lower"


class Kind(StrEnum):
    FULL = "full"
    PUSH = "push"
    PULL = "pull"
    LEGS = "legs"
    UPPER = "upper"
    LOWER = "lower"


# Each session as a list of movements, the most important first: what is at the end is
# what goes when time is short. The four days of a full body routine all train
# everything, each led by other movements: the legs bend at the knee one day and at the
# hip the next, and the push and the pull go forward one day and overhead the next,
# so no two days running are led by the same movement. That is what
# lets them fall on days running (rule `spacing`). Rule `trunk`: the trunk is moved one
# day and held the next.
_FULL_DAYS = (
    (P.SQUAT, P.PUSH_HORIZONTAL, P.PULL_VERTICAL, P.HAMSTRING, P.SIDE_DELT, P.TRICEPS, P.CORE),
    (P.HINGE, P.PUSH_VERTICAL, P.PULL_HORIZONTAL, P.QUAD, P.BICEPS, P.CALF, P.CHEST_FLY, P.BRACE),
    (P.LUNGE, P.PUSH_HORIZONTAL, P.PULL_VERTICAL, P.HAMSTRING, P.REAR_DELT, P.BICEPS, P.CORE),
    (P.HINGE, P.PUSH_VERTICAL, P.PULL_HORIZONTAL, P.QUAD, P.TRICEPS, P.CALF, P.SIDE_DELT, P.BRACE),
)
# Two main lifts and the smaller work around them, so that a routine starts near the aim
# of the rule `volume` and sets are added from there, and not taken away.
_SLOTS: dict[Kind, tuple[Pattern, ...]] = {
    Kind.PUSH: (P.PUSH_HORIZONTAL, P.PUSH_VERTICAL, P.CHEST_FLY, P.SIDE_DELT, P.TRICEPS, P.TRICEPS),
    Kind.PULL: (P.PULL_VERTICAL, P.PULL_HORIZONTAL, P.REAR_DELT, P.BICEPS, P.BICEPS, P.CORE),
    Kind.LEGS: (P.SQUAT, P.HINGE, P.LUNGE, P.HAMSTRING, P.QUAD, P.CALF, P.BRACE),
    Kind.UPPER: (
        P.PUSH_HORIZONTAL,
        P.PULL_HORIZONTAL,
        P.PUSH_VERTICAL,
        P.PULL_VERTICAL,
        P.SIDE_DELT,
        P.BICEPS,
        P.TRICEPS,
    ),
    Kind.LOWER: (P.SQUAT, P.HINGE, P.LUNGE, P.HAMSTRING, P.QUAD, P.CALF, P.CORE, P.BRACE),
}
_PUSHES = frozenset(_SLOTS[Kind.PUSH])
_PULLS = frozenset(_SLOTS[Kind.PULL])
_LEG_WORK = frozenset(_SLOTS[Kind.LOWER])
# The movements a session of each kind may hold. Work that is added to reach an aim stays
# inside it: a day of pushing does not end with a leg curl.
_BELONGS: dict[Kind, frozenset[Pattern]] = {
    Kind.FULL: frozenset(Pattern),
    Kind.PUSH: _PUSHES,
    Kind.PULL: _PULLS,
    Kind.LEGS: _LEG_WORK,
    Kind.UPPER: _PUSHES | _PULLS,
    Kind.LOWER: _LEG_WORK,
}
_PPL = (Kind.PUSH, Kind.PULL, Kind.LEGS)
_UL = (Kind.UPPER, Kind.LOWER)
# The routine for each number of sessions, when he asks for none. Each trains every
# muscle group twice in the cycle from two sessions on.
_AUTO: dict[int, tuple[Kind, ...]] = {
    1: (Kind.FULL,),
    2: (Kind.FULL,) * 2,
    3: (Kind.FULL,) * 3,
    4: (Kind.FULL,) * 4,
    5: (*_UL, *_PPL),
    6: (*_PPL, *_PPL),
}
# What he gets when he asks for a routine by name.
_ASKED: dict[Split, dict[int, tuple[Kind, ...]]] = {
    Split.FULL_BODY: {n: (Kind.FULL,) * n for n in range(1, MAX_SESSIONS + 1)},
    Split.PUSH_PULL_LEGS: {
        3: _PPL,
        4: (*_PPL, Kind.FULL),
        5: (*_PPL, *_UL),
        6: (*_PPL, *_PPL),
    },
    Split.UPPER_LOWER: {
        2: _UL,
        3: (*_UL, Kind.FULL),
        4: (*_UL, *_UL),
        5: (*_UL, *_PPL),
        6: (*_UL, *_UL, *_UL),
    },
}


class NoteKind(StrEnum):
    # No exercise of a movement suits what he has or what hurts.
    LEFT_OUT = "left_out"
    # A session was cut to fit the minutes he has.
    TRIMMED = "trimmed"
    # A session is too short even for the least of it.
    TOO_SHORT = "too_short"
    # A muscle group is trained fewer times in the cycle than the rule asks.
    SELDOM = "seldom"
    # A muscle group gets fewer sets a week than the aim.
    BELOW_AIM = "below_aim"
    # The routine he asked for cannot be made with so few sessions.
    NOT_ENOUGH_SESSIONS = "not_enough_sessions"
    # Full body sessions fall on days running. Said, and not a fault: rule `spacing`.
    BACK_TO_BACK = "back_to_back"


@dataclass(frozen=True, slots=True)
class Note:
    kind: NoteKind
    session: int | None = None
    pattern: Pattern | None = None
    muscle: Muscle | None = None


@dataclass(frozen=True, slots=True)
class Brief:
    """What a plan is made from."""

    goal: Goal
    experience: Experience
    equipment: frozenset[Equipment]
    # The parts of him that hurt.
    sore: frozenset[Area]
    # The minutes he has for each strength session of the cycle, in order.
    minutes: tuple[int, ...]
    cycle_days: int = DAYS_IN_A_WEEK
    split: Split = Split.AUTO
    # How many cycles of this plan he has done. The work rises with it.
    cycles_done: int = 0
    # Some of the sessions fall on days running.
    back_to_back: bool = False
    # The muscle groups he asked to bring up.
    focus: frozenset[Muscle] = frozenset()


@dataclass(frozen=True, slots=True)
class Slot:
    exercise: Exercise
    sets: int
    # Repetitions, or seconds for an exercise that is held.
    low: int
    high: int
    # How many repetitions short of failure a set ends.
    in_reserve: int
    rest_s: int

    @property
    def seconds(self) -> int:
        return self.sets * (SET_S + self.rest_s) + CHANGE_S


@dataclass(frozen=True, slots=True)
class Session:
    # Which session of the cycle it is, from one.
    number: int
    kind: Kind
    slots: tuple[Slot, ...]

    @property
    def seconds(self) -> int:
        return WARM_UP_S + sum(slot.seconds for slot in self.slots)

    @property
    def minutes(self) -> int:
        return -(-self.seconds // 60)


@dataclass(frozen=True, slots=True)
class StrengthPlan:
    split: Split
    sessions: tuple[Session, ...]
    # The sets a week each muscle group is aimed at, and what it gets.
    aim: int
    weekly_sets: dict[Muscle, Decimal]
    notes: tuple[Note, ...]


def aim_of(experience: Experience, cycles_done: int) -> int:
    """The sets a week a major muscle group is aimed at, this far into the plan."""
    risen = max(cycles_done, 0) // CYCLES_FOR_ONE_MORE_SET
    return min(START_SETS[experience] + risen, CEILING_SETS)


def routine(split: Split, sessions: int) -> tuple[Split, tuple[Kind, ...], bool]:
    """The sessions of a cycle, the routine they make, and whether what he asked for
    could be made. Too few sessions for the routine he named gives the one for that
    number of sessions."""
    count = max(1, min(sessions, MAX_SESSIONS))
    asked = _ASKED.get(split, {}).get(count)
    kinds = asked or _AUTO[count]
    made = split if asked else _named(kinds)
    return made, kinds, asked is not None or split is Split.AUTO


def _named(kinds: Sequence[Kind]) -> Split:
    if set(kinds) == {Kind.FULL}:
        return Split.FULL_BODY
    return Split.PUSH_PULL_LEGS if Kind.PUSH in kinds else Split.UPPER_LOWER


def top_of(goal: Goal, experience: Experience, exercise: Exercise) -> int:
    """The top of the range of repetitions an exercise is given. Reaching it in every
    set is what earns a heavier load (rule `progression`)."""
    return _dose(goal, experience, exercise).high


def _dose(goal: Goal, experience: Experience, exercise: Exercise) -> Slot:
    """Rules `load`, `effort` and `rest` for one exercise, at its fewest sets."""
    careful = 1 if experience is Experience.BEGINNER else 0
    if exercise.hold:
        return Slot(exercise, MIN_SETS, 20, 40, 1 + careful, 60)
    if exercise.pattern in MAIN:
        low, high, rest = (3, 6, 180) if goal is Goal.STRENGTH else (6, 10, 150)
        return Slot(exercise, MIN_SETS + 1, low, high, 2 + careful, rest)
    low, high = (8, 12) if goal is Goal.STRENGTH else (10, 15)
    return Slot(exercise, MIN_SETS, low, high, (2 if goal is Goal.STRENGTH else 1) + careful, 90)


def weekly_sets(sessions: Sequence[Session], cycle_days: int) -> dict[Muscle, Decimal]:
    """The sets each muscle group gets in seven days, an indirect set counting as half."""
    total: Counter[Muscle] = Counter()
    for session in sessions:
        for slot in session.slots:
            for muscle in slot.exercise.direct:
                total[muscle] += 2 * slot.sets
            for muscle in slot.exercise.indirect:
                total[muscle] += slot.sets
    week = Decimal(DAYS_IN_A_WEEK) / Decimal(max(cycle_days, 1))
    return {
        muscle: (Decimal(total[muscle]) * INDIRECT * week).quantize(Decimal("0.1"))
        for muscle in Muscle
    }


def aims_of(aim: int, focus: frozenset[Muscle] = frozenset()) -> dict[Muscle, Decimal]:
    """The sets a week each muscle group is aimed at. Calves and trunk aim at half of
    what the large groups do. Rule `focus`: one he asked to bring up aims higher."""
    aims: dict[Muscle, Decimal] = {}
    for muscle in Muscle:
        sets = Decimal(aim + FOCUS_EXTRA_SETS if muscle in focus else aim)
        aims[muscle] = sets / 2 if muscle in HALF_SHARE else sets
    return aims


def shortened(session: Session, minutes: int) -> Session:
    """A session as it is done on a day he has less time than the plan counted on."""
    return _trimmed(session, minutes)[0]


def _trimmed(session: Session, minutes: int) -> tuple[Session, NoteKind | None]:
    """A session cut to the minutes he has: sets off the end first, then whole
    exercises off the end, and the main lifts last."""
    slots, cut = list(session.slots), False

    def fits() -> bool:
        return WARM_UP_S + sum(slot.seconds for slot in slots) <= minutes * 60

    while not fits():
        cut = True
        spare = [
            index
            for index, slot in enumerate(slots)
            if slot.sets > MIN_SETS and not slot.exercise.main
        ] or [index for index, slot in enumerate(slots) if slot.sets > MIN_SETS]
        if spare:
            slots[spare[-1]] = replace(slots[spare[-1]], sets=slots[spare[-1]].sets - 1)
        elif len(slots) > FEWEST_SLOTS:
            slots.pop()
        else:
            return replace(session, slots=tuple(slots)), NoteKind.TOO_SHORT
    return replace(session, slots=tuple(slots)), NoteKind.TRIMMED if cut else None


def _filled(
    sessions: list[Session], brief: Brief, minutes: Sequence[int], aims: dict[Muscle, Decimal]
) -> list[Session]:
    """Work added, a set at a time, to the muscle group furthest under its aim: a set
    where an exercise of it has room, or else one more exercise of it, in a session that
    still has the time."""
    while True:
        got = weekly_sets(sessions, brief.cycle_days)
        short = sorted(
            ((aims[muscle] - got[muscle], muscle) for muscle in Muscle),
            key=lambda pair: (-pair[0], pair[1].value),
        )
        for missing, muscle in short:
            if missing <= 0:
                return sessions
            place = _room_for(sessions, minutes, muscle)
            if place is not None:
                at, index = place
                slots = list(sessions[at].slots)
                slots[index] = replace(slots[index], sets=slots[index].sets + 1)
                sessions[at] = replace(sessions[at], slots=tuple(slots))
                break
            more = _one_more(sessions, brief, minutes, muscle)
            if more is not None:
                at, slot = more
                sessions[at] = replace(sessions[at], slots=(*sessions[at].slots, slot))
                break
        else:
            return sessions


def _short(
    sessions: Sequence[Session], cycle_days: int, aims: dict[Muscle, Decimal]
) -> list[Decimal]:
    """How far under its aim each muscle group is, the furthest first. One plan is more
    even than another when this list is the smaller: its worst gap is smaller, or the
    same and its next worst is."""
    got = weekly_sets(sessions, cycle_days)
    return sorted((max(aims[muscle] - got[muscle], Decimal(0)) for muscle in Muscle), reverse=True)


def _least_missed(
    sessions: Sequence[Session], at: int, aims: dict[Muscle, Decimal], cycle_days: int
) -> tuple[int, int] | None:
    """The exercise of one session that can best spare work, and how many sets of it:
    the one whose muscle groups would all still be furthest over their aims without it.

    One set comes off an exercise that has more than the fewest. A whole exercise goes
    only when it is one of the smaller ones and its movement is still trained somewhere
    else in the cycle, so that nothing a routine is made of leaves the plan. Whether
    taking it leaves the plan more even is for the caller to judge.
    """
    got = weekly_sets(sessions, cycle_days)
    week = Decimal(DAYS_IN_A_WEEK) / Decimal(max(cycle_days, 1))
    session = sessions[at]
    elsewhere = Counter(slot.exercise.pattern for one in sessions for slot in one.slots)

    def margin(slot: Slot, sets: int) -> Decimal:
        direct = [got[muscle] - sets * week - aims[muscle] for muscle in slot.exercise.direct]
        along = [
            got[muscle] - sets * week * INDIRECT - aims[muscle] for muscle in slot.exercise.indirect
        ]
        return min(direct + along)

    best: tuple[Decimal, int, int] | None = None
    for index, slot in enumerate(session.slots):
        if slot.sets > MIN_SETS:
            spare = (margin(slot, 1), index, 1)
        elif (
            not slot.exercise.main
            and len(session.slots) > FEWEST_SLOTS
            and elsewhere[slot.exercise.pattern] > 1
        ):
            spare = (margin(slot, slot.sets), index, slot.sets)
        else:
            continue
        if best is None or spare[0] >= best[0]:
            best = spare
    return None if best is None else (best[1], best[2])


def _exchanged(
    sessions: Sequence[Session], brief: Brief, minutes: Sequence[int], aims: dict[Muscle, Decimal]
) -> list[Session] | None:
    """The plan after the one exchange that evens it most: work taken from one session
    where it is least missed, and the time given to what is furthest under its aim.
    None if no exchange leaves it more even."""
    now = _short(sessions, brief.cycle_days, aims)
    best: tuple[list[Decimal], list[Session]] | None = None
    for at in range(len(sessions)):
        trial = list(sessions)
        for _ in range(MOST_SETS_FREED):
            give = _least_missed(trial, at, aims, brief.cycle_days)
            if give is None:
                break
            index, sets = give
            slots = list(trial[at].slots)
            if sets == slots[index].sets:
                del slots[index]
            else:
                slots[index] = replace(slots[index], sets=slots[index].sets - sets)
            trial[at] = replace(trial[at], slots=tuple(slots))
            after = _filled(list(trial), brief, minutes, aims)
            gaps = _short(after, brief.cycle_days, aims)
            if gaps < (now if best is None else best[0]):
                best = (gaps, after)
                break
    return None if best is None else best[1]


def _levelled(
    sessions: list[Session], brief: Brief, minutes: Sequence[int], aims: dict[Muscle, Decimal]
) -> list[Session]:
    """Rule `balance`. Where every session is full and a muscle group is still under its
    aim, sets are moved to it from the groups that are over theirs, one exchange at a
    time, for as long as each leaves the plan more even."""
    for _ in range(MOST_EXCHANGES):
        if _short(sessions, brief.cycle_days, aims)[0] <= WITHIN:
            break
        better = _exchanged(sessions, brief, minutes, aims)
        if better is None:
            break
        sessions = better
    return sessions


def _one_more(
    sessions: Sequence[Session], brief: Brief, minutes: Sequence[int], muscle: Muscle
) -> tuple[int, Slot] | None:
    """One more exercise for a muscle group, at its fewest sets: the smaller movements
    before the main lifts, in the session with the most time left that does not have it
    yet and is not full."""
    by_time_left = sorted(
        range(len(sessions)), key=lambda at: (sessions[at].seconds - minutes[at] * 60, at)
    )
    in_use = Counter(slot.exercise.id for one in sessions for slot in one.slots)
    for at in by_time_left:
        session = sessions[at]
        if len(session.slots) >= MOST_SLOTS:
            continue
        there = {slot.exercise.id for slot in session.slots}
        for pattern in sorted(_BELONGS[session.kind], key=lambda one: (one in MAIN, one.value)):
            # The exercise of the movement that the cycle has used least, for variety.
            options = sorted(
                choices(pattern, brief.equipment, brief.sore), key=lambda one: in_use[one.id]
            )
            for exercise in options:
                if muscle not in exercise.direct or exercise.id in there:
                    continue
                slot = replace(_dose(brief.goal, brief.experience, exercise), sets=MIN_SETS)
                if session.seconds + slot.seconds <= minutes[at] * 60:
                    return at, slot
    return None


def _room_for(
    sessions: Sequence[Session], minutes: Sequence[int], muscle: Muscle
) -> tuple[int, int] | None:
    """Where one more set for a muscle group can go: the exercise that trains it
    directly and has the fewest sets, in a session with time left for it."""
    best: tuple[int, int, int] | None = None
    for at, session in enumerate(sessions):
        for index, slot in enumerate(session.slots):
            if muscle not in slot.exercise.direct or slot.sets >= MAX_SETS:
                continue
            if session.seconds + SET_S + slot.rest_s > minutes[at] * 60:
                continue
            if best is None or slot.sets < best[0]:
                best = (slot.sets, at, index)
    return None if best is None else (best[1], best[2])


def _trains(session: Session, muscle: Muscle) -> bool:
    """Whether a session works a muscle group, directly or along the way."""
    return any(
        muscle in slot.exercise.direct or muscle in slot.exercise.indirect for slot in session.slots
    )


@lru_cache(maxsize=128)
def strength_plan(brief: Brief) -> StrengthPlan:
    """The strength sessions of one cycle for one person.

    The same brief always gives the same plan, and the levelling can take a few tenths
    of a second, so a plan that was worked out is handed back when it is asked for again.
    """
    minutes = brief.minutes[:MAX_SESSIONS]
    if not minutes:
        # No day to train on is no plan, and not a session invented for him.
        aim = aim_of(brief.experience, brief.cycles_done)
        nothing = dict.fromkeys(Muscle, Decimal(0))
        return StrengthPlan(
            split=Split.FULL_BODY, sessions=(), aim=aim, weekly_sets=nothing, notes=()
        )
    split, kinds, as_asked = routine(brief.split, len(minutes))
    notes: list[Note] = [] if as_asked else [Note(NoteKind.NOT_ENOUGH_SESSIONS)]
    if brief.back_to_back and kinds.count(Kind.FULL) >= TIMES_A_CYCLE:
        notes.append(Note(NoteKind.BACK_TO_BACK))
    used: Counter[Pattern] = Counter()
    full_days = 0
    sessions: list[Session] = []
    for number, kind in enumerate(kinds, start=1):
        if kind is Kind.FULL:
            patterns = _FULL_DAYS[full_days % len(_FULL_DAYS)]
            full_days += 1
        else:
            patterns = _SLOTS[kind]
        slots: list[Slot] = []
        for pattern in patterns:
            options = choices(pattern, brief.equipment, brief.sore)
            if not options:
                notes.append(Note(NoteKind.LEFT_OUT, session=number, pattern=pattern))
                continue
            # Another exercise of the movement each time it comes round in the cycle.
            exercise = options[used[pattern] % len(options)]
            used[pattern] += 1
            slots.append(_dose(brief.goal, brief.experience, exercise))
        session, cut = _trimmed(Session(number, kind, tuple(slots)), minutes[number - 1])
        if cut is not None:
            notes.append(Note(cut, session=number))
        sessions.append(session)

    aim = aim_of(brief.experience, brief.cycles_done)
    aims = aims_of(aim, brief.focus)
    sessions = _levelled(_filled(sessions, brief, minutes, aims), brief, minutes, aims)
    got = weekly_sets(sessions, brief.cycle_days)
    for muscle in Muscle:
        times = sum(_trains(session, muscle) for session in sessions)
        if times < TIMES_A_CYCLE and len(sessions) >= TIMES_A_CYCLE:
            notes.append(Note(NoteKind.SELDOM, muscle=muscle))
        if got[muscle] < aims[muscle] - WITHIN:
            notes.append(Note(NoteKind.BELOW_AIM, muscle=muscle))
    return StrengthPlan(
        split=split, sessions=tuple(sessions), aim=aim, weekly_sets=got, notes=tuple(notes)
    )
