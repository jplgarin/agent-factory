"""What he measures of his body: what is taken, what is refused, and how it is read
(docs/TRAINER.md)."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from core.trainer.measures import (
    BOUNDS,
    UNITS,
    Measure,
    Measurement,
    measurement,
    quick,
    week_mean,
)
from core.trainer.models import Side
from core.trainer.safety import alarm_in

TODAY = date(2026, 12, 25)


BOTH = [(Measure.WEIGHT, "80.4", None), (Measure.WAIST, "85.0", None)]


def days_ago(count: int) -> date:
    return TODAY - timedelta(days=count)


def test_every_measure_has_a_unit_and_what_a_body_can_measure() -> None:
    assert set(UNITS) == set(BOUNDS) == set(Measure)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("peso 80,4", [(Measure.WEIGHT, "80.4", None)]),
        ("Peso: 80.45 kg", [(Measure.WEIGHT, "80.5", None)]),
        ("  CINTURA 85cm ", [(Measure.WAIST, "85.0", None)]),
        # As a telephone's keyboard leaves it, and as he says it aloud.
        ("Peso 80,4.", [(Measure.WEIGHT, "80.4", None)]),
        ("peso 80,4 kilos", [(Measure.WEIGHT, "80.4", None)]),
        ("peso 80,4 kg.", [(Measure.WEIGHT, "80.4", None)]),
        ("Cintura 85 cm !", [(Measure.WAIST, "85.0", None)]),
        ("bíceps derecho 38", [(Measure.ARM, "38.0", Side.RIGHT)]),
        ("muslo izquierdo 58,5 cm", [(Measure.THIGH, "58.5", Side.LEFT)]),
        ("grasa 18 %", [(Measure.BODY_FAT, "18.0", None)]),
        ("visceral 7", [(Measure.VISCERAL_FAT, "7.0", None)]),
        (
            "peso 80,4, cintura 85 y pecho 104",
            [
                (Measure.WEIGHT, "80.4", None),
                (Measure.WAIST, "85.0", None),
                (Measure.CHEST, "104.0", None),
            ],
        ),
        (
            "weight 80.4 and waist 85",
            [(Measure.WEIGHT, "80.4", None), (Measure.WAIST, "85.0", None)],
        ),
    ],
)
def test_a_measure_in_the_short_form_is_read_by_code(
    text: str, expected: list[tuple[Measure, str, Side | None]]
) -> None:
    stated = quick(text)
    assert stated is not None
    assert stated.doubtful == ()
    assert [(one.measure, str(one.value), one.side) for one in stated.measurements] == expected


@pytest.mark.parametrize(
    "text",
    [
        "noticias",
        "peso",
        "80",
        "peso ochenta",
        "peso 80 cm",
        "cintura 85 kg",
        "cintura 85 kilos",
        "peso 80,4 kilos de más",
        "hoy peso 80",
        "peso 80 y me duele la rodilla",
        "peso 80, correo",
        "dolor 7",
        "",
    ],
)
def test_anything_else_is_not_the_short_form(text: str) -> None:
    assert quick(text) is None


def test_a_number_that_cannot_be_the_measure_is_named_and_not_taken() -> None:
    stated = quick("peso 800, cintura 85")
    assert stated is not None
    assert stated.doubtful == (Measure.WEIGHT,)
    assert [one.measure for one in stated.measurements] == [Measure.WAIST]
    for measure, (low, high) in BOUNDS.items():
        assert measurement(measure, low) is not None
        assert measurement(measure, high) is not None
        assert measurement(measure, low - 1) is None
        assert measurement(measure, high + 1) is None
    assert measurement(Measure.WEIGHT, "nan") is None
    assert measurement(Measure.WEIGHT, "many") is None


def test_a_side_is_kept_only_where_a_side_is_measured() -> None:
    assert measurement(Measure.ARM, 38, Side.LEFT) == Measurement(
        measure=Measure.ARM, value=Decimal("38.0"), side=Side.LEFT
    )
    assert measurement(Measure.ARM, 38, Side.BOTH) == measurement(Measure.ARM, 38)
    waist = measurement(Measure.WAIST, 85, Side.LEFT)
    assert waist is not None
    assert waist.side is None


def test_weight_is_read_as_the_mean_of_a_week_and_of_how_many_days() -> None:
    points = [
        (days_ago(0), Decimal("80.0")),
        (days_ago(1), Decimal("81.0")),
        (days_ago(6), Decimal("82.0")),
        # A week and a day ago, and tomorrow: neither is of this week.
        (days_ago(7), Decimal("99.0")),
        (days_ago(-1), Decimal("99.0")),
    ]
    assert week_mean(points, TODAY) == (Decimal("81.0"), 3)
    assert week_mean([], TODAY) is None
    assert week_mean([(days_ago(9), Decimal("80"))], TODAY) is None


def test_a_day_with_three_weigh_ins_counts_as_one_day() -> None:
    points = [
        (days_ago(0), Decimal("80.0")),
        (days_ago(0), Decimal("80.4")),
        (days_ago(0), Decimal("80.8")),
        (days_ago(1), Decimal("82.4")),
    ]
    # The day's own mean is 80.4, and the two days weigh the same.
    assert week_mean(points, TODAY) == (Decimal("81.4"), 2)


@pytest.mark.parametrize(
    "text",
    [
        "me duele el pecho al subir escaleras",
        "me duele mucho el pecho",
        "me ha dolido un poco el pecho corriendo",
        "tengo un dolor muy fuerte en el pecho",
        "Tengo OPRESIÓN en el pecho",
        "noto pinchazos en el pecho",
        "me aprieta el pecho",
        "me he desmayado entrenando",
        "casi me desmayé, perdí el conocimiento un momento",
        "he perdido la consciencia unos segundos",
        "casi pierdo el conocimiento al levantarme",
        "no puedo respirar bien",
        "no podía coger aire",
        "me faltaba el aire",
        "chest pain during the last set",
        "my chest hurts",
        "I fainted after the run",
        "I blacked out",
        "I couldn't breathe",
        # As an iPhone writes it.
        "I can\u2019t breathe",
    ],
)
def test_a_sign_of_alarm_is_seen_by_code(text: str) -> None:
    assert alarm_in(text)


@pytest.mark.parametrize(
    "text",
    [
        "me duele el pecho y no son agujetas",
        "no sé si son agujetas, pero me duele el pecho",
        "it's not doms, I have chest pain",
        # It is chest pain that sore muscles explain, and nothing else.
        "tengo agujetas y me he desmayado",
        "no puedo respirar, tengo agujetas",
    ],
)
def test_the_word_for_sore_muscles_excuses_only_what_they_explain(text: str) -> None:
    assert alarm_in(text)


@pytest.mark.parametrize(
    "text",
    [
        "tengo agujetas en el pecho",
        "me duele el pecho de las agujetas",
        "my chest hurts, just sore muscles",
        "me duele la rodilla",
        # Another part hurts, and the chest is what he trains.
        "me duele el hombro al hacer pecho",
        "me duele el codo cuando entreno el pecho",
        "hoy toca pecho",
        "press de pecho 60 8 8 8",
        "pecho 104",
        "este plan ha perdido el sentido",
        "respiro mejor por la nariz",
        "estoy cansado",
        "",
    ],
)
def test_what_is_not_a_sign_of_alarm_is_left_to_be_read(text: str) -> None:
    assert not alarm_in(text)
