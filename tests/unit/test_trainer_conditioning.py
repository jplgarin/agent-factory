"""What he does besides lifting: aerobic work and stretching after it, in the minutes
kept for them, and aerobic work on days of its own. The stretching rises with the cycles
he trains in and the aerobic work after the ones he did it in, and neither goes past the
time he has (docs/TRAINER.md)."""

from collections.abc import Iterator
from datetime import date, timedelta
from itertools import combinations

import pytest

from core.trainer.conditioning import (
    MODERATE,
    SHARE,
    SHORTEST_BLOCK_MIN,
    SIDES,
    STRETCH_SHARE,
    Conditioning,
    Follows,
    OwnDay,
    Stretch,
    Way,
    Wishes,
    conditioning,
    held_to,
    kept,
    lifting,
    most,
    own_days,
    ways,
    wishes,
)
from core.trainer.log import MAX_BOUT_MIN, Bout
from core.trainer.models import (
    DAYS_IN_A_WEEK,
    MAX_MINUTES,
    MAX_TIGHT,
    Area,
    Cycle,
    Equipment,
    Experience,
    Goal,
    Profile,
    Tight,
)
from core.trainer.planning import (
    NO_PAST,
    CyclePlan,
    Past,
    cycle_plan,
    cycles_of,
    own_day_minutes,
    plan_of,
)
from core.trainer.progression import (
    CARDIO_AIM_MIN,
    CARDIO_FROM_NOTHING_MIN,
    STRETCH_HOLD_S,
    STRETCH_SESSION_MAX_MIN,
    STRETCH_WEEK_MAX_MIN,
    cardio_minutes,
    kept_up,
)
from core.trainer.schedule import SHORTEST_SESSION_MIN, longest_run

MONDAY = date(2026, 12, 28)
# Somebody who works four days and has four off, and trains on the days off.
HIM = Profile(
    goal=Goal.BUILD_MUSCLE,
    experience=Experience.INTERMEDIATE,
    equipment=(Equipment.GYM,),
    work_day_minutes=0,
    off_day_minutes=90,
    limitations_known=True,
    cycle=Cycle(work_days=4, off_days=4, first_work_day=MONDAY),
)
FOUR_OF_90 = (90, 90, 90, 90)
TWO_TIGHT = (Tight.HAMSTRINGS, Tight.HIP_FLEXORS)


def following(
    minutes: tuple[int, ...],
    *,
    cycle_days: int,
    now_a_week: int | None,
    tight: tuple[Tight, ...] = (),
    aerobic: int | None = None,
    cycles_done: int = 0,
) -> Conditioning:
    """What follows the lifting in sessions of so many minutes, each with the room that
    is kept of them, before any lifting is planned."""
    asked = wishes(
        aerobic=aerobic,
        tight=tight,
        sessions=len(minutes),
        cycle_days=cycle_days,
        cycles_done=cycles_done,
    )
    return conditioning(
        [most(one, asked, turn=turn) for turn, one in enumerate(minutes)],
        cycle_days=cycle_days,
        now_a_week=now_a_week,
        asked=asked,
        did=all_of_it(cycles_done),
    )


def all_of_it(cycles: int) -> tuple[int, ...]:
    """The aerobic minutes of so many cycles in which he did all there was, and more."""
    return (MAX_BOUT_MIN,) * cycles


def grown(profile: Profile, cycles: int = 0) -> CyclePlan | None:
    """His plan after so many cycles in which he did all there was in it."""
    return cycle_plan(profile, cycles_done=cycles, aerobic_done=all_of_it(cycles))


def of_him(cycles_done: int = 0, **changed: object) -> tuple[list[int], list[Follows]]:
    """The minutes of lifting and what follows it, a session at a time."""
    plan = grown(HIM.model_copy(update=changed), cycles_done)
    assert plan is not None
    return [one.minutes for one in plan.strength.sessions], list(plan.conditioning.sessions)


def test_a_quarter_of_a_session_is_kept_and_a_short_one_is_all_lifting() -> None:
    assert (kept(90), lifting(90)) == (22, 68)
    assert (kept(75), lifting(75)) == (18, 57)
    for minutes in range(MAX_MINUTES + 1):
        assert kept(minutes) + lifting(minutes) == minutes
        assert kept(minutes) in (0, minutes // SHARE)
        # The lifting is never left with less than a session needs.
        if minutes >= SHORTEST_SESSION_MIN:
            assert lifting(minutes) >= SHORTEST_SESSION_MIN
        # And whatever is kept is enough for a block of aerobic work.
        assert kept(minutes) == 0 or kept(minutes) >= SHORTEST_BLOCK_MIN
    assert kept(26) == 6
    assert kept(25) == 0


def test_aerobic_work_starts_low_and_rises_with_the_cycles_he_does_it_in() -> None:
    first = following(FOUR_OF_90, cycle_days=8, now_a_week=None)
    # Rule `cardio_progression`: somebody who has not said starts as from nothing.
    assert first.start_assumed
    assert first.asked_week == CARDIO_FROM_NOTHING_MIN
    assert [one.aerobic_min for one in first.sessions] == [11] * 4
    assert first.held_week == 38
    assert not first.full
    weeks = [
        following(FOUR_OF_90, cycle_days=8, now_a_week=None, cycles_done=done).held_week
        for done in range(20)
    ]
    assert weeks == sorted(weeks)
    assert weeks[0] < weeks[-1]
    # It is never asked for more than the rule gives this far into the plan.
    for done, held in enumerate(weeks):
        assert held <= cardio_minutes(0, done)


def test_only_a_cycle_in_which_he_did_most_of_it_makes_it_rise() -> None:
    """Rule `aerobic_cycles`."""

    def after(*did: int, now_a_week: int = 100) -> Conditioning:
        return conditioning([most(90, Wishes())] * 4, cycle_days=7, now_a_week=now_a_week, did=did)

    first = after()
    assert (first.asked_week, first.a_cycle, first.risen) == (100, 88, 0)
    roomy = conditioning([most(200, Wishes())] * 4, cycle_days=7, now_a_week=100)
    assert roomy.a_cycle == 100
    # Three quarters of the minutes the plan had is enough, on whichever days. One less
    # is not, and neither is having lifted: that is not asked about here at all.
    assert after(66).risen == 1
    assert after(65).risen == 0
    assert after(MAX_BOUT_MIN).risen == 1
    assert kept_up(75, 100)
    assert not kept_up(74, 100)
    assert not kept_up(30, 0)
    # After a cycle that does not count the minutes stay, and never go down for it.
    for missed in ((), (0,), (20,), (0, 0, 0)):
        assert after(*missed) == first
        assert after(MAX_BOUT_MIN, *missed).asked_week == after(MAX_BOUT_MIN).asked_week
    # Each cycle is set against what the plan had in it by then. So somebody who does the
    # same forty minutes every time stops rising once they are less than three quarters.
    wide = [most(200, Wishes())] * 5
    weeks = [
        conditioning(wide, cycle_days=7, now_a_week=40, did=(40,) * cycles).a_cycle
        for cycles in range(12)
    ]
    assert weeks == [40, 40, 45, 50, *[55] * 8]
    assert kept_up(40, 50)
    assert not kept_up(40, 55)


def test_he_rises_as_the_rule_says_when_he_does_only_what_the_plan_shows() -> None:
    """Whole minutes, blocks of five at least and days with no room take a little from
    what the rule asks for. Doing all the plan shows has to count all the same, or he
    would stand still for ever through no fault of his."""
    shapes = (
        (FOUR_OF_90, 8),
        ((90,) * 6, 7),
        ((30, 30, 90, 90), 7),
        ((45,) * 5, 7),
        ((60, 120), 2),
        ((90,), 7),
    )
    for minutes, cycle_days in shapes:
        rooms = [most(one, Wishes()) for one in minutes]
        did: tuple[int, ...] = ()
        plan = conditioning(rooms, cycle_days=cycle_days, now_a_week=None)
        for done in range(1, 25):
            did = (*did, plan.a_cycle)
            plan = conditioning(rooms, cycle_days=cycle_days, now_a_week=None, did=did)
            assert plan.risen == done, (minutes, cycle_days, done)
        assert plan.full or plan.asked_week == CARDIO_AIM_MIN


def test_his_plan_rises_with_what_he_did_and_each_kind_of_work_with_its_own() -> None:
    """The sets rise with the cycles he lifted in and the aerobic work with the ones he
    did it in: neither is earned by the other."""
    today = MONDAY + timedelta(days=8 * 6)
    days_off = [MONDAY + timedelta(days=8 * n + day) for n in range(6) for day in (4, 5, 6)]
    lifted = Past(trained=tuple(days_off))
    ran = Past(bouts=tuple(Bout(day=day, minutes=60) for day in days_off))
    start = cycle_plan(HIM)
    assert start is not None
    assert plan_of(HIM, NO_PAST, today) == start
    assert (cycles_of(HIM, lifted, today), cycles_of(HIM, ran, today)) == (6, 0)
    stronger, fitter = plan_of(HIM, lifted, today), plan_of(HIM, ran, today)
    assert stronger == cycle_plan(HIM, cycles_done=6)
    assert fitter == cycle_plan(HIM, aerobic_done=(180,) * 6)
    assert stronger is not None
    assert fitter is not None
    assert stronger.strength.aim > start.strength.aim == fitter.strength.aim
    assert fitter.conditioning.a_cycle > start.conditioning.a_cycle
    assert stronger.conditioning.a_cycle == start.conditioning.a_cycle
    assert (stronger.conditioning.risen, fitter.conditioning.risen) == (0, 6)
    # Without his shifts, or with something else missing, there is no plan to rise.
    for lacking in (HIM.model_copy(update={"cycle": None}), HIM.model_copy(update={"goal": None})):
        assert plan_of(lacking, ran, today) is None
        assert cycles_of(lacking, lifted, today) == 0


def test_what_he_does_now_is_where_it_starts() -> None:
    none = following(FOUR_OF_90, cycle_days=8, now_a_week=0)
    # Zero is an answer: the same start, and nothing is assumed any more.
    assert not none.start_assumed
    assert none.sessions == following(FOUR_OF_90, cycle_days=8, now_a_week=None).sessions
    some = following(FOUR_OF_90, cycle_days=8, now_a_week=60)
    assert some.asked_week == 60
    assert [one.aerobic_min for one in some.sessions] == [17] * 4


def test_his_sessions_hold_only_so_much_and_that_is_counted() -> None:
    late = following(FOUR_OF_90, cycle_days=8, now_a_week=None, cycles_done=30)
    assert late.asked_week == CARDIO_AIM_MIN
    assert [one.aerobic_min for one in late.sessions] == [kept(90)] * 4
    assert late.full
    # Four sessions in eight days are three and a half a week.
    assert late.held_week == kept(90) * 4 * 7 // 8 == 77
    assert late.held_week < CARDIO_AIM_MIN
    # With a week of long sessions the aim fits, and then nothing is said to be full.
    long = following((120,) * 6, cycle_days=7, now_a_week=None, cycles_done=30)
    assert long.held_week == CARDIO_AIM_MIN
    assert not long.full


def test_a_short_session_gives_what_it_cannot_hold_to_the_longer_ones() -> None:
    mixed = following((30, 30, 90, 90), cycle_days=7, now_a_week=100)
    blocks = [one.aerobic_min for one in mixed.sessions]
    assert blocks[:2] == [kept(30)] * 2
    assert blocks[2] == blocks[3] > kept(30)
    assert sum(blocks) <= 100
    # A session too short to keep anything is all lifting.
    short = following((24, 24), cycle_days=7, now_a_week=100)
    assert [one.minutes for one in short.sessions] == [0, 0]
    assert short.held_week == 0


def test_only_the_muscles_he_says_are_tight_are_stretched() -> None:
    assert following(FOUR_OF_90, cycle_days=8, now_a_week=None).sessions[0].stretches == ()
    said = following(FOUR_OF_90, cycle_days=8, now_a_week=None, tight=TWO_TIGHT)
    for one in said.sessions:
        assert one.stretches == (Stretch(Tight.HAMSTRINGS, 1), Stretch(Tight.HIP_FLEXORS, 1))
        assert one.stretch_min == 2 * SIDES * STRETCH_HOLD_S // 60 == 2
        assert one.minutes == one.aerobic_min + one.stretch_min


def test_stretching_rises_and_never_takes_more_than_its_share_or_its_ceiling() -> None:
    for tight in (TWO_TIGHT[:1], TWO_TIGHT, (*TWO_TIGHT, Tight.CALVES)):
        before = 0
        for done in range(12):
            got = following(
                FOUR_OF_90, cycle_days=8, now_a_week=None, tight=tight, cycles_done=done
            )
            for one in got.sessions:
                assert [each.muscle for each in one.stretches] == list(tight)
                held = one.stretches[0].holds
                assert {each.holds for each in one.stretches} == {held}
                assert held >= before
                # Rule `stretching`: no muscle more than its ceiling in a session.
                assert held * STRETCH_HOLD_S <= STRETCH_SESSION_MAX_MIN * 60
                # Rule `session_share`: never more than a quarter of what is kept.
                assert held * STRETCH_HOLD_S * SIDES * len(tight) <= kept(90) * 60 // STRETCH_SHARE
                before = held
            a_week = got.sessions[0].stretches[0].holds * STRETCH_HOLD_S * 4 * 7 / 8
            assert a_week <= STRETCH_WEEK_MAX_MIN * 60
    # The more muscles, the less room each has.
    one, three = (
        following(FOUR_OF_90, cycle_days=8, now_a_week=None, tight=tight, cycles_done=11)
        for tight in (TWO_TIGHT[:1], (*TWO_TIGHT, Tight.CALVES))
    )
    assert one.sessions[0].stretches[0].holds > three.sessions[0].stretches[0].holds


def test_stretching_comes_out_of_the_same_quarter_as_the_aerobic_work() -> None:
    plain = following(FOUR_OF_90, cycle_days=8, now_a_week=None, cycles_done=30)
    tight = following(FOUR_OF_90, cycle_days=8, now_a_week=None, tight=TWO_TIGHT, cycles_done=30)
    for with_none, with_two in zip(plain.sessions, tight.sessions, strict=True):
        assert with_two.minutes <= kept(90)
        assert with_two.aerobic_min == with_none.aerobic_min - with_two.stretch_min
    assert tight.full


def test_where_not_every_tight_muscle_fits_they_take_turns() -> None:
    three = (Tight.HAMSTRINGS, Tight.CALVES, Tight.CHEST)
    assert len(three) == MAX_TIGHT
    # Thirty minutes keep seven, and a quarter of those is one hold of one muscle.
    got = following((30, 30, 30), cycle_days=7, now_a_week=None, tight=three)
    assert [[each.muscle for each in one.stretches] for one in got.sessions] == [
        [Tight.HAMSTRINGS],
        [Tight.CALVES],
        [Tight.CHEST],
    ]
    for one in got.sessions:
        assert one.minutes <= kept(30)
        assert one.aerobic_min >= SHORTEST_BLOCK_MIN


@pytest.mark.parametrize("off", [26, 30, 45, 60, 75, 90, 120, MAX_MINUTES])
@pytest.mark.parametrize("tight", [(), TWO_TIGHT, (Tight.CHEST, Tight.LATS, Tight.GLUTES)])
def test_a_session_never_runs_past_the_minutes_he_has(off: int, tight: tuple[Tight, ...]) -> None:
    for done in (0, 3, 9, 30):
        lifted, after = of_him(done, off_day_minutes=off, tight=tight, aerobic_week_minutes=200)
        assert len(lifted) == len(after) == 4
        for minutes, follows in zip(lifted, after, strict=True):
            assert follows.minutes <= kept(off)
            assert follows.aerobic_min == 0 or follows.aerobic_min >= SHORTEST_BLOCK_MIN
            # Where the lifting cannot be cut to its share, what follows gives way. The
            # only session that runs over is one whose lifting alone does, and nothing
            # follows that.
            assert minutes + follows.minutes <= off or (minutes > off and follows.minutes == 0)


def test_the_plan_of_his_cycle_lifts_in_what_is_left_and_carries_what_follows() -> None:
    plan = cycle_plan(HIM)
    assert plan is not None
    assert all(one.minutes <= lifting(90) for one in plan.strength.sessions)
    assert len(plan.conditioning.sessions) == len(plan.placement.days) == 4
    # What follows a day is found the way its session is.
    assert plan.follows_at(0) == Follows()
    assert plan.follows_at(4) is plan.conditioning.sessions[0]
    # A tight muscle, or what he does now, is a change of plan like any other.
    assert cycle_plan(HIM.model_copy(update={"tight": TWO_TIGHT})) != plan
    assert cycle_plan(HIM.model_copy(update={"aerobic_week_minutes": 90})) != plan
    # Saying that he does none changes no session, so it is no other plan.
    assert cycle_plan(HIM.model_copy(update={"aerobic_week_minutes": 0})) == plan
    # Nor is a figure that his sessions, already full, have no room to follow.
    full = grown(HIM, 10)
    more = grown(HIM.model_copy(update={"aerobic_week_minutes": 140}), 10)
    assert full is not None
    assert more is not None
    assert full.conditioning.asked_week != more.conditioning.asked_week
    assert full == more
    # With no day to train on there is nothing to follow.
    idle = cycle_plan(HIM.model_copy(update={"off_day_minutes": 10}))
    assert idle is not None
    assert idle.conditioning.sessions == ()
    assert idle.conditioning.held_week == 0


def test_a_day_with_less_time_keeps_less_and_never_more_than_was_planned() -> None:
    plan = grown(HIM.model_copy(update={"tight": TWO_TIGHT}), 6)
    assert plan is not None
    day = plan.placement.days[0]
    usual, planned = plan.strength.sessions[0], plan.conditioning.sessions[0]
    for minutes in range(5, 90):
        session, cut = plan.cut_to(day, minutes)
        assert cut.minutes <= kept(minutes)
        assert cut.aerobic_min <= planned.aerobic_min
        assert cut.aerobic_min == 0 or cut.aerobic_min >= SHORTEST_BLOCK_MIN
        assert len(cut.stretches) <= len(planned.stretches)
        assert all(one.holds <= planned.stretches[0].holds for one in cut.stretches)
        assert session.minutes <= usual.minutes
        # It all fits the day, unless the least there is to lift is longer than the day,
        # and then nothing follows it.
        assert session.minutes + cut.minutes <= minutes or (
            session.minutes > minutes and cut == Follows()
        )
    # A day too short to keep anything is all lifting.
    assert plan.cut_to(day, 20)[1] == Follows()
    # A minute or two short takes nothing from what follows: the lifting gives it.
    session, cut = plan.cut_to(day, 88)
    assert cut == planned
    assert session.minutes <= 88 - planned.minutes


def test_where_the_lifting_cannot_be_cut_to_its_share_what_follows_gives_way() -> None:
    # Twenty-six minutes keep six, and the least there is to lift takes more than twenty.
    lifted, after = of_him(off_day_minutes=26, aerobic_week_minutes=200)
    assert all(minutes > lifting(26) for minutes in lifted)
    for minutes, follows in zip(lifted, after, strict=True):
        assert follows.minutes <= max(26 - minutes, 0) < kept(26)
        assert follows.aerobic_min == 0
    # With room for all of it, what follows has its whole share.
    lifted, after = of_him(off_day_minutes=60, aerobic_week_minutes=200)
    assert all(minutes <= lifting(60) for minutes in lifted)
    assert [follows.aerobic_min for follows in after] == [kept(60)] * 4


def test_he_can_say_how_many_aerobic_minutes_he_wants_in_a_session() -> None:
    usual = most(120, Wishes())
    assert (usual.aerobic_min, usual.minutes) == (kept(120), kept(120)) == (30, 30)
    # More than the share, fewer, or none: it is what he said.
    assert most(120, Wishes(aerobic=45)).aerobic_min == 45
    assert most(120, Wishes(aerobic=10)).aerobic_min == 10
    assert most(120, Wishes(aerobic=0)) == Follows()
    # The stretching is on top of it, and is what it would have been.
    tight = Wishes(aerobic=45, tight=TWO_TIGHT, holds=2)
    assert most(120, tight).stretches == most(120, Wishes(tight=TWO_TIGHT, holds=2)).stretches
    assert most(120, tight).minutes == 45 + 4
    # The lifting is never left with less than a session needs, whatever he asks for.
    for minutes in range(MAX_MINUTES + 1):
        for asked in (0, 5, 45, MAX_MINUTES):
            room = most(minutes, Wishes(aerobic=asked, tight=TWO_TIGHT, holds=6))
            assert room.aerobic_min <= asked
            assert room.minutes == 0 or minutes - room.minutes >= SHORTEST_SESSION_MIN
    # Fewer than a block is none.
    assert most(120, Wishes(aerobic=SHORTEST_BLOCK_MIN - 1)).aerobic_min == 0


def test_the_lifting_gives_its_minutes_up_only_as_the_aerobic_work_needs_them() -> None:
    wants = HIM.model_copy(update={"off_day_minutes": 120, "aerobic_session_minutes": 45})
    usual = HIM.model_copy(update={"off_day_minutes": 120})
    # While what he asked for still fits the share, nothing changes for the lifting.
    assert cycle_plan(wants) == cycle_plan(usual)
    assert grown(wants, 8) == grown(usual, 8)
    # Later the aerobic work passes the share. It has what he asked for, the lifting
    # has the rest, and the session still fits his minutes.
    late, share = grown(wants, 20), grown(usual, 20)
    assert late is not None
    assert share is not None
    assert [one.aerobic_min for one in share.conditioning.sessions] == [kept(120)] * 4
    assert share.conditioning.full
    for lifted, follows in zip(late.strength.sessions, late.conditioning.sessions, strict=True):
        assert kept(120) < follows.aerobic_min <= 45
        assert lifted.minutes + follows.minutes <= 120
    # It is the whole of what is recommended, so it rises no further and is not full.
    assert late.conditioning.held_week >= CARDIO_AIM_MIN - 4
    assert late.conditioning.asked_week == CARDIO_AIM_MIN
    assert not late.conditioning.full
    # Asking for none gives the lifting everything, and nothing follows it.
    none = grown(wants.model_copy(update={"aerobic_session_minutes": 0}), 20)
    assert none is not None
    assert [one.minutes for one in none.conditioning.sessions] == [0] * 4
    assert max(one.minutes for one in none.strength.sessions) > lifting(120)
    # Asking for fewer than the share is a ceiling from the first day.
    few = grown(wants.model_copy(update={"aerobic_session_minutes": 15}), 20)
    assert few is not None
    assert [one.aerobic_min for one in few.conditioning.sessions] == [15] * 4
    assert few.conditioning.full


def test_what_follows_gives_way_aerobic_work_first() -> None:
    both = Follows(aerobic_min=20, stretches=(Stretch(Tight.CALVES, 2),))
    assert both.minutes == 22
    assert held_to(both, 30) == both
    assert held_to(both, 15) == Follows(aerobic_min=13, stretches=both.stretches)
    # Under a block of aerobic work there is none, and the stretching stays.
    assert held_to(both, 6) == Follows(stretches=both.stretches)
    assert held_to(both, 1) == Follows()
    assert held_to(both, 0) == Follows()


def test_moderate_is_told_as_the_source_gives_it() -> None:
    assert MODERATE == (5, 6)


# Days of its own


def planned(cycles_done: int = 0, **changed: object) -> CyclePlan:
    plan = grown(HIM.model_copy(update=changed), cycles_done)
    assert plan is not None
    return plan


def test_a_day_with_no_lifting_is_a_day_of_rest_until_he_says_otherwise() -> None:
    for done in (0, 30):
        plan = planned(done)
        assert plan.conditioning.days == ()
        assert [plan.aerobic_at(day) for day in range(8)] == [0] * 8
    # None is an answer, and it is the same plan. So is a number of days with no minutes.
    usual = planned()
    assert planned(aerobic_work_day_minutes=0, aerobic_off_day_minutes=0) == usual
    assert planned(aerobic_days=2) == usual
    assert own_day_minutes(HIM) == (0, 0)


def test_aerobic_work_goes_first_to_the_days_he_gives_it_and_then_after_the_lifting() -> None:
    first = planned(aerobic_work_day_minutes=30)
    # The same minutes a week as with no such day: what changes is where they go.
    assert first.conditioning.asked_week == planned().conditioning.asked_week
    assert first.conditioning.days == (OwnDay(1, 22), OwnDay(2, 22))
    assert [one.aerobic_min for one in first.conditioning.sessions] == [0] * 4
    assert [first.aerobic_at(day) for day in range(8)] == [0, 22, 22, 0, 0, 0, 0, 0]
    assert first.conditioning.held_week == 44 * 7 // 8
    # Once the days are full, what they do not hold follows the lifting.
    late = planned(30, aerobic_work_day_minutes=30)
    assert late.conditioning.days == (OwnDay(1, 30), OwnDay(2, 30), OwnDay(3, 30))
    assert [one.aerobic_min for one in late.conditioning.sessions] == [20] * 4
    # Which is the whole of what is recommended, where his sessions alone held half.
    assert late.conditioning.held_week >= CARDIO_AIM_MIN - 4
    assert planned(30).conditioning.held_week == 77
    # A day that holds a session has none of its own.
    assert all(late.aerobic_at(day) == 0 for day in late.placement.days)


def test_the_days_come_into_use_one_at_a_time_and_none_is_dropped_for_another() -> None:
    before: set[int] = set()
    held = 0
    for done in range(20):
        after = planned(done, aerobic_work_day_minutes=30).conditioning
        days = {one.day for one in after.days}
        assert before <= days
        assert after.held_week >= held
        # Never more than the rule gives this far in, and never more on a day than he can.
        assert after.held_week <= cardio_minutes(0, done)
        for one in after.days:
            assert SHORTEST_SESSION_MIN <= one.aerobic_min <= 30
        before, held = days, after.held_week
    assert len(before) == 3


def test_the_days_leave_the_fewest_running_and_rest_follows_the_last_lifting() -> None:
    # Four days of lifting running, at the end of eight. Of the other four the first to
    # be used are the two that touch none of them, and the last is the day after them.
    lifts = (4, 5, 6, 7)
    found = own_days(dict.fromkeys(range(4), 30), lifts=lifts, cycle_days=8)
    assert [one.day for one in found.rooms] == [2, 1, 3]
    assert found.rest == 1
    # In a week with sessions on Tuesday, Thursday, Saturday and Sunday: Wednesday joins
    # two days of lifting into three, and any other would make four.
    week = own_days({0: 40, 2: 40, 4: 40}, lifts=(1, 3, 5, 6), cycle_days=7)
    assert [one.day for one in week.rooms] == [2, 0]
    # Where it leaves the same, the day with more time goes first.
    assert [one.day for one in own_days({1: 20, 3: 60}, lifts=(0, 2), cycle_days=8).rooms] == [3, 1]


def _shapes() -> Iterator[tuple[CyclePlan, Profile]]:
    for work, off in ((4, 4), (5, 2), (2, 1), (1, 1), (3, 5), (14, 14)):
        cycle = Cycle(work_days=work, off_days=off, first_work_day=MONDAY)
        for worked, free in ((0, 90), (60, 90), (0, 24)):
            for on_work, on_off, days in ((30, None, None), (20, 60, None), (10, 240, 3)):
                profile = HIM.model_copy(
                    update={
                        "cycle": cycle,
                        "work_day_minutes": worked,
                        "off_day_minutes": free,
                        "aerobic_work_day_minutes": on_work,
                        "aerobic_off_day_minutes": on_off,
                        "aerobic_days": days,
                        "training_days": 2 if work == 3 else None,
                    }
                )
                for done in (0, 6, 30):
                    plan = grown(profile, done)
                    assert plan is not None
                    yield plan, profile


def test_whatever_his_shifts_are_the_days_keep_the_rule() -> None:
    used = 0
    for plan, profile in _shapes():
        after, lifts, length = plan.conditioning, plan.placement.days, plan.placement.length
        days = {one.day: one.aerobic_min for one in after.days}
        used += bool(days)
        assert not set(days) & set(lifts)
        # One day in seven, and one of every cycle, has nothing on it.
        assert len(days) + len(lifts) <= max(length - max(length // DAYS_IN_A_WEEK, 1), len(lifts))
        if profile.aerobic_days is not None:
            assert len(days) <= profile.aerobic_days
        assert profile.cycle is not None
        on_work, on_off = own_day_minutes(profile)
        for day, minutes in days.items():
            can = on_work if day < profile.cycle.work_days else on_off
            # As much as a session at least, or all he can if that is less. The only day
            # there is has whatever there is for it.
            least = SHORTEST_BLOCK_MIN if len(days) == 1 else min(SHORTEST_SESSION_MIN, can)
            assert least <= minutes <= can
        # The minutes are counted once: what is held is never more than what is asked.
        total = sum(days.values()) + sum(one.aerobic_min for one in after.sessions)
        assert total <= after.asked_week * length // DAYS_IN_A_WEEK
        assert after.held_week == total * DAYS_IN_A_WEEK // length
        # And no session runs past his minutes because of them.
        for lifted, follows, has in zip(
            plan.strength.sessions, after.sessions, plan.placement.minutes, strict=True
        ):
            assert lifted.minutes + follows.minutes <= has or (
                lifted.minutes > has and follows.minutes == 0
            )
    assert used > 100


def test_the_first_day_used_is_one_that_leaves_the_fewest_days_running() -> None:
    for length in (5, 7, 8):
        for lifts in combinations(range(length), 3):
            free = {day: 30 for day in range(length) if day not in lifts}
            found = own_days(free, lifts=lifts, cycle_days=length)
            least = min(longest_run({*lifts, day}, length) for day in free)
            assert longest_run({*lifts, found.rooms[0].day}, length) == least


def test_the_lifting_has_the_minutes_that_aerobic_work_will_never_need() -> None:
    usual = planned()
    assert max(one.minutes for one in usual.strength.sessions) <= lifting(90)
    # With an hour on three days of work, those hold all of it however far it rises: the
    # quarter that was kept of each session goes back to the lifting, from the first day.
    hour = planned(aerobic_work_day_minutes=60)
    assert hour.conditioning.in_the_end == (0,) * 4
    assert max(one.minutes for one in hour.strength.sessions) > lifting(90)
    for done in (0, 10, 30):
        plan = planned(done, aerobic_work_day_minutes=60)
        assert [one.aerobic_min for one in plan.conditioning.sessions] == [0] * 4
        assert all(one.minutes <= 90 for one in plan.strength.sessions)
    # With half an hour they do not, and what is kept is what will be needed.
    half = planned(aerobic_work_day_minutes=30)
    assert half.conditioning.in_the_end == (20,) * 4
    assert all(one.minutes <= 90 - 20 for one in half.strength.sessions)
    # The stretching is kept whatever becomes of the aerobic work.
    tight = planned(aerobic_work_day_minutes=60, tight=TWO_TIGHT)
    assert all(one.stretches for one in tight.conditioning.sessions)
    # With no day of its own every session of his keeps its quarter, as before.
    assert usual.conditioning.in_the_end == (kept(90),) * 4


def test_a_session_he_wants_no_aerobic_work_in_has_none_and_the_days_have_it() -> None:
    first = planned(aerobic_work_day_minutes=40, aerobic_session_minutes=0)
    # That his sessions hold none is no want of room while the days have some left.
    assert not first.conditioning.full
    plan = planned(30, aerobic_work_day_minutes=40, aerobic_session_minutes=0)
    assert [one.aerobic_min for one in plan.conditioning.sessions] == [0] * 4
    assert [one.aerobic_min for one in plan.conditioning.days] == [40] * 3
    assert plan.conditioning.full
    assert plan.conditioning.held_week == 120 * 7 // 8


def test_he_can_say_on_how_many_days_he_wants_it() -> None:
    two = planned(30, aerobic_work_day_minutes=30, aerobic_days=2)
    assert [one.day for one in two.conditioning.days] == [1, 2]
    # The days left over are his own wish, so none is told as kept for rest.
    assert two.conditioning.own.rest == 0
    assert planned(30, aerobic_work_day_minutes=30).conditioning.own.rest == 1
    # More days than the rule leaves are no more days.
    many = planned(30, aerobic_work_day_minutes=30, aerobic_days=9)
    assert many == planned(30, aerobic_work_day_minutes=30)
    assert many.conditioning.own.rest == 1
    # What is told as left for rest is every day that has nothing, and not how many more
    # he gave minutes for. Here he gave them for all but one of the days with no session.
    month = own_days(dict.fromkeys(range(23), 30), lifts=range(24, 28), cycle_days=28)
    assert len(month.rooms) == 20
    assert month.rest == 28 - 4 - 20 == 4


def test_a_cycle_with_one_day_left_keeps_it_for_rest() -> None:
    week = Cycle(work_days=5, off_days=2, first_work_day=MONDAY)
    six = planned(
        30,
        cycle=week,
        work_day_minutes=60,
        training_days=6,
        aerobic_work_day_minutes=30,
        aerobic_off_day_minutes=30,
    )
    assert len(six.placement.days) == 6
    assert six.conditioning.days == ()
    assert six.conditioning.own.rest == 1
    # And where every day he gave minutes for holds a session, there is nowhere to put it
    # and nothing that was kept.
    full = planned(aerobic_off_day_minutes=45)
    assert full.conditioning.days == ()
    assert full.conditioning.own == own_days({}, lifts=(4, 5, 6, 7), cycle_days=8)
    assert full.conditioning.own.rest == 0


def test_with_no_session_at_all_there_is_no_plan_of_aerobic_work_alone() -> None:
    idle = planned(off_day_minutes=10, aerobic_work_day_minutes=30)
    assert idle.strength.sessions == ()
    assert idle.conditioning.days == ()


def test_very_little_is_given_to_as_many_places_as_it_is_worth() -> None:
    # Ten minutes a week are eleven in eight days: two blocks of five, and not four of
    # two, which were none.
    little = following(FOUR_OF_90, cycle_days=8, now_a_week=10)
    assert [one.aerobic_min for one in little.sessions] == [5, 5, 0, 0]
    # On a day of its own they are one block, shorter than such a day usually has.
    apart = planned(aerobic_week_minutes=10, aerobic_work_day_minutes=30)
    assert apart.conditioning.days == (OwnDay(2, 11),)
    assert [one.aerobic_min for one in apart.conditioning.sessions] == [0] * 4


def test_no_way_of_doing_it_is_offered_that_loads_what_hurts_and_one_always_is() -> None:
    assert ways() == tuple(Way)
    assert ways([Area.NECK]) == tuple(Way)
    for area in (Area.KNEE, Area.ANKLE, Area.HIP, Area.LOWER_BACK):
        assert Way.RUN not in ways([area])
    assert Way.ROW not in ways([Area.SHOULDER])
    assert Way.WALK not in ways([Area.ANKLE])
    assert ways([Area.KNEE]) == (Way.WALK, Way.BIKE, Way.ELLIPTICAL)
    # More that hurts never brings a way back, and with everything sore one is left.
    for area in Area:
        assert set(ways(list(Area))) <= set(ways([area]))
    assert ways(list(Area)) == (Way.BIKE,)
