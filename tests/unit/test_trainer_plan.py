"""The strength plan of a cycle: built by rule, the same every time, and honest about
what did not fit (docs/TRAINER.md)."""

from decimal import Decimal

import pytest

from core.trainer.exercises import BY_ID, Muscle, Pattern
from core.trainer.models import Area, Equipment, Experience, Goal
from core.trainer.plan import (
    CEILING_SETS,
    HALF_SHARE,
    MAX_SETS,
    MIN_SETS,
    Brief,
    Kind,
    NoteKind,
    Session,
    Slot,
    Split,
    aim_of,
    routine,
    shortened,
    strength_plan,
    weekly_sets,
)

GYM = frozenset({Equipment.GYM})
LARGE = set(Muscle) - HALF_SHARE


def brief(minutes: tuple[int, ...] = (75,) * 4, **changes: object) -> Brief:
    fields: dict[str, object] = {
        "goal": Goal.BUILD_MUSCLE,
        "experience": Experience.INTERMEDIATE,
        "equipment": GYM,
        "sore": frozenset(),
        "minutes": minutes,
        "cycle_days": 8,
    }
    return Brief(**(fields | changes))  # type: ignore[arg-type]


def times_trained(sessions: tuple[Session, ...], muscle: Muscle) -> int:
    """In how many sessions a muscle group is worked, directly or along the way."""
    return sum(
        any(muscle in (*slot.exercise.direct, *slot.exercise.indirect) for slot in one.slots)
        for one in sessions
    )


def test_the_same_person_gets_the_same_plan() -> None:
    assert strength_plan(brief()) == strength_plan(brief())


def test_four_sessions_in_a_gym_are_four_days_that_each_train_everything() -> None:
    plan = strength_plan(brief())
    assert plan.split is Split.FULL_BODY
    assert [one.kind for one in plan.sessions] == [Kind.FULL] * 4
    assert plan.notes == ()
    assert plan.aim == 10
    for session in plan.sessions:
        assert session.minutes <= 75
        trained = {muscle for slot in session.slots for muscle in slot.exercise.direct}
        # Legs, a push and a pull at the least, every day.
        assert {Muscle.CHEST, Muscle.SHOULDERS} & trained
        assert Muscle.BACK in trained
        assert {Muscle.QUADS, Muscle.HAMSTRINGS, Muscle.GLUTES} & trained
    # No two days open with the same lifts.
    opening = [tuple(slot.exercise.id for slot in one.slots[:3]) for one in plan.sessions]
    assert len({lift for day in opening for lift in day}) == 12
    for muscle in LARGE:
        # Rule `frequency`: twice in the cycle. Rule `volume`: at the aim, under the ceiling
        # for what is trained directly.
        assert times_trained(plan.sessions, muscle) >= 2, muscle
        assert plan.weekly_sets[muscle] >= plan.aim, muscle
    for muscle in HALF_SHARE:
        assert plan.weekly_sets[muscle] >= Decimal(plan.aim) / 2, muscle


def test_six_sessions_are_push_pull_and_legs_twice_round() -> None:
    plan = strength_plan(brief((70,) * 6))
    assert plan.split is Split.PUSH_PULL_LEGS
    assert [one.kind for one in plan.sessions] == [Kind.PUSH, Kind.PULL, Kind.LEGS] * 2
    assert all(times_trained(plan.sessions, muscle) >= 2 for muscle in LARGE)
    assert not [note for note in plan.notes if note.kind is NoteKind.SELDOM]
    push = plan.sessions[0]
    assert {slot.exercise.pattern for slot in push.slots} <= {
        Pattern.PUSH_HORIZONTAL,
        Pattern.PUSH_VERTICAL,
        Pattern.CHEST_FLY,
        Pattern.SIDE_DELT,
        Pattern.TRICEPS,
    }
    # The second time round the main lifts are other ones.
    first, second = plan.sessions[0].slots[0], plan.sessions[3].slots[0]
    assert first.exercise.pattern is second.exercise.pattern
    assert first.exercise.id != second.exercise.id


@pytest.mark.parametrize(
    ("sessions", "kinds"),
    [
        (1, [Kind.FULL]),
        (2, [Kind.FULL] * 2),
        (3, [Kind.FULL] * 3),
        (5, [Kind.UPPER, Kind.LOWER, Kind.PUSH, Kind.PULL, Kind.LEGS]),
        (9, [Kind.PUSH, Kind.PULL, Kind.LEGS] * 2),
    ],
)
def test_the_routine_is_chosen_so_that_everything_is_trained_twice(
    sessions: int, kinds: list[Kind]
) -> None:
    plan = strength_plan(brief((90,) * sessions))
    assert [one.kind for one in plan.sessions] == kinds
    if sessions >= 2:
        assert all(times_trained(plan.sessions, muscle) >= 2 for muscle in LARGE)


def test_a_routine_he_asks_for_by_name_is_made_and_what_it_costs_is_said() -> None:
    asked = strength_plan(brief((70,) * 3, split=Split.PUSH_PULL_LEGS))
    assert asked.split is Split.PUSH_PULL_LEGS
    assert [one.kind for one in asked.sessions] == [Kind.PUSH, Kind.PULL, Kind.LEGS]
    # With three sessions most muscle groups are worked once, and the plan says which.
    seldom = {note.muscle for note in asked.notes if note.kind is NoteKind.SELDOM}
    assert seldom >= {Muscle.CHEST, Muscle.QUADS, Muscle.BICEPS}
    assert routine(Split.FULL_BODY, 6) == (Split.FULL_BODY, (Kind.FULL,) * 6, True)
    assert routine(Split.UPPER_LOWER, 4)[1] == (Kind.UPPER, Kind.LOWER) * 2


def test_four_sessions_on_days_running_take_turns_and_whole_body_says_what_it_costs() -> None:
    assert routine(Split.AUTO, 4, back_to_back=True) == (
        Split.UPPER_LOWER,
        (Kind.UPPER, Kind.LOWER) * 2,
        True,
    )
    # Days apart, or another number of sessions: as it was.
    assert routine(Split.AUTO, 4)[1] == (Kind.FULL,) * 4
    assert routine(Split.AUTO, 3, back_to_back=True)[1] == (Kind.FULL,) * 3
    # What he asks for by name is what he gets, days running or not.
    assert routine(Split.FULL_BODY, 4, back_to_back=True)[1] == (Kind.FULL,) * 4
    turns = strength_plan(brief(back_to_back=True))
    assert turns.split is Split.UPPER_LOWER
    assert all(times_trained(turns.sessions, muscle) >= 2 for muscle in LARGE)
    assert NoteKind.BACK_TO_BACK not in [note.kind for note in turns.notes]
    whole = strength_plan(brief(back_to_back=True, split=Split.FULL_BODY))
    assert [note.kind for note in whole.notes].count(NoteKind.BACK_TO_BACK) == 1
    assert NoteKind.BACK_TO_BACK not in [note.kind for note in strength_plan(brief()).notes]


def test_no_session_at_all_is_an_empty_plan() -> None:
    plan = strength_plan(brief(()))
    assert plan.sessions == ()
    assert plan.notes == ()
    assert set(plan.weekly_sets.values()) == {Decimal(0)}


def test_a_session_is_shortened_for_a_day_with_less_time_the_same_way_a_plan_is() -> None:
    session = strength_plan(brief()).sessions[0]
    assert shortened(session, session.minutes) == session
    short = shortened(session, 30)
    assert short.minutes <= 30
    assert short.kind is session.kind
    # What is left is the start of what there was, in its order.
    kept = [slot.exercise.id for slot in short.slots]
    assert kept == [slot.exercise.id for slot in session.slots][: len(kept)]
    assert all(slot.sets >= MIN_SETS for slot in short.slots)


def test_a_routine_that_needs_more_sessions_than_he_has_gives_way_and_says_so() -> None:
    plan = strength_plan(brief((70,) * 2, split=Split.PUSH_PULL_LEGS))
    assert plan.split is Split.FULL_BODY
    assert plan.notes[0].kind is NoteKind.NOT_ENOUGH_SESSIONS
    assert routine(Split.AUTO, 2) == (Split.FULL_BODY, (Kind.FULL,) * 2, True)


def test_what_the_goal_and_his_experience_change() -> None:
    size = strength_plan(brief()).sessions[0].slots
    strong = strength_plan(brief(goal=Goal.STRENGTH)).sessions[0].slots
    new = strength_plan(brief(experience=Experience.BEGINNER)).sessions[0].slots
    main, other = size[0], size[-1]
    assert (main.low, main.high, main.in_reserve, main.rest_s) == (6, 10, 2, 150)
    assert (other.low, other.high, other.in_reserve, other.rest_s) == (10, 15, 1, 90)
    # For strength the main lifts are heavier and rest longer.
    assert (strong[0].low, strong[0].high, strong[0].rest_s) == (3, 6, 180)
    assert (strong[-1].low, strong[-1].high) == (8, 12)
    # A beginner stops a repetition earlier, and no set of anybody's ends at failure.
    assert new[0].in_reserve == main.in_reserve + 1
    for plan in (strength_plan(brief()), strength_plan(brief(goal=Goal.STRENGTH))):
        for session in plan.sessions:
            assert all(slot.in_reserve >= 1 for slot in session.slots)
            assert all(MIN_SETS <= slot.sets <= MAX_SETS for slot in session.slots)


def test_a_session_never_takes_longer_than_he_has_and_the_main_lifts_go_last() -> None:
    plan = strength_plan(brief((25, 25, 75, 75)))
    short = plan.sessions[0]
    assert short.minutes <= 25
    assert len(short.slots) >= 2
    assert all(slot.exercise.main for slot in short.slots)
    assert [note.session for note in plan.notes if note.kind is NoteKind.TRIMMED] == [1, 2]
    assert all(
        one.minutes <= minutes for one, minutes in zip(plan.sessions, (25, 25, 75, 75), strict=True)
    )
    # What the short days could not hold is said, and not squeezed into them.
    assert [note for note in plan.notes if note.kind is NoteKind.BELOW_AIM]


def test_a_session_too_short_for_anything_is_said_to_be() -> None:
    plan = strength_plan(brief((5, 75)))
    assert [note.session for note in plan.notes if note.kind is NoteKind.TOO_SHORT] == [1]
    assert len(plan.sessions[0].slots) == 2


def test_nothing_that_loads_what_hurts_is_in_the_plan_and_what_went_is_said() -> None:
    plan = strength_plan(brief(sore=frozenset({Area.KNEE, Area.SHOULDER})))
    for session in plan.sessions:
        for slot in session.slots:
            assert not slot.exercise.avoid & {Area.KNEE, Area.SHOULDER}, slot.exercise.id
    left = {note.pattern for note in plan.notes if note.kind is NoteKind.LEFT_OUT}
    assert {Pattern.SQUAT, Pattern.PUSH_HORIZONTAL, Pattern.PUSH_VERTICAL} <= left
    # The rest of him is still trained.
    assert times_trained(plan.sessions, Muscle.BACK) >= 2


def test_with_no_equipment_the_plan_is_made_of_what_the_body_can_do() -> None:
    plan = strength_plan(brief(equipment=frozenset({Equipment.BODYWEIGHT})))
    used = [slot.exercise for session in plan.sessions for slot in session.slots]
    assert used
    assert all(not one.needs for one in used)
    left = {note.pattern for note in plan.notes if note.kind is NoteKind.LEFT_OUT}
    assert {Pattern.PULL_HORIZONTAL, Pattern.PULL_VERTICAL} <= left


def test_the_aim_rises_slowly_to_a_ceiling() -> None:
    assert aim_of(Experience.INTERMEDIATE, 0) == 10
    assert aim_of(Experience.BEGINNER, 0) == 8
    assert [aim_of(Experience.INTERMEDIATE, n) for n in range(5)] == [10, 10, 11, 11, 12]
    assert aim_of(Experience.ADVANCED, 400) == CEILING_SETS
    assert aim_of(Experience.INTERMEDIATE, -3) == 10
    later = strength_plan(brief((90,) * 4, cycles_done=8))
    assert later.aim == 14
    assert all(later.weekly_sets[muscle] >= 14 for muscle in LARGE)


def test_a_set_counts_whole_for_what_it_trains_and_half_for_what_it_helps() -> None:
    bench = Slot(BY_ID["bench_press"], 3, 6, 10, 2, 150)
    curl = Slot(BY_ID["dumbbell_curl"], 2, 10, 15, 1, 90)
    week = weekly_sets([Session(1, Kind.FULL, (bench, curl))], cycle_days=7)
    assert week[Muscle.CHEST] == Decimal("3.0")
    assert week[Muscle.TRICEPS] == Decimal("1.5")
    assert week[Muscle.SHOULDERS] == Decimal("1.5")
    assert week[Muscle.BICEPS] == Decimal("2.0")
    assert week[Muscle.QUADS] == Decimal("0.0")
    # A cycle of eight days is less in seven.
    longer = weekly_sets([Session(1, Kind.FULL, (bench,))], cycle_days=8)
    assert longer[Muscle.CHEST] == Decimal("2.6")
    assert bench.seconds == 3 * (40 + 150) + 90
