"""His progress: what he reported, set side by side, and nothing that he did not
(docs/TRAINER.md)."""

from datetime import date, timedelta
from decimal import Decimal

from core.messaging.models import MAX_LINE_CHARS, MAX_REPLY_LINES
from core.trainer import words_es as words
from core.trainer.intent import WORDS, Word
from core.trainer.log import MAX_BOUT_MIN, Bout, Day, Done, done
from core.trainer.measures import SIDED, Measure, Measurement, measurement
from core.trainer.models import Side
from core.trainer.progress import (
    MOST_LIFTS,
    RECENT_DAYS,
    WEEKS,
    WINDOW,
    Change,
    Lift,
    Progress,
    WeekOf,
    Weight,
    aerobic_weeks,
    changes,
    lifts_of,
    progress,
    weight_of,
)

TODAY = date(2027, 3, 1)
NOTHING = Progress(
    weight=None, measures=(), lifts=(), more_lifts=0, done_once=0, trained_days=0, aerobic=()
)


def ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def measured(measure: Measure, value: float, side: Side | None = None) -> Measurement:
    one = measurement(measure, value, side)
    assert one is not None
    return one


def did(exercise: str, load: float, *reps: int) -> Done:
    one = done(exercise, load, reps)
    assert one is not None
    return one


def weights(*points: tuple[int, float]) -> list[tuple[date, Decimal]]:
    return [(ago(days), Decimal(str(value))) for days, value in points]


def bouts(*points: tuple[int, int]) -> list[Bout]:
    """Aerobic work so many days ago, of so many minutes."""
    return [Bout(day=ago(days), minutes=minutes) for days, minutes in points]


def test_weight_is_told_in_means_of_a_week_the_latest_and_the_oldest() -> None:
    # Three weigh-ins this week, two of them on one day, and two in a week a month ago.
    found = weight_of(weights((30, 84.0), (29, 83.0), (3, 82.0), (3, 81.0), (0, 80.5)), TODAY)
    assert found == Weight(
        latest=WeekOf(weeks_ago=0, mean=Decimal("81.0"), days=2),
        first=WeekOf(weeks_ago=4, mean=Decimal("83.5"), days=2),
    )
    assert found is not None
    assert found.change == Decimal("-2.5")
    assert found.a_week == Decimal("-0.6")
    # One week is a week with nothing to set it against.
    alone = weight_of(weights((2, 80.0)), TODAY)
    assert alone == Weight(latest=WeekOf(0, Decimal("80.0"), 1), first=None)
    assert alone is not None
    assert alone.change is None
    assert alone.a_week is None
    # The latest week with a weigh-in may not be this one, and that is kept.
    old = weight_of(weights((20, 82.0), (40, 83.0)), TODAY)
    assert old is not None
    assert (old.latest.weeks_ago, old.first and old.first.weeks_ago) == (2, 5)
    # Nothing, or nothing in the weeks it looks at, is no weight at all.
    assert weight_of([], TODAY) is None
    assert weight_of(weights((WINDOW.days, 90.0), (WINDOW.days + 30, 95.0)), TODAY) is None
    assert weight_of(weights((WINDOW.days - 1, 90.0)), TODAY) == Weight(
        latest=WeekOf(WEEKS - 1, Decimal("90.0"), 1), first=None
    )


def test_a_measure_is_its_first_time_and_its_last_and_weight_is_not_one_of_them() -> None:
    found = changes(
        [
            (ago(WINDOW.days + 5), measured(Measure.WAIST, 99)),
            (ago(50), measured(Measure.WAIST, 92)),
            (ago(50), measured(Measure.ARM, 37, Side.RIGHT)),
            (ago(50), measured(Measure.ARM, 36.5, Side.LEFT)),
            (ago(20), measured(Measure.WAIST, 91)),
            (ago(2), measured(Measure.WAIST, 90.5)),
            (ago(2), measured(Measure.WAIST, 89.5)),
            (ago(2), measured(Measure.ARM, 37, Side.RIGHT)),
            (ago(2), measured(Measure.CHEST, 104)),
            (ago(1), measured(Measure.WEIGHT, 80)),
        ],
        TODAY,
    )
    # In the order of the list of measures, a side at a time. What is older than the
    # weeks it looks at is left out, and of two on one day the later one stands.
    assert found == (
        Change(Measure.WAIST, None, (ago(50), Decimal("92.0")), (ago(2), Decimal("89.5"))),
        Change(Measure.CHEST, None, (ago(2), Decimal("104.0")), (ago(2), Decimal("104.0"))),
        Change(Measure.ARM, Side.LEFT, (ago(50), Decimal("36.5")), (ago(50), Decimal("36.5"))),
        Change(Measure.ARM, Side.RIGHT, (ago(50), Decimal("37.0")), (ago(2), Decimal("37.0"))),
    )
    assert [one.by for one in found] == [Decimal("-2.5"), None, None, Decimal("0.0")]
    assert Measure.ARM in SIDED


def test_an_exercise_is_its_first_day_and_its_last_and_one_done_once_is_only_counted() -> None:
    entries = [
        (ago(WINDOW.days + 1), did("bench_press", 40, 8)),
        (ago(40), did("bench_press", 60, 8, 8, 7)),
        (ago(40), did("bench_press", 40, 12)),
        (ago(32), did("plank", 0, 40, 40)),
        (ago(8), did("bench_press", 65, 8, 9)),
        (ago(8), did("plank", 0, 60, 50)),
        (ago(1), did("plank", 0, 65)),
        (ago(1), did("back_squat", 80, 6, 6)),
    ]
    often, once = lifts_of(entries, TODAY)
    # The one he did most first. A day's lighter sets are a warm-up, as in the record.
    assert often == [
        Lift("plank", Day(ago(32), Decimal(0), (40, 40)), Day(ago(1), Decimal(0), (65,)), 3),
        Lift(
            "bench_press",
            Day(ago(40), Decimal("60.00"), (8, 8, 7)),
            Day(ago(8), Decimal("65.00"), (8, 9)),
            2,
        ),
    ]
    assert once == 1
    assert lifts_of([], TODAY) == ([], 0)


def test_only_so_many_exercises_are_shown_and_the_rest_are_counted() -> None:
    ids = [one.id for one in words.BY_ID.values()][: MOST_LIFTS + 3]
    entries = [(ago(back), did(one, 20, 10)) for back in (20, 10) for one in ids]
    entries.append((ago(1), did(ids[0], 22.5, 10)))
    found = progress(measured=[], entries=entries, today=TODAY)
    assert len(found.lifts) == MOST_LIFTS
    assert found.lifts[0].exercise == ids[0]
    assert (found.more_lifts, found.done_once) == (3, 0)
    # He reported sets on three days of the last ones, however many exercises on each.
    assert found.trained_days == 3
    assert RECENT_DAYS == 28
    long_ago = progress(measured=[], entries=[(ago(40), did(ids[0], 20, 10))], today=TODAY)
    assert (long_ago.trained_days, long_ago.done_once) == (0, 1)
    assert not long_ago.empty
    assert progress(measured=[], entries=[], today=TODAY) == NOTHING
    assert NOTHING.empty


def test_aerobic_work_is_told_a_week_at_a_time_from_the_first_he_reported_any_in() -> None:
    # Weeks are counted back from today: the last one is the seven days that end today.
    told = aerobic_weeks(bouts((30, 20), (28, 25), (9, 40), (7, 10), (6, 30), (0, 15)), TODAY)
    assert told == (45, 0, 0, 50, 45)
    # What is older than the weeks it looks at is left out, and so is a day to come.
    edge = bouts((WINDOW.days, 90), (WINDOW.days - 1, 30), (-1, 60))
    assert aerobic_weeks(edge, TODAY) == (30, *(0,) * (WEEKS - 1))
    assert aerobic_weeks(bouts((3, 30), (3, 20)), TODAY) == (50,)
    assert aerobic_weeks([], TODAY) == ()
    found = progress(measured=[], entries=[], bouts=bouts((9, 40), (1, 45)), today=TODAY)
    assert found.aerobic == (40, 45)
    assert not found.empty
    assert words.progress_lines(found) == [
        "Tu progreso de las últimas 12 semanas:",
        "Cardio, min por semana (la última es esta): 40, 45.",
        "Series apuntadas en 0 días de los últimos 28. Llevas 0 ciclos entrenados.",
    ]
    one = progress(measured=[], entries=[], bouts=bouts((1, 45)), today=TODAY)
    assert "Cardio: 45 min en los últimos siete días." in words.progress_lines(one)


def test_the_summary_says_what_changed_and_calls_nothing_good_or_bad() -> None:
    record = [
        (ago(back), measured(Measure.WEIGHT, kilos))
        for back, kilos in ((60, 84.0), (58, 83.8), (2, 81.2), (0, 81.0))
    ]
    record += [
        (ago(50), measured(Measure.WAIST, 92)),
        (ago(50), measured(Measure.ARM, 37, Side.LEFT)),
        (ago(2), measured(Measure.WAIST, 89.5)),
        (ago(2), measured(Measure.ARM, 37, Side.LEFT)),
        (ago(2), measured(Measure.CHEST, 104)),
    ]
    entries = [
        (ago(40), did("bench_press", 60, 8, 8, 7)),
        (ago(40), did("plank", 0, 40, 40)),
        (ago(8), did("bench_press", 65, 8, 9)),
        (ago(8), did("plank", 0, 65, 50)),
        (ago(3), did("back_squat", 80, 6, 6)),
    ]
    found = progress(measured=sorted(record, key=lambda one: one[0]), entries=entries, today=TODAY)
    assert words.progress_lines(found, cycles_done=3) == [
        "Tu progreso de las últimas 12 semanas:",
        "Peso: 81,1 kg de media esta semana, con 2 días.",
        "8 semanas antes era 83,9 kg: -2,8 kg, unos -0,4 kg por semana.",
        "Cintura: 89,5 cm el 27 feb. Era 92,0 cm el 10 ene: -2,5 cm.",
        "Pecho: 104,0 cm el 27 feb.",
        "Brazo (lado izquierdo): 37,0 cm el 27 feb. Igual que el 10 ene.",
        "Cargas, de la primera sesión a la última, con la mejor serie de cada día:",
        "- Press de banca: de 60 kg x 8 a 65 kg x 9, en 2 sesiones",
        "- Plancha: de 40 s a 65 s, en 2 sesiones",
        "Hechos un solo día, todavía sin comparación: 1.",
        "Series apuntadas en 2 días de los últimos 28. Llevas 3 ciclos entrenados.",
    ]
    for word in ("bien", "mal", "enhorabuena", "objetivo", "deberías"):
        assert not any(word in line.lower() for line in words.progress_lines(found))


def test_what_is_not_there_is_said_to_be_missing_and_never_filled_in() -> None:
    assert words.progress_lines(NOTHING) == [words.NO_PROGRESS]
    first_week = progress(
        measured=[(ago(1), measured(Measure.WEIGHT, 81))],
        entries=[(ago(1), did("back_squat", 80, 6, 6))],
        today=TODAY,
    )
    assert words.progress_lines(first_week, cycles_done=1) == [
        "Tu progreso de las últimas 12 semanas:",
        "Peso: 81,0 kg de media esta semana, con 1 día.",
        "Aún no hay otra semana con peso para comparar.",
        "Cargas: aún no has repetido ningún ejercicio, así que no hay con qué comparar.",
        "Series apuntadas en 1 día de los últimos 28. Llevas 1 ciclo entrenado.",
    ]
    # A weight that did not move, a week ago, and one from weeks back with none since.
    same = Weight(WeekOf(0, Decimal("80.0"), 3), WeekOf(1, Decimal("80.0"), 2))
    assert words.weight_lines(same) == [
        "Peso: 80,0 kg de media esta semana, con 3 días.",
        "La semana anterior era lo mismo.",
    ]
    up = Weight(WeekOf(1, Decimal("80.5"), 1), WeekOf(2, Decimal("80.0"), 2))
    assert words.weight_lines(up) == [
        "Peso: 80,5 kg de media la semana pasada, con 1 día.",
        "La semana anterior era 80,0 kg: +0,5 kg.",
    ]
    assert words.weight_lines(Weight(WeekOf(3, Decimal("80.0"), 1), None))[0] == (
        "Peso: 80,0 kg de media hace 3 semanas, con 1 día."
    )
    # A loaded hold and an exercise with no load are told as he would tell them.
    held = Lift("plank", Day(ago(9), Decimal(0), (40,)), Day(ago(1), Decimal(10), (45, 30)), 2)
    assert words.lift_line(held) == "- Plancha: de 40 s a 45 s con 10 kg, en 2 sesiones"
    assert words.signed(Decimal("1.2")) == "+1,2"
    assert words.signed(Decimal("-0.5")) == "-0,5"


def test_the_fullest_summary_fits_a_reply_and_the_word_for_it_is_his() -> None:
    record = [(ago(back), measured(Measure.WEIGHT, 100 + back)) for back in (80, 0)]
    for measure in Measure:
        if measure is Measure.WEIGHT:
            continue
        for side in (Side.LEFT, Side.RIGHT) if measure in SIDED else (None,):
            record += [
                (ago(80), measured(measure, 50, side)),
                (ago(0), measured(measure, 55, side)),
            ]
    longest = sorted(words.BY_ID.values(), key=lambda one: len(one.name))[-(MOST_LIFTS + 2) :]
    entries = [(ago(back), did(one.id, 222.5, 100)) for back in (80, 0) for one in longest]
    entries.append((ago(3), did(sorted(words.BY_ID)[0], 10, 5)))
    found = progress(
        measured=sorted(record, key=lambda one: one[0]),
        entries=entries,
        bouts=bouts(*((7 * week, MAX_BOUT_MIN) for week in range(WEEKS) for _ in range(2))),
        today=TODAY,
    )
    lines = words.progress_lines(found, cycles_done=99)
    assert found.more_lifts
    assert found.done_once
    assert len(found.aerobic) == WEEKS
    assert len(lines) <= MAX_REPLY_LINES
    assert all(len(line) <= MAX_LINE_CHARS for line in lines)
    assert words.fitted(lines) == tuple(lines)
    assert WORDS["progreso"] is WORDS["progress"] is Word.PROGRESS
    assert any(line.startswith("- progreso:") for line in words.HELP)
