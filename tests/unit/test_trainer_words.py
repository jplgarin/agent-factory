"""What the trainer says: fixed sentences that fit what a reply can carry, with a word
for everything code can put in them (docs/TRAINER.md)."""

from datetime import date
from decimal import Decimal

from core.messaging.inbound import Command, understand
from core.messaging.models import MAX_LINE_CHARS, MAX_REPLY_LINES, Reply
from core.trainer import words_es as words
from core.trainer.cycle import day_of
from core.trainer.intent import WORDS, Word
from core.trainer.measures import Measure, measurement
from core.trainer.models import (
    Area,
    Cycle,
    Equipment,
    Experience,
    Goal,
    Limitation,
    Profile,
    Side,
)
from core.trainer.profile import ASKED_IN_ORDER, Said, Topic, missing

TODAY = date(2026, 12, 25)
CYCLE = Cycle(work_days=4, off_days=4, first_work_day=date(2026, 12, 24))
EVERYTHING = Profile(
    goal=Goal.RECOMPOSITION,
    experience=Experience.INTERMEDIATE,
    equipment=tuple(Equipment),
    work_day_minutes=20,
    off_day_minutes=0,
    limitations=tuple(Limitation(area=area, side=Side.LEFT) for area in Area),
    limitations_known=True,
    cycle=CYCLE,
    height_cm=180,
)


def test_there_is_a_word_for_everything_code_can_put_in_a_sentence() -> None:
    assert set(words.GOALS) == set(Goal)
    assert set(words.EXPERIENCES) == set(Experience)
    assert set(words.EQUIPMENT) == set(Equipment)
    assert set(words.AREAS) == set(Area)
    assert set(words.MEASURES) == set(Measure)
    assert set(words.TOPICS) == set(Topic)
    assert set(words.QUESTIONS) == set(ASKED_IN_ORDER)


def test_every_answer_fits_what_a_reply_can_carry() -> None:
    weight = measurement(Measure.WEIGHT, "80.4")
    arm = measurement(Measure.ARM, "38", Side.LEFT)
    assert weight is not None
    assert arm is not None
    took = [Said(Topic.GOAL, goal) for goal in Goal] + [
        Said(Topic.EQUIPMENT, one, removed=True) for one in Equipment
    ]
    answers = [
        words.OFF,
        words.NO_KEY,
        words.NOT_UNDERSTOOD,
        words.ALARM,
        words.HELP,
        words.NOTHING_WAITING,
        words.EXPIRED,
        words.REJECTED,
        words.NOTHING_TO_UNDO,
        words.ALREADY,
        words.READ_FAILED,
        words.NOTHING_NEW,
        [*words.HELP, *words.question_lines(missing(Profile())[:3])],
        [*words.profile_lines(EVERYTHING), *words.question_lines(ASKED_IN_ORDER[:3])],
        [*words.took_lines(took), *words.asking_lines(took), words.SHADOW],
        words.today_lines(EVERYTHING, TODAY, day_of(CYCLE, TODAY)),
        words.today_lines(Profile(), TODAY, None),
        words.measure_lines([weight, arm], (Decimal("80.4"), 1)),
        words.undone_lines([weight, arm]),
        words.doubt_lines([Topic.CYCLE, Measure.WEIGHT, Measure.WEIGHT]),
    ]
    for lines in answers:
        fitted = words.fitted(lines)
        assert 1 <= len(fitted) <= MAX_REPLY_LINES
        assert all(1 <= len(line) <= MAX_LINE_CHARS for line in fitted)
        # It is a reply as the channel takes it, and its words are not written down.
        assert Reply(lines=fitted, private=True).private


def test_what_is_said_back_holds_what_code_chose_and_in_his_language() -> None:
    weight = measurement(Measure.WEIGHT, "80.4")
    assert weight is not None
    assert words.measure_lines([weight], (Decimal("80.2"), 3)) == [
        "Apuntado: peso 80,4 kg.",
        "Tu media de peso de los últimos siete días: 80,2 kg, con 3 días.",
        "Escribe deshacer para quitar lo último.",
    ]
    assert words.said(Said(Topic.LIMITATION, Limitation(area=Area.KNEE, side=Side.LEFT))) == (
        "- zona que cuidar: rodilla (lado izquierdo)"
    )
    assert words.said(Said(Topic.LIMITATION, Limitation(area=Area.KNEE), removed=True)) == (
        "- quitar zona que cuidar: rodilla"
    )
    assert words.said(Said(Topic.CYCLE, CYCLE)) == (
        "- turnos: 4 días de trabajo y 4 libres, contando desde el 24 dic"
    )
    assert words.said(Said(Topic.OFF_MINUTES, 0)) == "- minutos en día libre: no entrenas"
    assert words.today_lines(EVERYTHING, TODAY, day_of(CYCLE, TODAY))[:2] == [
        "Hoy, 25 dic, es tu día de trabajo 2 de 4.",
        "Tienes 20 minutos para entrenar.",
    ]
    assert words.profile_lines(Profile())[1] == "- Objetivo: sin decir"
    # Nothing is known is not the same as nothing hurts.
    assert words.profile_lines(Profile())[5] == "- Zonas que cuidar: sin decir"
    known = Profile(limitations_known=True)
    assert words.profile_lines(known)[5] == "- Zonas que cuidar: ninguna"


def test_the_trainers_words_are_words_of_the_bots_list() -> None:
    assert set(WORDS.values()) == set(Word)
    for word in WORDS:
        assert understand(word) is Command.TRAINER
    # However they are typed.
    assert understand("¡Sí!") is Command.TRAINER
    assert understand("  Deshacer. ") is Command.TRAINER
    assert understand("/hoy") is Command.TRAINER
    # And nothing that the bot already took was taken away from it.
    assert understand("ayuda") is Command.HELP
    assert understand("estado") is Command.STATUS
