"""The one rule that decides what a message may change of what the trainer knows
(docs/TRAINER.md): what is new or more careful is taken, what replaces something he said
or takes a limit away waits for his yes."""

from datetime import date

from core.trainer.cycle import DayKind, day_of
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
    Side,
    Tight,
)
from core.trainer.profile import (
    ASKED_IN_ORDER,
    OWN_DAY_TOPICS,
    Said,
    Topic,
    asked_about,
    awaits_a_day,
    change,
    confirmed,
    missing,
    to_ask,
    turned_down,
)

KNEE = Limitation(area=Area.KNEE, side=Side.LEFT)
SHOULDER = Limitation(area=Area.SHOULDER)
FOUR_ON_FOUR_OFF = Cycle(work_days=4, off_days=4, first_work_day=date(2026, 1, 5))
FULL = Profile(
    goal=Goal.BUILD_MUSCLE,
    experience=Experience.INTERMEDIATE,
    equipment=(Equipment.DUMBBELLS, Equipment.BENCH),
    work_day_minutes=20,
    off_day_minutes=60,
    limitations=(KNEE,),
    limitations_known=True,
    cycle=FOUR_ON_FOUR_OFF,
)


def test_what_was_not_known_is_taken_at_once() -> None:
    told = ProfilePatch(
        goal=Goal.LOSE_FAT,
        experience=Experience.BEGINNER,
        equipment_add=(Equipment.BANDS, Equipment.BANDS),
        work_day_minutes=0,
        off_day_minutes=45,
        cycle=FOUR_ON_FOUR_OFF,
        height_cm=180,
    )
    result = change(Profile(), told)
    assert result.asks is None
    assert result.asking == ()
    assert result.now == Profile(
        goal=Goal.LOSE_FAT,
        experience=Experience.BEGINNER,
        equipment=(Equipment.BANDS,),
        work_day_minutes=0,
        off_day_minutes=45,
        cycle=FOUR_ON_FOUR_OFF,
        height_cm=180,
    )
    assert [one.topic for one in result.took] == [
        Topic.GOAL,
        Topic.EXPERIENCE,
        Topic.CYCLE,
        Topic.WORK_MINUTES,
        Topic.OFF_MINUTES,
        Topic.HEIGHT,
        Topic.EQUIPMENT,
    ]


def test_a_part_that_hurts_is_taken_at_once_and_once() -> None:
    result = change(FULL, ProfilePatch(limitations_add=(SHOULDER, KNEE, SHOULDER)))
    assert result.asks is None
    assert result.now.limitations == (KNEE, SHOULDER)
    assert result.took == (Said(Topic.LIMITATION, SHOULDER),)


def test_taking_a_limit_away_waits_for_his_yes() -> None:
    result = change(FULL, ProfilePatch(limitations_remove=(KNEE, SHOULDER)))
    # Nothing changed yet, and only the limit he has is asked about.
    assert result.now == FULL
    assert result.took == ()
    assert result.asks == ProfilePatch(limitations_remove=(KNEE,))
    assert result.asking == (Said(Topic.LIMITATION, KNEE, removed=True),)
    done = confirmed(FULL, ProfilePatch(limitations_remove=(KNEE,)))
    assert done.limitations == ()
    assert done.limitations_known


def test_saying_that_nothing_hurts_cannot_quietly_clear_what_he_said_hurt() -> None:
    result = change(FULL, ProfilePatch(no_limitations=True))
    assert result.now == FULL
    assert result.asks == ProfilePatch(limitations_remove=(KNEE,))
    # With nothing on record it is an answer, and it is taken.
    fresh = change(Profile(), ProfilePatch(no_limitations=True))
    assert fresh.now.limitations_known
    assert fresh.now.limitations == ()
    assert fresh.took == (Said(Topic.NO_LIMITATIONS, True),)
    # A message that says both names a part that hurts: that is what is believed.
    both = change(Profile(), ProfilePatch(no_limitations=True, limitations_add=(KNEE,)))
    assert both.now.limitations == (KNEE,)
    assert both.asks is None


def test_replacing_what_he_said_before_waits_for_his_yes() -> None:
    other = Cycle(work_days=5, off_days=2, first_work_day=date(2026, 1, 5))
    told = ProfilePatch(goal=Goal.STRENGTH, experience=Experience.ADVANCED, cycle=other)
    result = change(FULL, told)
    assert result.now == FULL
    assert result.took == ()
    assert result.asks == told
    assert result.asking == asked_about(told)
    assert [one.topic for one in result.asking] == [Topic.GOAL, Topic.EXPERIENCE, Topic.CYCLE]
    done = confirmed(FULL, told)
    assert (done.goal, done.experience, done.cycle) == (Goal.STRENGTH, Experience.ADVANCED, other)
    # The rest of what is known stays as it was.
    assert done.limitations == FULL.limitations
    assert done.equipment == FULL.equipment


def test_one_message_can_hold_what_is_taken_and_what_waits() -> None:
    told = ProfilePatch(goal=Goal.FITNESS, limitations_add=(SHOULDER,), work_day_minutes=30)
    result = change(FULL, told)
    assert result.now.limitations == (KNEE, SHOULDER)
    assert result.now.work_day_minutes == 30
    assert result.now.goal is Goal.BUILD_MUSCLE
    assert result.asks == ProfilePatch(goal=Goal.FITNESS)


def test_saying_again_what_is_known_changes_nothing() -> None:
    again = ProfilePatch(
        goal=FULL.goal,
        equipment_add=(Equipment.BENCH,),
        equipment_remove=(Equipment.RACK,),
        limitations_add=(KNEE,),
        work_day_minutes=20,
    )
    result = change(FULL, again)
    assert result.nothing
    assert result.now == FULL
    assert change(FULL, ProfilePatch()).nothing


def test_equipment_he_no_longer_has_is_taken_away_at_once() -> None:
    result = change(FULL, ProfilePatch(equipment_remove=(Equipment.BENCH,)))
    assert result.now.equipment == (Equipment.DUMBBELLS,)
    assert result.took == (Said(Topic.EQUIPMENT, Equipment.BENCH, removed=True),)
    # Named as had and as not had in one message: it is believed that he has it.
    both = ProfilePatch(equipment_add=(Equipment.BENCH,), equipment_remove=(Equipment.BENCH,))
    assert change(FULL, both).nothing


def test_what_is_still_to_be_told_is_asked_in_one_order() -> None:
    assert missing(Profile()) == ASKED_IN_ORDER
    assert missing(FULL) == ()
    half = Profile(goal=Goal.FITNESS, work_day_minutes=20)
    # Both figures are one question, and it stays open until both are known.
    assert missing(half) == (
        Topic.EXPERIENCE,
        Topic.EQUIPMENT,
        Topic.WORK_MINUTES,
        Topic.LIMITATION,
        Topic.CYCLE,
    )


def test_a_day_has_its_place_in_a_cycle_of_work_and_days_off() -> None:
    first = FOUR_ON_FOUR_OFF.first_work_day
    places = [day_of(FOUR_ON_FOUR_OFF, date.fromordinal(first.toordinal() + n)) for n in range(9)]
    assert [(place.kind, place.day) for place in places] == [
        (DayKind.WORK, 1),
        (DayKind.WORK, 2),
        (DayKind.WORK, 3),
        (DayKind.WORK, 4),
        (DayKind.OFF, 1),
        (DayKind.OFF, 2),
        (DayKind.OFF, 3),
        (DayKind.OFF, 4),
        (DayKind.WORK, 1),
    ]
    assert {place.of for place in places} == {4}
    # A day before the one he gave has its place too, and a year on the count still holds.
    before = day_of(FOUR_ON_FOUR_OFF, date.fromordinal(first.toordinal() - 1))
    assert (before.kind, before.day) == (DayKind.OFF, 4)
    later = day_of(FOUR_ON_FOUR_OFF, date.fromordinal(first.toordinal() + 8 * 46 + 5))
    assert (later.kind, later.day) == (DayKind.OFF, 2)
    week = Cycle(work_days=5, off_days=2, first_work_day=date(2026, 1, 5))
    assert day_of(week, date(2026, 12, 26)).kind is DayKind.OFF  # a Saturday


def test_shifts_and_the_day_they_start_may_come_in_one_message_or_in_two() -> None:
    shifts = Shifts(work_days=4, off_days=4)
    start = date(2026, 12, 28)
    made = Cycle(work_days=4, off_days=4, first_work_day=start)
    at_once = change(Profile(), ProfilePatch(shifts=shifts, first_work_day=start))
    assert at_once.now.cycle == made
    assert at_once.now.shifts is None
    assert [one.topic for one in at_once.took] == [Topic.CYCLE]
    # In two: the shifts are kept and wait for their day, and nothing is counted yet.
    first = change(Profile(), ProfilePatch(shifts=shifts))
    assert first.took == (Said(Topic.SHIFTS, shifts),)
    assert (first.now.shifts, first.now.cycle) == (shifts, None)
    assert awaits_a_day(first.now)
    assert Topic.CYCLE in missing(first.now)
    second = change(first.now, ProfilePatch(first_work_day=start))
    assert second.took == (Said(Topic.CYCLE, made),)
    assert (second.now.shifts, second.now.cycle) == (None, made)
    assert not awaits_a_day(second.now)
    # A day with no shifts to count from says nothing.
    assert change(Profile(), ProfilePatch(first_work_day=start)).nothing
    assert change(first.now, ProfilePatch(shifts=shifts)).nothing


def test_other_shifts_are_never_counted_from_the_day_the_old_ones_were() -> None:
    week = Shifts(work_days=5, off_days=2)
    told = change(FULL, ProfilePatch(shifts=week))
    # They are kept beside the cycle he has, which holds until they have their day.
    assert told.took == (Said(Topic.SHIFTS, week),)
    assert told.asks is None
    assert (told.now.cycle, told.now.shifts) == (FOUR_ON_FOUR_OFF, week)
    assert missing(told.now) == ()
    assert to_ask(told.now) == (Topic.CYCLE,)
    assert to_ask(FULL) == ()
    monday = date(2026, 12, 28)
    dated = change(told.now, ProfilePatch(first_work_day=monday))
    new = Cycle(work_days=5, off_days=2, first_work_day=monday)
    # The day makes them a cycle, and a cycle that replaces his waits for his yes.
    assert dated.took == ()
    assert dated.asks is not None
    assert dated.asks == ProfilePatch(cycle=new)
    done = confirmed(dated.now, dated.asks)
    assert (done.cycle, done.shifts) == (new, None)
    # His no leaves the cycle he had, and the shifts that waited go with it.
    left = turned_down(dated.now, dated.asks)
    assert (left.cycle, left.shifts) == (FOUR_ON_FOUR_OFF, None)
    assert turned_down(FULL, ProfilePatch(goal=Goal.STRENGTH)) == FULL


def test_the_cycle_he_has_said_another_way_is_nothing_new() -> None:
    same = Shifts(work_days=4, off_days=4)
    later = date.fromordinal(FOUR_ON_FOUR_OFF.first_work_day.toordinal() + 16)
    # The same shifts, counted from another first day of the same cycle.
    assert change(FULL, ProfilePatch(shifts=same, first_work_day=later)).nothing
    assert change(FULL, ProfilePatch(first_work_day=later)).nothing
    assert change(FULL, ProfilePatch(shifts=same)).nothing
    # One day off that count is another cycle, and it waits for his yes.
    shifted = date.fromordinal(later.toordinal() + 1)
    moved = change(FULL, ProfilePatch(first_work_day=shifted))
    assert moved.asks == ProfilePatch(cycle=Cycle(work_days=4, off_days=4, first_work_day=shifted))
    # Saying the shifts he has drops any others that waited for a day.
    waiting = FULL.model_copy(update={"shifts": Shifts(work_days=5, off_days=2)})
    back = change(waiting, ProfilePatch(shifts=same))
    assert back.now.shifts is None
    assert back.now.cycle == FOUR_ON_FOUR_OFF


def test_how_he_likes_to_train_is_taken_at_once_every_time() -> None:
    first = change(FULL, ProfilePatch(training_days=3, routine=Routine.PUSH_PULL_LEGS))
    assert first.asks is None
    assert first.took == (
        Said(Topic.TRAINING_DAYS, 3),
        Said(Topic.ROUTINE, Routine.PUSH_PULL_LEGS),
    )
    again = change(first.now, ProfilePatch(training_days=4, routine=Routine.FULL_BODY))
    assert again.asks is None
    assert (again.now.training_days, again.now.routine) == (4, Routine.FULL_BODY)
    assert change(again.now, ProfilePatch(training_days=4, routine=Routine.FULL_BODY)).nothing


def test_a_muscle_group_to_bring_up_is_taken_at_once_and_two_at_most_are_kept() -> None:
    first = change(FULL, ProfilePatch(focus_add=(Muscle.CHEST,)))
    assert first.asks is None
    assert first.took == (Said(Topic.FOCUS, Muscle.CHEST),)
    assert first.now.focus == (Muscle.CHEST,)
    assert change(first.now, ProfilePatch(focus_add=(Muscle.CHEST,))).nothing
    second = change(first.now, ProfilePatch(focus_add=(Muscle.GLUTES,)))
    assert second.now.focus == (Muscle.CHEST, Muscle.GLUTES)
    # A third takes the place of the one he asked for longest ago, and that is said.
    third = change(second.now, ProfilePatch(focus_add=(Muscle.BACK,)))
    assert third.now.focus == (Muscle.GLUTES, Muscle.BACK)
    assert third.took == (
        Said(Topic.FOCUS, Muscle.BACK),
        Said(Topic.FOCUS, Muscle.CHEST, removed=True),
    )
    # Taking one away is taken at once too: it lifts no limit.
    done = change(third.now, ProfilePatch(focus_remove=(Muscle.GLUTES, Muscle.CALVES)))
    assert done.asks is None
    assert done.now.focus == (Muscle.BACK,)
    assert done.took == (Said(Topic.FOCUS, Muscle.GLUTES, removed=True),)
    # Asked for and taken away in one message, it is asked for.
    both = ProfilePatch(focus_add=(Muscle.CORE,), focus_remove=(Muscle.CORE,))
    assert change(FULL, both).now.focus == (Muscle.CORE,)


def test_a_tight_muscle_is_taken_at_once_and_three_at_most_are_kept() -> None:
    first = change(FULL, ProfilePatch(tight_add=(Tight.HAMSTRINGS, Tight.CALVES)))
    assert first.asks is None
    assert first.took == (Said(Topic.TIGHT, Tight.HAMSTRINGS), Said(Topic.TIGHT, Tight.CALVES))
    assert first.now.tight == (Tight.HAMSTRINGS, Tight.CALVES)
    assert change(first.now, ProfilePatch(tight_add=(Tight.CALVES,))).nothing
    third = change(first.now, ProfilePatch(tight_add=(Tight.CHEST,)))
    assert third.now.tight == (Tight.HAMSTRINGS, Tight.CALVES, Tight.CHEST)
    # One more takes the place of the one he named longest ago, and that is said.
    fourth = change(third.now, ProfilePatch(tight_add=(Tight.LATS,)))
    assert fourth.now.tight == (Tight.CALVES, Tight.CHEST, Tight.LATS)
    assert fourth.took == (
        Said(Topic.TIGHT, Tight.LATS),
        Said(Topic.TIGHT, Tight.HAMSTRINGS, removed=True),
    )
    # One that is no longer tight goes at once: stretching less takes no limit away.
    done = change(fourth.now, ProfilePatch(tight_remove=(Tight.CHEST, Tight.GLUTES)))
    assert done.asks is None
    assert done.now.tight == (Tight.CALVES, Tight.LATS)
    assert done.took == (Said(Topic.TIGHT, Tight.CHEST, removed=True),)
    # It has nothing to do with the muscle groups he wants brought up.
    assert done.now.focus == FULL.focus


def test_the_aerobic_work_he_does_now_is_taken_at_once_every_time() -> None:
    first = change(FULL, ProfilePatch(aerobic_week_minutes=0))
    assert first.asks is None
    assert first.took == (Said(Topic.AEROBIC, 0),)
    assert first.now.aerobic_week_minutes == 0
    assert change(first.now, ProfilePatch(aerobic_week_minutes=0)).nothing
    more = change(first.now, ProfilePatch(aerobic_week_minutes=120))
    assert more.asks is None
    assert more.now.aerobic_week_minutes == 120
    # How much of it he wants in a session is how he likes to train: at once as well,
    # up or down, and none is an answer.
    wants = change(more.now, ProfilePatch(aerobic_session_minutes=45))
    assert wants.asks is None
    assert wants.took == (Said(Topic.AEROBIC_SESSION, 45),)
    assert wants.now.aerobic_week_minutes == 120
    none = change(wants.now, ProfilePatch(aerobic_session_minutes=0))
    assert none.asks is None
    assert none.now.aerobic_session_minutes == 0
    # None of them is something the plan waits for: it is made without them.
    assert missing(FULL) == missing(more.now) == missing(none.now) == ()
    assert Topic.AEROBIC not in ASKED_IN_ORDER
    assert Topic.AEROBIC_SESSION not in ASKED_IN_ORDER
    assert Topic.TIGHT not in ASKED_IN_ORDER


def test_what_he_can_do_on_days_with_no_lifting_is_taken_at_once_every_time() -> None:
    first = change(FULL, ProfilePatch(aerobic_work_day_minutes=30, aerobic_days=2))
    assert first.asks is None
    assert first.took == (Said(Topic.AEROBIC_WORK_DAY, 30), Said(Topic.AEROBIC_DAYS, 2))
    # They are minutes of their own: the time he has for a session is as it was.
    assert first.now.work_day_minutes == FULL.work_day_minutes
    assert first.now.off_day_minutes == FULL.off_day_minutes
    assert first.now.aerobic_off_day_minutes is None
    both = change(first.now, ProfilePatch(aerobic_work_day_minutes=0, aerobic_off_day_minutes=45))
    assert both.asks is None
    assert both.took == (Said(Topic.AEROBIC_WORK_DAY, 0), Said(Topic.AEROBIC_OFF_DAY, 45))
    assert both.now.aerobic_days == 2
    assert change(both.now, ProfilePatch(aerobic_off_day_minutes=45)).nothing
    # A plan is made without them, and they are never asked for.
    assert missing(both.now) == ()
    assert not set(OWN_DAY_TOPICS) & set(ASKED_IN_ORDER)
