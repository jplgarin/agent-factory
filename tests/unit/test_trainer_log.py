"""What he did in a session and the load that follows from it (docs/TRAINER.md). All of
it is code: the short form he reports sets in, the day by day history of an exercise,
and rule `progression` applied to it."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from core.trainer.exercises import BY_ID, LIBRARY, MAIN
from core.trainer.log import (
    DAYS_FOR_A_CYCLE,
    MAX_EXERCISES_REPORTED,
    MAX_SETS_REPORTED,
    OTHER_STEP_KG,
    STEP_KG,
    Day,
    Done,
    Numbered,
    cycles_trained,
    done,
    history,
    proposal,
    quick_sets,
    step_of,
)
from core.trainer.measures import quick
from core.trainer.models import Cycle, Equipment

FIRST = date(2026, 12, 30)
BENCH, CURL, PLANK = BY_ID["bench_press"], BY_ID["dumbbell_curl"], BY_ID["plank"]
FOUR_AND_FOUR = Cycle(work_days=4, off_days=4, first_work_day=date(2026, 12, 25))


def did(exercise: str, load: str, *reps: int) -> Done:
    one = done(exercise, load, reps)
    assert one is not None
    return one


def days(*loads_and_reps: tuple[str, tuple[int, ...]]) -> list[Day]:
    return [
        Day(FIRST + timedelta(days=8 * at), Decimal(load), reps)
        for at, (load, reps) in enumerate(loads_and_reps)
    ]


@pytest.mark.parametrize(
    ("text", "number", "load", "reps"),
    [
        ("1 80 8 8 8 7", 1, "80", (8, 8, 8, 7)),
        ("1: 80kg 8 8 8 7", 1, "80", (8, 8, 8, 7)),
        ("1. 80 kg 8, 8, 8, 7.", 1, "80", (8, 8, 8, 7)),
        ("2 82,5 8 8", 2, "82.5", (8, 8)),
        ("2 82.5 x 8 x 8", 2, "82.5", (8, 8)),
        ("3 0 10 9 8", 3, "0", (10, 9, 8)),
        ("  7 22,5 KILOS 12 12 10  ", 7, "22.5", (12, 12, 10)),
        ("8 0 45", 8, "0", (45,)),
    ],
)
def test_sets_are_reported_with_numbers_alone(
    text: str, number: int, load: str, reps: tuple[int, ...]
) -> None:
    assert quick_sets(text) == Numbered(number, Decimal(load), reps)
    # And it is nobody else's short form.
    assert quick(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "1 80",
        "12",
        "peso 80,4",
        "hice 1 80 8 8 8",
        "1 80 8 8 8 y me dolió el hombro",
        # A comma after the kilos could be a decimal: not guessed.
        "1 80,8,8,8",
        "1 80 " + " ".join(["8"] * (MAX_SETS_REPORTED + 1)),
        "123 80 8 8",
        "1 8000 8 8",
        "",
    ],
)
def test_anything_else_is_not_the_short_form(text: str) -> None:
    assert quick_sets(text) is None


def test_sets_that_cannot_have_been_done_are_not_taken() -> None:
    assert done("bench_press", "80", [8, 8]) == Done(
        exercise="bench_press", load_kg=Decimal("80.00"), reps=(8, 8)
    )
    assert done("plank", 0, [120]) is not None
    for exercise, load, reps in (
        ("a_lift_of_his_own", "80", [8]),
        ("bench_press", "501", [8]),
        ("bench_press", "-5", [8]),
        ("bench_press", "eighty", [8]),
        ("bench_press", "80", []),
        ("bench_press", "80", [0]),
        ("bench_press", "80", [101]),
        ("plank", "0", [601]),
        ("bench_press", "80", [8] * (MAX_SETS_REPORTED + 1)),
    ):
        assert done(exercise, load, reps) is None, (exercise, load, reps)
    assert MAX_EXERCISES_REPORTED == 12


def test_a_day_of_an_exercise_is_its_heaviest_load_and_every_set_at_it() -> None:
    entries = [
        # Warm-up sets, then the work, then more of it in another message.
        (FIRST, did("bench_press", "40", 10)),
        (FIRST, did("bench_press", "80", 8, 8)),
        (FIRST, did("bench_press", "80", 7)),
        (FIRST, did("dumbbell_curl", "14", 12, 12)),
        (FIRST + timedelta(days=8), did("bench_press", "82.5", 6, 6)),
    ]
    found = history(reversed(entries))
    assert found["bench_press"] == [
        Day(FIRST, Decimal("80.00"), (7, 8, 8)),
        Day(FIRST + timedelta(days=8), Decimal("82.50"), (6, 6)),
    ]
    assert found["dumbbell_curl"] == [Day(FIRST, Decimal("14.00"), (12, 12))]
    assert history([]) == {}


def test_the_load_goes_up_after_two_sessions_at_the_top_and_not_before() -> None:
    top = (10, 10, 10, 10)
    assert proposal([], BENCH, top=10) is None
    once = proposal(days(("80", top)), BENCH, top=10)
    assert once is not None
    assert (once.load_kg, once.up) == (Decimal("80"), False)
    twice = proposal(days(("80", top), ("80", top)), BENCH, top=10)
    assert twice is not None
    # A twentieth more, in steps of the barbell's plates.
    assert (twice.load_kg, twice.up) == (Decimal("85.0"), True)
    assert twice.last == days(("80", top), ("80", top))[-1]
    # One set short of the top in either session, and it stays.
    short = proposal(days(("80", top), ("80", (10, 10, 10, 9))), BENCH, top=10)
    assert short is not None
    assert not short.up
    # A session at another load in between does not count for this one.
    moved = proposal(days(("80", top), ("82.5", top)), BENCH, top=10)
    assert moved is not None
    assert (moved.load_kg, moved.up) == (Decimal("82.5"), False)


def test_a_small_exercise_goes_up_by_less_and_one_with_no_load_does_not() -> None:
    top = (15, 15)
    curl = proposal(days(("14", top), ("14", top)), CURL, top=15)
    assert curl is not None
    # The least a dumbbell can go up by.
    assert curl.load_kg == Decimal("16")
    held = proposal(days(("0", (40, 40)), ("0", (40, 40))), PLANK, top=40)
    assert held is not None
    assert (held.load_kg, held.up) == (Decimal("0"), False)


def test_the_least_that_can_be_added_follows_what_an_exercise_is_loaded_with() -> None:
    assert step_of(BENCH) == STEP_KG[Equipment.BARBELL]
    assert step_of(CURL) == STEP_KG[Equipment.DUMBBELLS]
    assert step_of(PLANK) == OTHER_STEP_KG
    assert all(step_of(one) > 0 for one in LIBRARY)
    assert CURL.pattern not in MAIN


def test_a_cycle_counts_when_he_trained_on_two_of_its_days() -> None:
    start = FOUR_AND_FOUR.first_work_day
    day = lambda number: start + timedelta(days=number)  # noqa: E731
    # Two days in the first cycle, one in the second, two in the third, which is today's.
    trained = [day(4), day(5), day(12), day(20), day(21)]
    assert cycles_trained(FOUR_AND_FOUR, trained, day(22), sessions=4) == 1
    # The cycle today is in counts once it is over.
    assert cycles_trained(FOUR_AND_FOUR, trained, day(24), sessions=4) == 2
    # The same day twice is one day, and with one session in a cycle one day is enough.
    assert cycles_trained(FOUR_AND_FOUR, [day(12), day(12)], day(24), sessions=4) == 0
    assert cycles_trained(FOUR_AND_FOUR, [day(12)], day(24), sessions=1) == 1
    assert cycles_trained(FOUR_AND_FOUR, [], day(24), sessions=4) == 0
    assert DAYS_FOR_A_CYCLE == 2
