"""How the work rises from one cycle to the next: the load of a lift by what he did,
and aerobic minutes, stretching and jumps a little at a time to a ceiling
(docs/TRAINER.md)."""

from decimal import Decimal
from itertools import pairwise

import pytest

from core.trainer.progression import (
    CARDIO_AIM_MIN,
    CONTACTS_MAX,
    STRETCH_HOLD_S,
    STRETCH_SESSION_MAX_MIN,
    STRETCH_WEEK_MAX_MIN,
    cardio_minutes,
    contacts,
    longest_run,
    moderate_minutes,
    next_load,
    stretch_holds,
    stretch_minutes,
    with_intervals,
)

D = Decimal
PLATES = D("2.5")


def load(
    kg: str, recent: list[list[int]], *, small: bool = False, step: Decimal = PLATES
) -> Decimal:
    return next_load(D(kg), recent, top=10, small=small, step_kg=step)


def test_the_load_goes_up_only_after_two_sessions_at_the_top_of_the_range() -> None:
    assert load("60", [[10, 10, 10]]) == D("60")
    assert load("60", [[10, 10, 9], [10, 10, 10]]) == D("60")
    assert load("60", [[10, 10, 10], [10, 10, 10]]) == D("65.0")
    # Only the last two count, and more than the top counts as the top.
    assert load("60", [[6, 6, 6], [11, 10, 10], [12, 10, 10]]) == D("65.0")
    assert load("60", [[10, 10, 10], [10, 10, 10], [10, 9, 9]]) == D("60")
    assert load("60", []) == D("60")
    assert load("60", [[], [10]]) == D("60")


def test_a_small_muscle_goes_up_by_the_smallest_step_there_is() -> None:
    one_kilo = D("1")
    top = [[10, 10], [10, 10]]
    assert load("12", top, small=True, step=one_kilo) == D("13")
    assert load("40", top, small=True) == D("42.5")
    assert load("40", top, small=False) == D("42.5")
    assert load("100", top, small=False) == D("105.0")
    assert load("100", top, small=True) == D("102.5")


@pytest.mark.parametrize("kg", ["25", "60", "100", "140", "200"])
def test_it_never_goes_up_by_more_than_a_tenth_when_his_plates_allow_less(kg: str) -> None:
    after = load(kg, [[10, 10], [10, 10]])
    assert D(kg) < after <= D(kg) * D("1.10") + PLATES / 1000
    assert (after - D(kg)) % PLATES == 0


def test_one_step_of_his_plates_is_taken_even_where_it_is_more_than_a_tenth() -> None:
    assert load("5", [[10, 10], [10, 10]], step=D("2")) == D("7")
    # A load or a step that is nothing is left as it is.
    assert load("0", [[10], [10]]) == D("0")
    assert load("60", [[10], [10]], step=D("0")) == D("60")


def test_aerobic_minutes_rise_by_a_tenth_a_cycle_to_the_aim() -> None:
    from_nothing = [cardio_minutes(0, cycle) for cycle in range(16)]
    assert from_nothing[0] == 40
    assert from_nothing[-1] == CARDIO_AIM_MIN
    # Every cycle he did them in is seen in the next one, the first as well: a tenth, give
    # or take the minute lost to whole ones.
    for before, after in pairwise(from_nothing[:15]):
        assert before < after <= min(before * 1.1 + 1, CARDIO_AIM_MIN)
        assert after >= min(before * 1.1 - 1, CARDIO_AIM_MIN)
    assert cardio_minutes(60, 0) == 60
    assert cardio_minutes(60, 3) == 79
    # Somebody who already does more keeps what he does.
    assert cardio_minutes(200, 5) == 200
    assert cardio_minutes(60, -2) == 60


def test_a_vigorous_minute_counts_as_two_and_intervals_wait_for_a_base() -> None:
    assert moderate_minutes(60, 30) == 120
    assert not with_intervals(85)
    assert with_intervals(90)


def test_no_run_is_more_than_a_tenth_longer_than_his_longest_of_the_month() -> None:
    assert longest_run(D("10")) == D("11.0")
    assert longest_run(D("5.5")) == D("6.0")
    assert longest_run(D("0")) == D("0.0")


def test_stretching_rises_to_eight_minutes_a_week_and_three_in_a_session() -> None:
    assert [stretch_minutes(cycle) for cycle in range(8)] == [2, 3, 4, 5, 6, 7, 8, 8]
    assert stretch_minutes(-1) == 2
    assert stretch_minutes(50) == STRETCH_WEEK_MAX_MIN


def test_a_muscle_is_stretched_in_whole_holds_spread_over_his_sessions() -> None:
    # Four sessions in a cycle of eight days: the week's minutes over three and a half.
    rising = [stretch_holds(cycle, sessions=4, cycle_days=8) for cycle in range(8)]
    assert rising == [1, 1, 2, 2, 3, 4, 4, 4]
    for cycle, holds in enumerate(rising):
        a_week = holds * STRETCH_HOLD_S * 4 * 7 / 8
        # Never past the week's figure, which never passes the source's ceiling.
        assert a_week <= stretch_minutes(cycle) * 60 <= STRETCH_WEEK_MAX_MIN * 60
    # One session a week cannot hold the week: it stops at the ceiling of a session.
    most = STRETCH_SESSION_MAX_MIN * 60 // STRETCH_HOLD_S
    assert stretch_holds(50, sessions=1, cycle_days=7) == most == 6
    # So many sessions that a share is under one hold: one hold, and still under the
    # ceiling of the week.
    assert stretch_holds(0, sessions=6, cycle_days=7) == 1
    assert 1 * STRETCH_HOLD_S * 6 <= STRETCH_WEEK_MAX_MIN * 60
    # No sessions, no stretching.
    assert stretch_holds(3, sessions=0, cycle_days=7) == 0


def test_jumps_rise_slowly_to_a_ceiling() -> None:
    rising = [contacts(cycle) for cycle in range(14)]
    assert rising[0] == 30
    assert rising == sorted(rising)
    assert rising[-1] == CONTACTS_MAX
    assert contacts(-4) == 30
