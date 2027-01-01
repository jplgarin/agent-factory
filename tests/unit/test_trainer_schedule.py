"""Where the sessions of a cycle go, and the plan that comes of what is known of him
(docs/TRAINER.md). Nothing here is kept: the plan is worked out from the profile every
time, so a change in his life is a change in one sentence."""

from datetime import date, timedelta

import pytest

from core.trainer.models import (
    Area,
    Cycle,
    Equipment,
    Experience,
    Goal,
    Limitation,
    Muscle,
    Profile,
    ProfilePatch,
    Routine,
    Shifts,
)
from core.trainer.plan import Kind, NoteKind, Split
from core.trainer.planning import cycle_plan, day_in_cycle, lacks
from core.trainer.profile import Topic, change, confirmed, missing
from core.trainer.schedule import (
    MOST_DAYS,
    SHORTEST_SESSION_MIN,
    USUAL_DAYS,
    Placement,
    longest_run,
    placement,
)

MONDAY = date(2026, 12, 28)
FOUR_AND_FOUR = Cycle(work_days=4, off_days=4, first_work_day=MONDAY)
A_WEEK = Cycle(work_days=5, off_days=2, first_work_day=MONDAY)
# Somebody who works four days and has four off, and trains on the days off.
HIM = Profile(
    goal=Goal.RECOMPOSITION,
    experience=Experience.ADVANCED,
    equipment=(Equipment.GYM,),
    work_day_minutes=0,
    off_day_minutes=90,
    limitations_known=True,
    cycle=FOUR_AND_FOUR,
)


def kinds(profile: Profile) -> list[Kind]:
    plan = cycle_plan(profile)
    assert plan is not None
    return [session.kind for session in plan.strength.sessions]


def days(profile: Profile) -> tuple[int, ...]:
    plan = cycle_plan(profile)
    assert plan is not None
    return plan.placement.days


def test_sessions_go_only_on_days_with_time_for_one() -> None:
    where = placement(FOUR_AND_FOUR, work_minutes=0, off_minutes=90)
    assert where == Placement(days=(4, 5, 6, 7), minutes=(90,) * 4, length=8, back_to_back=True)
    just_short = placement(
        FOUR_AND_FOUR, work_minutes=SHORTEST_SESSION_MIN - 1, off_minutes=SHORTEST_SESSION_MIN
    )
    assert just_short.days == (4, 5, 6, 7)
    never = placement(FOUR_AND_FOUR, work_minutes=0, off_minutes=0)
    assert never == Placement(days=(), minutes=(), length=8, back_to_back=False)


def test_sessions_are_put_as_far_apart_as_his_days_allow() -> None:
    every_day = placement(FOUR_AND_FOUR, work_minutes=45, off_minutes=90)
    # Every other day of eight, from the first, and none of them days running.
    assert every_day.days == (0, 2, 4, 6)
    assert every_day.minutes == (45, 45, 90, 90)
    assert not every_day.back_to_back
    weekly = placement(A_WEEK, work_minutes=60, off_minutes=90)
    # Four days in seven cannot all be apart. Two are together, and it is said.
    assert weekly.days == (1, 3, 5, 6)
    assert weekly.back_to_back
    three = placement(A_WEEK, work_minutes=60, off_minutes=90, wanted=3)
    assert not three.back_to_back
    assert len(three.days) == 3


@pytest.mark.parametrize(("wanted", "got"), [(None, USUAL_DAYS), (1, 1), (2, 2), (6, 6), (9, 6)])
def test_he_trains_on_as_many_days_as_he_asks_and_never_more_than_there_are(
    wanted: int | None, got: int
) -> None:
    long = Cycle(work_days=7, off_days=7, first_work_day=MONDAY)
    assert len(placement(long, work_minutes=60, off_minutes=60, wanted=wanted).days) == got
    assert got <= MOST_DAYS
    # He asks for six and has four days with time: four.
    assert len(placement(FOUR_AND_FOUR, work_minutes=0, off_minutes=90, wanted=6).days) == 4


def test_the_same_cycle_is_placed_the_same_way_every_time() -> None:
    first = placement(A_WEEK, work_minutes=60, off_minutes=90)
    assert all(placement(A_WEEK, work_minutes=60, off_minutes=90) == first for _ in range(5))
    huge = Cycle(work_days=14, off_days=14, first_work_day=MONDAY)
    spread = placement(huge, work_minutes=60, off_minutes=60, wanted=6)
    assert len(set(spread.days)) == 6
    assert list(spread.days) == sorted(spread.days)


def test_days_running_are_counted_round_the_cycle() -> None:
    assert longest_run((), 8) == 0
    assert longest_run((3,), 8) == 1
    assert longest_run((0, 2, 4, 6), 8) == 1
    assert longest_run((4, 5, 6, 7), 8) == 4
    # The last day of a cycle and the first of the next are days running.
    assert longest_run((6, 7, 0, 1, 3), 8) == 4
    # With every day in use there is no end to it: it is told as the whole cycle.
    assert longest_run(range(8), 8) == 8
    assert longest_run((0, 1), 2) == 2


def test_no_plan_is_made_while_something_of_him_is_missing() -> None:
    assert cycle_plan(Profile()) is None
    assert lacks(Profile()) == missing(Profile())
    for gap in ("goal", "experience", "cycle", "off_day_minutes"):
        assert cycle_plan(HIM.model_copy(update={gap: None})) is None
    assert cycle_plan(HIM.model_copy(update={"limitations_known": False})) is None
    assert lacks(HIM) == ()
    assert day_in_cycle(Profile(), MONDAY) is None


def test_four_days_off_running_are_four_days_of_the_whole_body_and_that_is_said() -> None:
    plan = cycle_plan(HIM)
    assert plan is not None
    assert plan.chosen_for_him
    assert plan.strength.split is Split.FULL_BODY
    assert kinds(HIM) == [Kind.FULL] * 4
    assert all(session.minutes <= 90 for session in plan.strength.sessions)
    assert [note.kind for note in plan.strength.notes].count(NoteKind.BACK_TO_BACK) == 1
    # The session of a day is found by where that day falls in his cycle.
    assert [plan.session_at(day) for day in range(4)] == [None] * 4
    assert plan.session_at(4) is plan.strength.sessions[0]
    assert day_in_cycle(HIM, MONDAY + timedelta(days=4)) == 4
    assert day_in_cycle(HIM, MONDAY + timedelta(days=8)) == 0
    assert day_in_cycle(HIM, MONDAY - timedelta(days=1)) == 7


def test_the_routine_he_asks_for_and_the_days_he_asks_for_are_what_he_gets() -> None:
    asked = HIM.model_copy(update={"routine": Routine.UPPER_LOWER})
    plan = cycle_plan(asked)
    assert plan is not None
    assert not plan.chosen_for_him
    assert kinds(asked) == [Kind.UPPER, Kind.LOWER, Kind.UPPER, Kind.LOWER]
    # The muscle group he asks to bring up reaches the plan too.
    more = cycle_plan(HIM.model_copy(update={"focus": (Muscle.CHEST,)}))
    usual = cycle_plan(HIM)
    assert more is not None
    assert usual is not None
    assert more.strength.weekly_sets[Muscle.CHEST] > usual.strength.weekly_sets[Muscle.CHEST]
    assert kinds(
        HIM.model_copy(update={"training_days": 3, "routine": Routine.PUSH_PULL_LEGS})
    ) == [
        Kind.PUSH,
        Kind.PULL,
        Kind.LEGS,
    ]
    assert len(kinds(HIM.model_copy(update={"training_days": 2}))) == 2


def test_no_day_with_time_is_a_plan_with_no_session_and_never_an_error() -> None:
    plan = cycle_plan(HIM.model_copy(update={"off_day_minutes": 10}))
    assert plan is not None
    assert plan.strength.sessions == ()
    assert plan.session_at(4) is None


def test_what_changes_in_his_life_changes_the_plan_with_nothing_set_up_again() -> None:
    before = cycle_plan(HIM)
    assert before is not None
    sore = HIM.model_copy(update={"limitations": (Limitation(area=Area.SHOULDER),)})
    after = cycle_plan(sore)
    assert after is not None
    was = {slot.exercise.id for session in before.strength.sessions for slot in session.slots}
    now = [slot.exercise for session in after.strength.sessions for slot in session.slots]
    assert was != {one.id for one in now}
    assert all(Area.SHOULDER not in one.avoid for one in now)
    less = cycle_plan(HIM.model_copy(update={"off_day_minutes": 40}))
    assert less is not None
    assert all(session.minutes <= 40 for session in less.strength.sessions)
    at_home = cycle_plan(HIM.model_copy(update={"equipment": (Equipment.DUMBBELLS,)}))
    assert at_home is not None
    used = [slot.exercise for session in at_home.strength.sessions for slot in session.slots]
    assert used
    assert all(set(one.needs) <= {Equipment.DUMBBELLS} for one in used)


def test_from_four_and_four_to_monday_to_friday_is_one_sentence_and_one_yes() -> None:
    """The case he asked about: another job, eight hours from Monday to Friday."""
    assert days(HIM) == (4, 5, 6, 7)
    # "Ahora trabajo de lunes a viernes, entre semana puedo 60 minutos": shifts of five
    # and two, the Monday they start, and the minutes of a day of work.
    monday = MONDAY + timedelta(days=14)
    told = ProfilePatch(
        shifts=Shifts(work_days=5, off_days=2), first_work_day=monday, work_day_minutes=60
    )
    result = change(HIM, told)
    # The minutes are taken at once. His shifts replace what he said, so they wait.
    assert [one.topic for one in result.took] == [Topic.WORK_MINUTES]
    assert result.now.cycle == FOUR_AND_FOUR
    assert result.asks == ProfilePatch(cycle=Cycle(work_days=5, off_days=2, first_work_day=monday))
    assert [one.topic for one in result.asking] == [Topic.CYCLE]
    # Until his yes the plan is still one for the shifts he has, eight days long.
    still = cycle_plan(result.now)
    assert still is not None
    assert still.placement.length == 8
    assert result.asks is not None
    new = confirmed(result.now, result.asks)
    assert new.cycle == Cycle(work_days=5, off_days=2, first_work_day=monday)
    assert new.shifts is None
    # Everything else he said is as it was.
    assert (new.goal, new.experience, new.equipment) == (HIM.goal, HIM.experience, HIM.equipment)
    assert (new.work_day_minutes, new.off_day_minutes) == (60, 90)
    plan = cycle_plan(new)
    assert plan is not None
    # A week now: Tuesday, Thursday, Saturday and Sunday.
    assert plan.placement.length == 7
    assert plan.placement.days == (1, 3, 5, 6)
    assert plan.placement.minutes == (60, 60, 90, 90)
    assert kinds(new) == [Kind.FULL] * 4
    assert [
        session.minutes <= had
        for session, had in zip(plan.strength.sessions, plan.placement.minutes, strict=True)
    ] == [True] * 4
    # And the day of the week is found from the Monday it is counted from.
    assert day_in_cycle(new, monday) == 0
    assert day_in_cycle(new, monday + timedelta(days=5)) == 5
    assert plan.session_at(day_in_cycle(new, monday) or 0) is None
    assert plan.session_at(1) is plan.strength.sessions[0]
