"""What the trainer says: fixed sentences that fit what a reply can carry, with a word
for everything code can put in them (docs/TRAINER.md)."""

from datetime import date
from decimal import Decimal

import pytest

from core.messaging.inbound import Command, understand
from core.messaging.models import MAX_LINE_CHARS, MAX_REPLY_LINES, Reply
from core.trainer import words_es as words
from core.trainer.cycle import day_of
from core.trainer.exercises import Muscle, Pattern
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
    Routine,
    Shifts,
    Side,
)
from core.trainer.plan import Kind, Split, shortened
from core.trainer.planning import CyclePlan, cycle_plan
from core.trainer.profile import ASKED_IN_ORDER, Said, Topic, missing
from core.trainer.reading import Unclear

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
# Somebody with four days off in eight and a gym: the plan has a session on each.
OFF_DAYS = Profile(
    goal=Goal.RECOMPOSITION,
    experience=Experience.ADVANCED,
    equipment=(Equipment.GYM,),
    work_day_minutes=0,
    off_day_minutes=90,
    limitations_known=True,
    cycle=CYCLE,
)
WEEK = Cycle(work_days=5, off_days=2, first_work_day=date(2026, 12, 28))


def planned(profile: Profile) -> CyclePlan:
    plan = cycle_plan(profile)
    assert plan is not None
    return plan


def test_there_is_a_word_for_everything_code_can_put_in_a_sentence() -> None:
    assert set(words.GOALS) == set(Goal)
    assert set(words.EXPERIENCES) == set(Experience)
    assert set(words.EQUIPMENT) == set(Equipment)
    assert set(words.AREAS) == set(Area)
    assert set(words.MEASURES) == set(Measure)
    assert set(words.TOPICS) == set(Topic)
    assert set(words.QUESTIONS) == set(ASKED_IN_ORDER)
    assert set(words.ROUTINES) == set(Routine)
    assert set(words.SPLITS) == set(Split) - {Split.AUTO}
    assert set(words.KINDS) == set(Kind)
    assert set(words.PATTERNS) == set(Pattern)
    assert set(words.MUSCLES) == set(Muscle)
    assert set(words.UNCLEAR) == set(Unclear)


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
        words.doubt_lines([Topic.CYCLE, Topic.SHIFTS, Topic.TRAINING_DAYS, Measure.WEIGHT]),
        words.unclear_lines(list(Unclear)),
        words.question_lines([Topic.CYCLE], awaits_day=True),
        [words.PLAN_READY, words.PLAN_ADJUSTED],
        words.plan_lines(OFF_DAYS, planned(OFF_DAYS)),
        words.NO_DAYS,
        [words.NO_PLAN_YET, words.REST_DAY, words.SKIPPED_TODAY],
        *(words.session_lines(one) for one in planned(OFF_DAYS).strength.sessions),
        words.session_lines(shortened(planned(OFF_DAYS).strength.sessions[0], 10), cut_to=10),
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
    assert words.said(Said(Topic.SHIFTS, Shifts(work_days=5, off_days=2))) == (
        "- turnos: 5 días de trabajo y 2 libres"
    )
    assert words.said(Said(Topic.SHIFTS, Shifts(work_days=1, off_days=1))) == (
        "- turnos: 1 día de trabajo y 1 libre"
    )
    assert words.said(Said(Topic.TRAINING_DAYS, 3)) == "- días de entreno por ciclo: 3"
    assert words.said(Said(Topic.ROUTINE, Routine.PUSH_PULL_LEGS)) == (
        "- rutina: empuje, tirón y pierna"
    )
    assert words.today_lines(EVERYTHING, TODAY, day_of(CYCLE, TODAY)) == [
        "Hoy, 25 dic, es tu día de trabajo 2 de 4."
    ]
    assert words.profile_lines(Profile())[1] == "- Objetivo: sin decir"
    # Nothing is known is not the same as nothing hurts.
    assert words.profile_lines(Profile())[5] == "- Zonas que cuidar: sin decir"
    known = Profile(limitations_known=True)
    assert words.profile_lines(known)[5] == "- Zonas que cuidar: ninguna"


def test_the_plan_is_told_with_the_day_each_session_falls_on() -> None:
    lines = words.plan_lines(OFF_DAYS, planned(OFF_DAYS))
    assert lines[0] == "Tu plan para cada ciclo de 8 días: cuerpo completo, 4 sesiones."
    assert [line.split(",")[0] for line in lines[1:5]] == [
        f"- Día libre {number}: cuerpo completo" for number in (1, 2, 3, 4)
    ]
    # The whole body on days running is said, with what the plan does about it.
    assert lines[5:7] == list(words.DAYS_RUNNING)
    assert lines[-2] == "Escribe hoy para ver la sesión de hoy."
    # A routine that splits the body has nothing to say about days running.
    split = OFF_DAYS.model_copy(update={"routine": Routine.UPPER_LOWER})
    told = words.plan_lines(split, planned(split))
    assert told[0] == "Tu plan para cada ciclo de 8 días: torso y pierna, 4 sesiones."
    assert not set(words.DAYS_RUNNING) & set(told)


def test_a_muscle_group_he_wants_to_bring_up_is_named_with_what_it_is_aimed_at() -> None:
    chest = OFF_DAYS.model_copy(update={"focus": (Muscle.CHEST,)})
    plan = planned(chest)
    assert f"Prioridad: pecho, con unas {plan.strength.aim + 4} series semanales." in (
        words.plan_lines(chest, plan)
    )
    both = OFF_DAYS.model_copy(update={"focus": (Muscle.CHEST, Muscle.CORE)})
    assert any(
        line.startswith("Prioridad: pecho y abdomen, ")
        for line in words.plan_lines(both, planned(both))
    )
    assert not any(
        line.startswith("Prioridad") for line in words.plan_lines(OFF_DAYS, planned(OFF_DAYS))
    )
    assert words.profile_lines(both)[-1] == "- Prioridad: pecho, abdomen"
    assert words.said(Said(Topic.FOCUS, Muscle.GLUTES)) == "- prioridad: glúteos"
    assert (
        words.said(Said(Topic.FOCUS, Muscle.GLUTES, removed=True)) == "- quitar prioridad: glúteos"
    )
    # More than two at once is no priority, and that is said in its own words.
    assert words.doubt_lines([Topic.FOCUS]) == [words.FOCUS_TWO]
    assert words.doubt_lines([Topic.FOCUS, Topic.HEIGHT])[0] == words.FOCUS_TWO


def test_a_cycle_of_a_week_names_its_days_as_the_week_does() -> None:
    weekly = OFF_DAYS.model_copy(update={"cycle": WEEK, "work_day_minutes": 60})
    lines = words.plan_lines(weekly, planned(weekly))
    assert lines[0] == "Tu plan para cada ciclo de 7 días: cuerpo completo, 4 sesiones."
    days = [line[2:].split(":")[0] for line in lines if line.startswith("- ")]
    assert days == ["Martes", "Jueves", "Sábado", "Domingo"]
    # Counted from the day his week of work starts, whichever day that is.
    midweek = Cycle(work_days=5, off_days=2, first_work_day=date(2026, 12, 30))
    assert words.day_label(0, midweek) == "Miércoles"
    assert words.day_label(6, midweek) == "Martes"
    assert words.day_label(5, CYCLE) == "Día libre 2"
    assert words.day_label(0, CYCLE) == "Día de trabajo 1"


def test_a_session_is_an_exercise_to_a_line_with_what_to_keep_in_mind_under_it() -> None:
    session = planned(OFF_DAYS).strength.sessions[0]
    lines = words.session_lines(session)
    assert lines[0] == f"Sesión de hoy: cuerpo completo, {session.minutes} minutos."
    first = session.slots[0]
    assert lines[1] == (
        f"1. {first.exercise.name}: {first.sets} x {first.low}-{first.high},"
        f" {first.in_reserve} en reserva, descanso {words.rest(first.rest_s)}"
    )
    assert lines[2] == f"· {first.exercise.cue}"
    assert len(lines) == 2 * len(session.slots) + 2
    assert lines[-1] == words.LEGEND
    assert words.rest(150) == "2:30"
    assert words.rest(60) == "1:00"


def test_a_session_cut_for_today_says_so_and_never_claims_minutes_it_does_not_fit() -> None:
    session = planned(OFF_DAYS).strength.sessions[0]
    half = shortened(session, 30)
    assert half.minutes <= 30
    assert words.session_lines(half, cut_to=30)[0] == (
        f"Sesión de hoy, recortada: cuerpo completo, {half.minutes} minutos."
    )
    # The shortest that makes sense is longer than ten minutes, and that is said.
    least = shortened(session, 10)
    assert least.minutes > 10
    lines = words.session_lines(least, cut_to=10)
    assert lines[0] == f"Sesión de hoy, recortada: cuerpo completo, {least.minutes} minutos."
    assert lines[1] == "Menos que esto no merece la pena: haz lo que te dé tiempo, por orden."


def test_no_day_to_train_on_is_said_and_no_session_is_made_up() -> None:
    never = OFF_DAYS.model_copy(update={"off_day_minutes": 0})
    assert planned(never).strength.sessions == ()
    assert words.plan_lines(never, planned(never)) == list(words.NO_DAYS)


@pytest.mark.parametrize("unclear", list(Unclear))
def test_what_was_not_clear_is_said_with_a_way_of_saying_it(unclear: Unclear) -> None:
    assert words.unclear_lines([unclear, unclear]) == [words.UNCLEAR[unclear]]
    assert "Dímel" in words.UNCLEAR[unclear]


def test_what_is_asked_next_fits_what_is_already_known() -> None:
    # His shifts are known, so only the day they start is asked.
    assert words.question_lines([Topic.CYCLE], awaits_day=True) == [
        "Para seguir necesito saber:",
        f"- {words.QUESTION_START}",
    ]
    assert words.question_lines([Topic.CYCLE])[1] == f"- {words.QUESTIONS[Topic.CYCLE]}"
    assert words.question_lines([]) == []
    waiting = Profile(shifts=Shifts(work_days=4, off_days=4))
    assert words.profile_lines(waiting)[6] == (
        "- Turnos: 4 días de trabajo y 4 libres. Falta el día en que empieza un bloque de trabajo"
    )
    assert words.today_lines(waiting, TODAY, None)[1] == words.QUESTION_START
    chosen = EVERYTHING.model_copy(update={"training_days": 3, "routine": Routine.FULL_BODY})
    assert words.profile_lines(chosen)[-2:] == [
        "- Días de entreno por ciclo: 3",
        "- Rutina: cuerpo completo",
    ]


def test_the_trainers_words_are_words_of_the_bots_list() -> None:
    assert set(WORDS.values()) == set(Word)
    for word in WORDS:
        assert understand(word) is Command.TRAINER
    assert understand("plan") is Command.TRAINER
    assert understand("Rutina") is Command.TRAINER
    # However they are typed.
    assert understand("¡Sí!") is Command.TRAINER
    assert understand("  Deshacer. ") is Command.TRAINER
    assert understand("/hoy") is Command.TRAINER
    # And nothing that the bot already took was taken away from it.
    assert understand("ayuda") is Command.HELP
    assert understand("estado") is Command.STATUS
