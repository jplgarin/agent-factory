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
    Profile,
    ProfilePatch,
    Side,
)
from core.trainer.profile import (
    ASKED_IN_ORDER,
    Said,
    Topic,
    asked_about,
    change,
    confirmed,
    missing,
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
