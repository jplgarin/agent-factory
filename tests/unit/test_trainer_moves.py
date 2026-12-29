"""A session he cannot do on its day: which day it goes to, what is never offered, and
that a move means nothing once his plan has changed under it (docs/TRAINER.md)."""

from collections.abc import Iterator
from datetime import date, timedelta

import pytest

from core.trainer.models import (
    MAX_MOVES,
    MOVE_KEPT,
    Cycle,
    Equipment,
    Experience,
    Goal,
    Move,
    Profile,
    ProfilePatch,
    Routine,
)
from core.trainer.moves import (
    DAYS_RUNNING,
    OFFERED_WITHIN,
    Held,
    Offer,
    Why,
    held_on,
    holds,
    in_force,
    minutes_on,
    moved,
    moved_from,
    to_come,
)
from core.trainer.planning import CyclePlan, cycle_plan
from core.trainer.profile import Said, Topic, change, confirmed, with_move
from core.trainer.schedule import SHORTEST_SESSION_MIN

DAY = timedelta(days=1)
MONDAY = date(2026, 12, 28)
# Four days of work and four off from that Monday, with time on all of them: he trains
# on every other day, which are the first and third of each stretch.
HIM = Profile(
    goal=Goal.RECOMPOSITION,
    experience=Experience.INTERMEDIATE,
    equipment=(Equipment.GYM,),
    work_day_minutes=60,
    off_day_minutes=120,
    limitations_known=True,
    cycle=Cycle(work_days=4, off_days=4, first_work_day=MONDAY),
)
# The same person with no time on a day of work: he trains on his four days off.
OFF_ONLY = HIM.model_copy(update={"work_day_minutes": 0})


def planned(profile: Profile) -> CyclePlan:
    plan = cycle_plan(profile)
    assert plan is not None
    return plan


def offer(
    profile: Profile, missed: date, *, today: date | None = None, to: date | None = None
) -> Offer:
    found = moved(profile, planned(profile), missed=missed, today=today or missed, to=to)
    assert isinstance(found, Offer), found
    return found


def after(profile: Profile, move: Move) -> Profile:
    return confirmed(profile, ProfilePatch(move=move))


def on(profile: Profile, when: date) -> Held | None:
    return held_on(profile, planned(profile), when)


def trains(profile: Profile, plan: CyclePlan, first: date, days: int) -> set[date]:
    every = (first + DAY * ahead for ahead in range(days))
    return {one for one in every if held_on(profile, plan, one) is not None}


def test_with_no_move_a_day_holds_what_the_plan_puts_on_it() -> None:
    plan = planned(HIM)
    assert plan.placement.days == (0, 2, 4, 6)
    first = on(HIM, MONDAY)
    assert first == Held(MONDAY, plan.strength.sessions[0], plan.conditioning.sessions[0])
    assert on(HIM, MONDAY + DAY) is None
    # The next cycle is the same one again.
    again = on(HIM, MONDAY + 8 * DAY)
    assert again is not None
    assert again.session == plan.strength.sessions[0]


def test_a_missed_session_goes_to_the_day_with_the_most_rest_around_it() -> None:
    # Every free day is next to a session. Tuesday leaves the fewest days running.
    found = offer(HIM, MONDAY)
    assert found.move == Move(day=MONDAY, to=MONDAY + DAY)
    assert (found.running, found.crowded, found.cut_to) == (2, False, None)
    # With two sessions in eight days, there is a day with rest on both sides.
    two = HIM.model_copy(update={"training_days": 2})
    assert planned(two).placement.days == (0, 4)
    found = offer(two, MONDAY)
    assert found.move.to == MONDAY + DAY
    assert found.running == 1


def test_a_move_is_for_once_and_leaves_as_many_sessions_as_there_were() -> None:
    found = offer(HIM, MONDAY)
    his = after(HIM, found.move)
    assert on(his, MONDAY) is None
    held = on(his, MONDAY + DAY)
    assert held is not None
    assert held.planned == MONDAY
    assert held.session == planned(HIM).strength.sessions[0]
    # His plan is the same plan, and the next cycle is where it was.
    assert planned(his) == planned(HIM)
    assert on(his, MONDAY + 8 * DAY) == on(HIM, MONDAY + 8 * DAY)
    plan, before = planned(HIM), MONDAY - 8 * DAY
    assert len(trains(his, plan, before, 32)) == len(trains(HIM, plan, before, 32))
    assert moved_from(his, planned(his), MONDAY) == found.move
    assert moved_from(his, planned(his), MONDAY + DAY) is None


def test_a_session_that_does_not_fit_its_new_day_is_cut_to_it() -> None:
    # The first day off holds a session of two hours. The day before it is one of work.
    friday = MONDAY + 4 * DAY
    found = offer(HIM, friday, today=MONDAY, to=MONDAY + 3 * DAY)
    assert found.cut_to == 60
    # With Wednesday's session it makes two days running, which is no more than two.
    assert (found.running, found.crowded) == (2, False)
    his = after(HIM, found.move)
    held = on(his, MONDAY + 3 * DAY)
    whole = on(HIM, friday)
    assert held is not None
    assert whole is not None
    assert held.cut_to == 60
    assert held.session.minutes + held.follows.minutes <= 60
    assert whole.session.minutes + whole.follows.minutes > 60
    # And less time that day cuts it further.
    short = held_on(his, planned(his), MONDAY + 3 * DAY, minutes=30)
    assert short is not None
    assert short.cut_to == 30


def test_a_session_missed_yesterday_can_be_done_today() -> None:
    found = offer(HIM, MONDAY, today=MONDAY + DAY)
    assert found.move.to == MONDAY + DAY
    # A day later still, the nearest free one leaves three days running and no more.
    late = offer(HIM, MONDAY, today=MONDAY + 2 * DAY)
    assert late.move.to == MONDAY + 3 * DAY
    assert (late.running, late.crowded) == (DAYS_RUNNING, False)
    # And once its turn has come round again there is nothing to make up for.
    gone = moved(HIM, planned(HIM), missed=MONDAY, today=MONDAY + 8 * DAY)
    assert gone is Why.NOWHERE


def test_a_day_he_knows_he_will_miss_can_be_made_up_for_before_it() -> None:
    wednesday = MONDAY + 2 * DAY
    found = offer(HIM, wednesday, today=MONDAY)
    # The days either side of it are as good as each other, and the first comes sooner.
    assert found.move == Move(day=wednesday, to=wednesday - DAY)
    # If he cannot train on that one either, the day after it is what is left.
    other = moved(HIM, planned(HIM), missed=wednesday, today=MONDAY, barred=[wednesday - DAY])
    assert isinstance(other, Offer)
    assert other.move.to == wednesday + DAY


def test_no_day_is_offered_when_the_free_ones_have_no_time() -> None:
    assert planned(OFF_ONLY).placement.days == (4, 5, 6, 7)
    for day in range(4, 8):
        missed = MONDAY + day * DAY
        assert moved(OFF_ONLY, planned(OFF_ONLY), missed=missed, today=missed) is Why.NOWHERE


def _shapes() -> Iterator[Profile]:
    for work, off in ((5, 2), (4, 4), (2, 2), (6, 1), (1, 1), (7, 7)):
        for worked, free in ((0, 90), (75, 120), (30, 120)):
            for wanted in (None, 2, 5):
                for routine in (None, Routine.UPPER_LOWER):
                    yield HIM.model_copy(
                        update={
                            "cycle": Cycle(work_days=work, off_days=off, first_work_day=MONDAY),
                            "work_day_minutes": worked,
                            "off_day_minutes": free,
                            "training_days": wanted,
                            "routine": routine,
                        }
                    )


def test_whatever_his_shifts_are_an_offer_keeps_the_rule() -> None:
    offered = 0
    for profile in _shapes():
        plan = planned(profile)
        length, days = plan.placement.length, plan.placement.days
        before = trains(profile, plan, MONDAY, 4 * length)
        for place in days:
            missed = MONDAY + (2 * length + place) * DAY
            for today in (missed - 2 * DAY, missed, missed + DAY):
                found = moved(profile, plan, missed=missed, today=today)
                if isinstance(found, Why):
                    assert found is Why.NOWHERE
                    continue
                offered += 1
                to = found.move.to
                assert today <= to != missed
                assert abs(to - missed) <= OFFERED_WITHIN
                assert to not in before
                assert minutes_on(profile, to) >= SHORTEST_SESSION_MIN
                his = after(profile, found.move)
                around = trains(his, plan, MONDAY, 4 * length)
                assert len(around) == len(before)
                assert _longest(around) <= max(_longest(before), DAYS_RUNNING)
                assert not found.crowded
    assert offered > 200


def _longest(days: set[date]) -> int:
    longest = 0
    for one in days:
        count = 1
        while one + count * DAY in days:
            count += 1
        longest = max(longest, count)
    return longest


def test_he_can_name_the_day_and_is_told_what_is_wrong_with_it() -> None:
    plan = planned(HIM)
    today = MONDAY + DAY

    def to(when: date, missed: date = MONDAY + 2 * DAY) -> Offer | Why:
        return moved(HIM, plan, missed=missed, today=today, to=when)

    assert to(MONDAY) is Why.PAST
    assert to(MONDAY + 4 * DAY) is Why.TAKEN
    # Its own day is where it already is.
    assert to(MONDAY + 2 * DAY) is Why.TAKEN
    assert to(MONDAY + 10 * DAY) is Why.TOO_FAR
    named = to(MONDAY + 5 * DAY)
    assert isinstance(named, Offer)
    assert (named.running, named.crowded) == (3, False)
    # With five sessions in eight days, the one free day off joins this cycle to the next
    # and leaves five days running. It is never offered. He asks for it, so it can be
    # done, and he is told what it leaves.
    five = HIM.model_copy(update={"training_days": 5})
    assert planned(five).placement.days == (0, 2, 4, 5, 6)
    far = moved(five, planned(five), missed=MONDAY + 2 * DAY, today=today, to=MONDAY + 7 * DAY)
    assert isinstance(far, Offer)
    assert (far.running, far.crowded) == (5, True)
    worked = moved(
        OFF_ONLY, planned(OFF_ONLY), missed=MONDAY + 4 * DAY, today=today, to=MONDAY + 3 * DAY
    )
    assert worked is Why.NO_TIME


def test_a_day_with_no_session_or_with_sets_reported_has_nothing_to_move() -> None:
    plan = planned(HIM)
    assert moved(HIM, plan, missed=MONDAY + DAY, today=MONDAY) is Why.NO_SESSION
    assert moved(HIM, plan, missed=MONDAY, today=MONDAY, trained=[MONDAY]) is Why.TRAINED
    # And a day he trained on is no day to put another session on.
    taken = moved(
        HIM, plan, missed=MONDAY, today=MONDAY + DAY, to=MONDAY + DAY, trained=[MONDAY + DAY]
    )
    assert taken is Why.TAKEN


def test_a_moved_session_can_be_moved_again_and_back_to_its_day() -> None:
    two = HIM.model_copy(update={"training_days": 2})
    his = after(two, offer(two, MONDAY).move)
    again = offer(his, MONDAY + DAY)
    # It is still Monday's session, and Monday is not offered: he could not train on it.
    assert again.move == Move(day=MONDAY, to=MONDAY + 2 * DAY)
    assert again.missed == MONDAY + DAY
    later = after(his, again.move)
    assert later.moves == (again.move,)
    back = offer(his, MONDAY + DAY, today=MONDAY, to=MONDAY)
    assert back.move == Move(day=MONDAY, to=MONDAY)
    assert after(his, back.move) == two


@pytest.mark.parametrize(
    "changed",
    [
        # The day it left holds no session any more.
        {"training_days": 1},
        # He has no time on the day it went to.
        {"work_day_minutes": 0},
    ],
)
def test_a_move_means_nothing_once_the_plan_has_changed_under_it(
    changed: dict[str, int],
) -> None:
    wednesday = MONDAY + 2 * DAY
    move = offer(HIM, wednesday).move
    his = after(HIM, move)
    assert in_force(his, planned(his)) == (move,)
    now = his.model_copy(update=changed)
    assert not holds(now, planned(now), move)
    assert in_force(now, planned(now)) == ()
    bare = HIM.model_copy(update=changed)
    for ahead in range(16):
        assert on(now, MONDAY + ahead * DAY) == on(bare, MONDAY + ahead * DAY)


def test_a_move_waits_for_his_yes_and_other_shifts_leave_none() -> None:
    move = offer(HIM, MONDAY).move
    result = change(HIM, ProfilePatch(move=move))
    assert result.now == HIM
    assert result.asks == ProfilePatch(move=move)
    assert result.asking == (Said(Topic.MOVE, move),)
    his = confirmed(HIM, ProfilePatch(move=move))
    assert his.moves == (move,)
    week = Cycle(work_days=5, off_days=2, first_work_day=MONDAY + 7 * DAY)
    assert confirmed(his, ProfilePatch(cycle=week)).moves == ()
    # What else he agrees to leaves them alone.
    assert confirmed(his, ProfilePatch(goal=Goal.STRENGTH)).moves == (move,)


def test_only_the_moves_that_still_say_something_are_told_and_the_oldest_go() -> None:
    move = offer(HIM, MONDAY).move
    his = after(HIM, move)
    plan = planned(his)
    assert to_come(his, plan, MONDAY) == to_come(his, plan, MONDAY + DAY) == (move,)
    assert to_come(his, plan, MONDAY + 2 * DAY) == ()
    # One that is long past goes when another is made, and only so many are kept.
    late = Move(day=MONDAY + MOVE_KEPT + 8 * DAY, to=MONDAY + MOVE_KEPT + 9 * DAY)
    assert with_move((move,), late) == (late,)
    many: tuple[Move, ...] = ()
    for ahead in range(MAX_MOVES + 3):
        many = with_move(
            many, Move(day=MONDAY + 2 * ahead * DAY, to=MONDAY + 3 * ahead * DAY + DAY)
        )
    assert len(many) == MAX_MOVES
    assert Profile(moves=many).moves == many
