"""What follows the lifting in a session: aerobic work and stretching, in the minutes
kept for them, rising with the cycles he trains in and never past the time he has
(docs/TRAINER.md)."""

from datetime import date

import pytest

from core.trainer.conditioning import (
    MODERATE,
    SHARE,
    SHORTEST_BLOCK_MIN,
    SIDES,
    STRETCH_SHARE,
    Conditioning,
    Follows,
    Stretch,
    Wishes,
    conditioning,
    held_to,
    kept,
    lifting,
    most,
    wishes,
)
from core.trainer.models import (
    MAX_MINUTES,
    MAX_TIGHT,
    Cycle,
    Equipment,
    Experience,
    Goal,
    Profile,
    Tight,
)
from core.trainer.planning import cycle_plan
from core.trainer.progression import (
    CARDIO_AIM_MIN,
    CARDIO_FROM_NOTHING_MIN,
    STRETCH_HOLD_S,
    STRETCH_SESSION_MAX_MIN,
    STRETCH_WEEK_MAX_MIN,
    cardio_minutes,
)
from core.trainer.schedule import SHORTEST_SESSION_MIN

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
        cycles_done=cycles_done,
    )


def of_him(cycles_done: int = 0, **changed: object) -> tuple[list[int], list[Follows]]:
    """The minutes of lifting and what follows it, a session at a time."""
    plan = cycle_plan(HIM.model_copy(update=changed), cycles_done=cycles_done)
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


def test_aerobic_work_starts_low_and_rises_with_the_cycles_he_trains_in() -> None:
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
    full = cycle_plan(HIM, cycles_done=10)
    more = cycle_plan(HIM.model_copy(update={"aerobic_week_minutes": 140}), cycles_done=10)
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
    plan = cycle_plan(HIM.model_copy(update={"tight": TWO_TIGHT}), cycles_done=6)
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
    assert cycle_plan(wants, cycles_done=8) == cycle_plan(usual, cycles_done=8)
    # Later the aerobic work passes the share. It has what he asked for, the lifting
    # has the rest, and the session still fits his minutes.
    late, share = cycle_plan(wants, cycles_done=20), cycle_plan(usual, cycles_done=20)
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
    none = cycle_plan(wants.model_copy(update={"aerobic_session_minutes": 0}), cycles_done=20)
    assert none is not None
    assert [one.minutes for one in none.conditioning.sessions] == [0] * 4
    assert max(one.minutes for one in none.strength.sessions) > lifting(120)
    # Asking for fewer than the share is a ceiling from the first day.
    few = cycle_plan(wants.model_copy(update={"aerobic_session_minutes": 15}), cycles_done=20)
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
