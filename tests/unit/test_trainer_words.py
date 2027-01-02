"""What the trainer says: fixed sentences that fit what a reply can carry, with a word
for everything code can put in them (docs/TRAINER.md)."""

import textwrap
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from core.messaging.inbound import Command, understand
from core.messaging.models import MAX_LINE_CHARS, MAX_REPLY_LINES, Reply
from core.trainer import words_es as words
from core.trainer.conditioning import Follows, OwnDay, Stretch, Way, kept
from core.trainer.cycle import day_of
from core.trainer.exercises import BY_ID, Muscle, Pattern
from core.trainer.intent import WORDS, Word
from core.trainer.log import (
    MAX_BOUT_MIN,
    MAX_BOUTS_REPORTED,
    MAX_SETS_REPORTED,
    Bout,
    Day,
    Done,
    Proposal,
)
from core.trainer.measures import Measure, measurement
from core.trainer.models import (
    Area,
    Cycle,
    Equipment,
    Experience,
    Goal,
    Limitation,
    Move,
    Profile,
    Routine,
    Shifts,
    Side,
    Tight,
)
from core.trainer.moves import Offer, Why
from core.trainer.plan import MOST_SLOTS, Kind, Split, shortened
from core.trainer.planning import CyclePlan, cycle_plan
from core.trainer.profile import ASKED_IN_ORDER, Said, Topic, missing
from core.trainer.reading import Unclear
from core.trainer.schedule import SHORTEST_SESSION_MIN
from tests.unit.test_trainer_conditioning import grown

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
# The same person with as many tight muscles as can be kept, and a figure for now.
STRETCHED = OFF_DAYS.model_copy(
    update={
        "tight": (Tight.HIP_FLEXORS, Tight.HAMSTRINGS, Tight.ADDUCTORS),
        "aerobic_week_minutes": 100,
        "aerobic_session_minutes": 20,
    }
)


# And with half an hour of aerobic work on the days he works, which have no lifting.
OWN_DAYS = OFF_DAYS.model_copy(update={"aerobic_work_day_minutes": 30})
# As much as can go wrong with a plan at once, with days of its own for aerobic work.
FULLEST = EVERYTHING.model_copy(
    update={
        "goal": Goal.STRENGTH,
        "equipment": (Equipment.DUMBBELLS,),
        "work_day_minutes": 45,
        "off_day_minutes": 90,
        "limitations": tuple(
            Limitation(area=one) for one in (Area.SHOULDER, Area.KNEE, Area.LOWER_BACK)
        ),
        "training_days": 6,
        "routine": Routine.FULL_BODY,
        "focus": (Muscle.HAMSTRINGS, Muscle.SHOULDERS),
        "tight": (Tight.HIP_FLEXORS, Tight.HAMSTRINGS, Tight.ADDUCTORS),
        "aerobic_work_day_minutes": 30,
        "aerobic_off_day_minutes": 45,
    }
)


RISES = (
    "Sube un 10 % tras cada ciclo en que haces tres cuartas partes o más, hacia los 150 min"
    " semanales que recomienda la OMS."
)
MOVED = Move(day=TODAY, to=TODAY + timedelta(days=5))
CROWDED = Offer(
    move=MOVED, missed=TODAY, kind=Kind.UPPER, running=5, crowded=True, cut_to=45, aerobic_min=30
)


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
    assert set(words.TIGHT) == set(Tight)
    assert set(words.WAYS) == set(Way)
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
        words.bout_lines(
            [Bout(day=TODAY - timedelta(days=5), minutes=MAX_BOUT_MIN)] * MAX_BOUTS_REPORTED,
            TODAY,
            so_far=MAX_BOUT_MIN,
            planned=300,
        ),
        words.undone_bouts_lines([Bout(day=TODAY, minutes=30)], TODAY),
        words.doubt_lines([Topic.CYCLE, Topic.SHIFTS, Topic.TRAINING_DAYS, Measure.WEIGHT]),
        words.unclear_lines(list(Unclear)),
        words.question_lines([Topic.CYCLE], awaits_day=True),
        [words.PLAN_READY, words.PLAN_ADJUSTED],
        words.plan_lines(OFF_DAYS, planned(OFF_DAYS)),
        words.NO_DAYS,
        [words.NO_PLAN_YET, words.REST_DAY, words.SKIPPED_TODAY],
        *(words.session_lines(one) for one in planned(OFF_DAYS).strength.sessions),
        words.session_lines(shortened(planned(OFF_DAYS).strength.sessions[0], 10), cut_to=10),
        # With aerobic work and every stretch he can ask for, at the start and once the
        # sessions are full.
        words.profile_lines(STRETCHED),
        *(
            words.plan_lines(STRETCHED, plan, cycles_done=done)
            for done in (0, 30)
            for plan in [grown(STRETCHED, done)]
            if plan is not None
        ),
        *(
            words.session_lines(session, cut_to=10, follows=follows)
            for session, follows in zip(
                planned(STRETCHED).strength.sessions,
                planned(STRETCHED).conditioning.sessions,
                strict=True,
            )
        ),
        words.doubt_lines([Topic.FOCUS, Topic.TIGHT, Topic.AEROBIC]),
        words.MOVE_GONE,
        words.profile_lines(FULLEST.model_copy(update={"aerobic_days": 2})),
        words.aerobic_day_lines(30),
        words.aerobic_day_lines(5, sore=(Area.KNEE,), cut=True),
        [words.SKIPPED_AEROBIC, words.OWN_DAYS_HOW_LONG],
        # The fullest plan with a week of sessions out of their place, and a session that
        # was moved here and cut, to a day that had aerobic work.
        words.plan_lines(STRETCHED, planned(STRETCHED), moves=(MOVED,) * 4),
        words.plan_lines(FULLEST, planned(FULLEST), moves=(MOVED,) * 4),
        words.session_lines(
            planned(STRETCHED).strength.sessions[0],
            cut_to=10,
            follows=planned(STRETCHED).conditioning.sessions[0],
            planned=TODAY,
            in_its_place=True,
            sore=(Area.KNEE,),
        ),
        *(
            [*words.today_lines(EVERYTHING, TODAY, day_of(CYCLE, TODAY)), *lines]
            for lines in (
                [words.moved_away(MOVED)],
                [words.SKIPPED_TODAY, *words.offer_lines(CROWDED, TODAY)],
                *(words.not_moved_lines(why, TODAY, None, TODAY) for why in Why),
            )
        ),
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


def test_the_plan_says_what_follows_the_lifting_and_where_it_is_going() -> None:
    plan = planned(OFF_DAYS)
    lines = words.plan_lines(OFF_DAYS, plan)
    # A day is told with all its minutes, and how many of them are lifting.
    first = plan.strength.sessions[0].minutes
    assert lines[1] == f"- Día libre 1: cuerpo completo, {first + 11} min, {first} de fuerza"
    assert lines[-7:-2] == [
        "Cardio: 11 min después de las pesas, a ritmo moderado. Unos 38 min semanales.",
        RISES,
        "Para que cuente, apúntalo así: cardio 11.",
        "Parto de cero: si ya haces cardio, dime cuántos minutos a la semana.",
        words.NO_STRETCHING,
    ]
    # Once it has risen he is told with how many cycles, and no longer that it starts from
    # nothing: it goes by what he did.
    for cycles, so_far in ((1, "1 ciclo"), (4, "4 ciclos")):
        risen = told_of(OFF_DAYS, cycles)
        (report,) = [line for line in risen if line.startswith("Para que cuente")]
        assert report.endswith(f" Llevas {so_far}.")
        assert not any(line.startswith("Parto de cero") for line in risen)
    # Once he has said what he does, nothing is assumed and nothing is asked.
    said = OFF_DAYS.model_copy(update={"aerobic_week_minutes": 0})
    assert not any(
        line.startswith("Parto de cero") for line in words.plan_lines(said, planned(said))
    )
    # When his sessions are full that is said, with what is recommended and is not there.
    late = grown(OFF_DAYS, 30)
    assert late is not None
    told = words.plan_lines(OFF_DAYS, late, cycles_done=30)
    assert (
        f"Cardio: {kept(90)} min después de las pesas, a ritmo moderado. Unos 77 min semanales."
        in told
    )
    # The quarter is ours, so he is told it is his to change and what that costs.
    assert told[told.index(words.MORE_AEROBIC) - 1] == (
        "Es el cuarto de la sesión que le toca. La OMS recomienda 150 min semanales."
    )
    rising = ("Sube un 10 %", "Para que cuente", "Parto de cero")
    assert not any(line.startswith(rising) for line in told)
    # Once he has said how much he wants, a full session is full by his own word.
    capped = OFF_DAYS.model_copy(update={"aerobic_session_minutes": 15})
    limit = grown(capped, 30)
    assert limit is not None
    own = words.plan_lines(capped, limit, cycles_done=30)
    assert "Cardio: 15 min después de las pesas, a ritmo moderado. Unos 52 min semanales." in own
    assert "Es el tope por sesión que me has pedido. La OMS recomienda 150 min semanales." in own
    assert words.MORE_AEROBIC not in own
    # And none is told as none, with no word about room.
    without = OFF_DAYS.model_copy(update={"aerobic_session_minutes": 0})
    bare = words.plan_lines(without, planned(without))
    assert words.NO_AEROBIC in bare
    assert not any(line.startswith((*rising, "Es el")) for line in bare)
    assert bare[1].endswith(" min")
    assert words.said(Said(Topic.AEROBIC_SESSION, 45)) == "- cardio por sesión: hasta 45 minutos"
    assert words.said(Said(Topic.AEROBIC_SESSION, 0)) == "- cardio por sesión: ninguno"
    assert "- Cardio por sesión: hasta 15 minutos" in words.profile_lines(capped)
    assert "- Cardio por sesión: ninguno" in words.profile_lines(without)
    # With sessions long enough for all of it, the aim is reached and nothing is said to
    # be rising any more.
    long = OFF_DAYS.model_copy(update={"off_day_minutes": 240, "aerobic_week_minutes": 150})
    assert long.aerobic_session_minutes is None
    reached = words.plan_lines(long, planned(long))
    assert "Con eso estás en los 150 min semanales que recomienda la OMS." in reached
    assert not any(line.startswith((*rising, "Es el")) for line in reached)
    # And sessions too short to keep anything say that they hold none.
    brief = OFF_DAYS.model_copy(update={"off_day_minutes": 24, "tight": (Tight.CALVES,)})
    none = words.plan_lines(brief, planned(brief))
    assert "Cardio: no cabe en sesiones tan cortas. Con más minutos lo añado." in none
    assert "Estiramientos: gemelos no caben en sesiones tan cortas. Con más minutos, sí." in none


def test_the_muscles_he_says_are_tight_are_named_with_how_long_they_are_held() -> None:
    two = OFF_DAYS.model_copy(update={"tight": (Tight.HAMSTRINGS, Tight.HIP_FLEXORS)})
    assert (
        "Estiramientos al final de cada sesión: femorales y flexores de cadera, 30 s por lado."
        in words.plan_lines(two, planned(two))
    )
    later = grown(two, 4)
    assert later is not None
    assert any(
        line.endswith("femorales y flexores de cadera, 2 x 30 s por lado.")
        for line in words.plan_lines(two, later, cycles_done=4)
    )
    assert words.NO_STRETCHING not in words.plan_lines(two, planned(two))
    # Where they do not all fit in a session they take turns, and that is said.
    short = STRETCHED.model_copy(update={"off_day_minutes": 30})
    assert any(
        line == "Estiramientos al final: flexores de cadera, femorales y aductores, los que"
        " quepan en cada sesión, por turnos."
        for line in words.plan_lines(short, planned(short))
    )
    assert words.profile_lines(STRETCHED)[-3:] == [
        "- Cardio que haces ahora: 100 minutos a la semana",
        "- Cardio por sesión: hasta 20 minutos",
        "- Estirar: flexores de cadera, femorales, aductores",
    ]
    assert words.profile_lines(OFF_DAYS.model_copy(update={"aerobic_week_minutes": 0}))[-1] == (
        "- Cardio que haces ahora: nada"
    )
    assert words.said(Said(Topic.TIGHT, Tight.CALVES)) == "- estirar: gemelos"
    assert words.said(Said(Topic.TIGHT, Tight.CALVES, removed=True)) == "- quitar estirar: gemelos"
    assert words.said(Said(Topic.AEROBIC, 90)) == "- cardio que haces ahora: 90 minutos a la semana"
    assert words.said(Said(Topic.AEROBIC, 0)) == "- cardio que haces ahora: nada"
    # More than three at once is said in its own words, like more than two priorities.
    assert words.doubt_lines([Topic.TIGHT]) == [words.TIGHT_THREE]
    assert words.doubt_lines([Topic.FOCUS, Topic.TIGHT]) == [words.FOCUS_TWO, words.TIGHT_THREE]


def test_a_session_ends_with_its_aerobic_work_and_then_its_stretches() -> None:
    session = planned(OFF_DAYS).strength.sessions[0]
    plain = words.session_lines(session)
    follows = Follows(
        aerobic_min=17, stretches=(Stretch(Tight.HAMSTRINGS, 2), Stretch(Tight.CALVES, 2))
    )
    lines = words.session_lines(session, follows=follows)
    whole = session.minutes + 17 + 4
    assert (
        lines[0] == f"Sesión de hoy: cuerpo completo, {whole} minutos, {session.minutes} de fuerza."
    )
    # The lifting is told as it was, and what follows comes after it and before the rest.
    assert lines[1 : len(plain) - 2] == plain[1:-2]
    assert lines[-5:] == [
        "Después, cardio: 17 min a ritmo moderado, un 5 o 6 sobre 10. Vale andar deprisa, bici,"
        " elíptica, remo o correr.",
        "Para acabar, estira sin dolor: femorales y gemelos, 2 x 30 s por lado.",
        words.LEGEND,
        words.LOG_HINT,
        "Apunta los minutos que hagas, así: cardio 17.",
    ]
    # Once he has reported some today, that is what he is told instead.
    did = words.session_lines(session, follows=follows, did=15)
    assert did == [*lines[:-1], "Hoy ya has apuntado 15 min de cardio."]
    assert words.follows_lines(Follows()) == []
    assert words.follows_lines(Follows(stretches=(Stretch(Tight.CHEST, 1),))) == [
        "Para acabar, estira sin dolor: pecho, 30 s por lado."
    ]
    # A session with nothing after it is told as before, with no word about lifting, and
    # one with stretches alone has no aerobic work to report.
    assert plain[0] == f"Sesión de hoy: cuerpo completo, {session.minutes} minutos."
    for other in (Follows(), Follows(stretches=(Stretch(Tight.CHEST, 1),))):
        assert words.session_lines(session, follows=other)[-1] == words.LOG_HINT


def test_the_longest_day_there_can_be_is_told_whole() -> None:
    """A reply is cut at its last line, so a day that did not fit would lose how he
    reports it and nobody would notice."""
    long = STRETCHED.model_copy(
        update={"off_day_minutes": 240, "aerobic_session_minutes": None, "training_days": 2}
    )
    plan = planned(long)
    session = max(plan.strength.sessions, key=lambda one: len(one.slots))
    assert len(session.slots) == MOST_SLOTS
    # Each exercise with the longest line on what he did of it last.
    did = Day(TODAY, Decimal("222.5"), (12,) * MAX_SETS_REPORTED)
    found = {one.exercise.id: Proposal(did, Decimal(225)) for one in session.slots}
    lines = [
        *words.today_lines(long, TODAY, day_of(CYCLE, TODAY)),
        *words.session_lines(
            session,
            found=found,
            follows=plan.conditioning.sessions[0],
            planned=TODAY,
            in_its_place=True,
            sore=(Area.KNEE,),
        ),
    ]
    wrapped = [part for line in lines for part in textwrap.wrap(line, MAX_LINE_CHARS)]
    assert len(wrapped) <= MAX_REPLY_LINES
    assert list(words.fitted(lines)) == wrapped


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
    assert len(lines) == 2 * len(session.slots) + 3
    # How to report what he does comes with every session.
    assert lines[-2:] == [words.LEGEND, words.LOG_HINT]
    assert words.rest(150) == "2:30"
    assert words.rest(60) == "1:00"


def test_an_exercise_he_has_done_shows_what_he_did_and_the_load_for_today() -> None:
    session = planned(OFF_DAYS).strength.sessions[0]
    squat, bench = session.slots[0].exercise, session.slots[1].exercise
    last = Day(date(2026, 12, 20), Decimal("80.00"), (10, 10, 10, 10))
    found = {
        squat.id: Proposal(last, Decimal("85.00")),
        bench.id: Proposal(Day(date(2026, 12, 20), Decimal("62.50"), (8, 8, 7)), Decimal("62.50")),
    }
    lines = words.session_lines(session, found=found)
    assert lines[2] == "· Última vez, 20 dic: 80 kg, series de 10, 10, 10, 10. Hoy sube a 85 kg."
    assert lines[4] == "· Última vez, 20 dic: 62,5 kg, series de 8, 8, 7. Hoy: 62,5 kg."
    # One he has not done yet still shows what to keep in mind.
    assert lines[6] == f"· {session.slots[2].exercise.cue}"
    assert len(lines) == len(words.session_lines(session))
    no_load = Proposal(Day(date(2026, 12, 20), Decimal("0.00"), (40, 35)), Decimal("0.00"))
    assert words.last_time(BY_ID["plank"], no_load) == "· Última vez, 20 dic: 40, 35 s sin peso."


def test_sets_he_reports_are_told_back_with_the_load_they_lead_to() -> None:
    squat = Done(exercise="back_squat", load_kg=Decimal("80.00"), reps=(10, 10, 10, 10))
    pull = Done(exercise="pull_up", load_kg=Decimal("0.00"), reps=(10, 9, 8))
    held = Done(exercise="plank", load_kg=Decimal("0.00"), reps=(45, 40))
    same = Proposal(Day(date(2026, 12, 20), squat.load_kg, squat.reps), Decimal("80.00"))
    more = Proposal(same.last, Decimal("85.00"))
    assert words.done_lines([squat, pull, held], {"back_squat": same}, {"back_squat": 10}) == [
        "Apuntado:",
        "- Sentadilla con barra, 80 kg: 10, 10, 10, 10",
        "  Próxima vez: 80 kg. Sube cuando hagas 10 en todas las series dos sesiones seguidas.",
        "- Dominadas, sin peso: 10, 9, 8",
        "- Plancha, sin peso: 45, 40 s",
    ]
    assert words.done_lines([squat], {"back_squat": more}, {"back_squat": 10})[2] == (
        "  Próxima vez sube a 85 kg: llevas dos sesiones seguidas con 10 en todas las series."
    )
    # With no range to judge it by, only what he did is said.
    assert words.done_lines([squat], {}, {}) == ["Apuntado:", f"- {words.sets_said(squat)}"]
    assert words.undone_sets_lines([pull])[:2] == ["Quitado:", "- Dominadas, sin peso: 10, 9, 8"]
    assert [words.load(Decimal(one)) for one in ("80.00", "82.50", "7.25")] == [
        "80 kg",
        "82,5 kg",
        "7,25 kg",
    ]


def test_what_shows_how_to_report_sets_is_never_folded_in_the_middle_of_its_example() -> None:
    for line in (words.LOG_HINT, words.UNCLEAR[Unclear.SETS], *words.NO_SESSION_TO_NUMBER):
        assert list(words.fitted([line])) == [line]


def test_the_plan_says_how_many_cycles_he_has_trained_once_he_has() -> None:
    plan = planned(OFF_DAYS)
    first = words.plan_lines(OFF_DAYS, plan)
    assert any(line.startswith("Parte de unas 10 series") for line in first)
    later = grown(OFF_DAYS, 4)
    assert later is not None
    told = words.plan_lines(OFF_DAYS, later, cycles_done=4)
    assert any(
        line.startswith("Llevas 4 ciclos entrenados: ahora van unas 12 series") for line in told
    )
    one = words.plan_lines(OFF_DAYS, plan, cycles_done=1)
    assert any(line.startswith("Llevas 1 ciclo entrenado: ") for line in one)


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
    assert understand("Progreso") is Command.TRAINER
    # However they are typed.
    assert understand("¡Sí!") is Command.TRAINER
    assert understand("  Deshacer. ") is Command.TRAINER
    assert understand("/hoy") is Command.TRAINER
    # And nothing that the bot already took was taken away from it.
    assert understand("ayuda") is Command.HELP
    assert understand("estado") is Command.STATUS


def test_a_moved_session_is_told_by_its_days_and_asked_about_before_it_is() -> None:
    assert words.weekday(TODAY) == "viernes 25 dic"
    assert words.said(Said(Topic.MOVE, MOVED)) == (
        "- sesión movida: la del viernes 25 dic pasa al miércoles 30 dic"
    )
    back = Move(day=TODAY, to=TODAY)
    assert words.said(Said(Topic.MOVE, back)) == (
        "- sesión movida: la del viernes 25 dic vuelve a su día"
    )
    plain = replace(CROWDED, running=1, crowded=False, cut_to=None, aerobic_min=0)
    asks = "Contesta sí para moverla o no para dejarla como está. Espero diez minutos."
    assert words.offer_lines(plain, TODAY) == [
        "Puedo pasar la sesión de hoy (torso) al miércoles 30 dic.",
        asks,
        words.OTHER_DAY,
    ]
    # Two days running are said with what the sources say of them, and more than the
    # trainer would choose without it: no source was read for that.
    two = words.offer_lines(replace(plain, running=2), TODAY)
    assert two[1:3] == ["Harías pesas 2 días seguidos.", words.DAYS_RUNNING[1]]
    five = words.offer_lines(CROWDED, TODAY)
    assert five[1:3] == [
        "Harías pesas 5 días seguidos, más de los que yo te pondría.",
        "Ese día tienes 45 minutos, así que iría recortada.",
    ]
    # A day with aerobic work of its own loses it to the session, and that is said first.
    assert five[3] == words.IN_ITS_PLACE_THEN
    assert words.IN_ITS_PLACE_THEN not in words.offer_lines(replace(plain, aerobic_min=0), TODAY)
    assert words.DAYS_RUNNING[1] not in five
    # Seen the day after: the session was yesterday's and can be done today.
    late = replace(plain, move=Move(day=TODAY, to=TODAY + timedelta(days=1)))
    assert words.offer_lines(late, TODAY + timedelta(days=1))[0] == (
        "Puedo pasar la sesión del viernes 25 dic (torso) a hoy."
    )


def test_every_reason_not_to_move_a_session_has_its_words_and_names_the_day() -> None:
    monday = date(2026, 12, 28)
    said = {why: words.not_moved_lines(why, monday, None, TODAY) for why in Why}
    assert all(lines[0].endswith(".") for lines in said.values())
    # What is wrong with a day he named comes with how to name another.
    named = {Why.PAST, Why.TAKEN, Why.NO_TIME, Why.TOO_FAR}
    assert {why for why, lines in said.items() if words.OTHER_DAY in lines} == named
    assert len({lines[0] for lines in said.values()}) == len(Why)
    assert said[Why.NO_SESSION][0].startswith("El lunes 28 dic no te toca entrenar")
    assert words.not_moved_lines(Why.NO_SESSION, TODAY, None, TODAY)[0].startswith("Hoy no te toca")
    assert said[Why.AEROBIC] == [
        "El lunes 28 dic solo toca cardio, y eso no lo paso a otro día: si no puedes, sáltatelo y"
        " sigue con el plan."
    ]
    assert words.not_moved_lines(Why.TAKEN, TODAY, monday, TODAY)[0].startswith(
        "El lunes 28 dic ya tiene una sesión"
    )
    assert words.not_moved_lines(Why.NO_TIME, TODAY, monday, TODAY)[0].startswith(
        "Según tu perfil, el lunes 28 dic no tienes tiempo"
    )


def test_a_plan_with_moved_sessions_is_whole_in_a_reply() -> None:
    plan = planned(STRETCHED)
    told = words.plan_lines(STRETCHED, plan, moves=(MOVED,))
    assert "Sesiones movidas: la del viernes 25 dic pasa al miércoles 30 dic." in told
    assert not any(
        line.startswith("Sesiones movidas") for line in words.plan_lines(STRETCHED, plan)
    )
    # Nothing is cut off the end, with as many as a cycle can hold of them.
    full = words.plan_lines(STRETCHED, plan, moves=(MOVED,) * 4)
    session = words.session_lines(
        plan.strength.sessions[0], follows=plan.conditioning.sessions[0], planned=TODAY
    )
    for done in (0, 1, 5, 9, 14, 30):
        fullest = grown(FULLEST, done)
        assert fullest is not None
        assert fullest.conditioning.days
        told = words.plan_lines(FULLEST, fullest, cycles_done=done, moves=(MOVED,) * 4)
        assert list(words.fitted(told)[-1:]) == textwrap.wrap(told[-1], MAX_LINE_CHARS)[-1:]
    for lines in (full, session):
        last = textwrap.wrap(lines[-1], MAX_LINE_CHARS)
        assert list(words.fitted(lines)[-len(last) :]) == last
    assert session[1] == "Es la sesión del viernes 25 dic, que moviste a hoy."


# Aerobic work on days of its own


def told_of(profile: Profile, cycles_done: int = 0) -> list[str]:
    plan = grown(profile, cycles_done)
    assert plan is not None
    return words.plan_lines(profile, plan, cycles_done=cycles_done)


def test_the_plan_names_the_days_with_aerobic_work_and_says_where_it_is_going() -> None:
    first = told_of(OWN_DAYS)
    # After the sessions, in one line for the days that have the same minutes.
    assert first[5] == "- Días de trabajo 2 y 3: cardio, 22 min"
    assert [line.count("de fuerza") for line in first[1:5]] == [0] * 4
    start = first.index(
        "Cardio: 22 min en 2 días sin pesas, a ritmo moderado. Unos 38 min semanales."
    )
    assert first[start + 1 : start + 5] == [
        RISES,
        # With the minutes of a day of its own, which is where he does it now.
        "Para que cuente, apúntalo así: cardio 22.",
        "Según suba irá a más días sin pesas y, si no cabe, después de las pesas.",
        "Parto de cero: si ya haces cardio, dime cuántos minutos a la semana.",
    ]
    rest = "Dejo 1 día de cada ciclo sin nada para que descanses."
    assert rest not in first
    # With every day he can use in use, the one that is left is told, and why.
    later = told_of(OWN_DAYS, 5)
    assert "- Días de trabajo 2, 3 y 4: cardio, 24 min" in later
    assert "Lo que no quepa en esos días irá después de las pesas." in later
    assert rest in later
    # Then both places hold it, and it is all that is recommended.
    late = told_of(OWN_DAYS, 30)
    assert (
        "Cardio: 30 min en 3 días sin pesas y 20 min después de las pesas, a ritmo moderado."
        " Unos 148 min semanales." in late
    )
    assert "Con eso estás en los 150 min semanales que recomienda la OMS." in late
    assert not any(line.startswith(("Según suba", "Lo que no quepa")) for line in late)
    # On the way there, not every session has some.
    assert any(
        "30 min en 3 días sin pesas y 5 min después de las pesas en 3 sesiones," in line
        for line in told_of(OWN_DAYS, 9)
    )
    # What he is shown to report is a day of its own, and not the little after a session.
    assert "Para que cuente, apúntalo así: cardio 30. Llevas 9 ciclos." in told_of(OWN_DAYS, 9)
    # An hour a day holds all of it, so nothing is said to go after the lifting.
    hour = OWN_DAYS.model_copy(update={"aerobic_work_day_minutes": 60})
    assert "Según suba irá a más días sin pesas." in told_of(hour)
    assert not any("después de las pesas" in line for line in told_of(hour, 30))


def test_the_days_are_named_as_his_cycle_names_them() -> None:
    week = Cycle(work_days=5, off_days=2, first_work_day=date(2026, 12, 28))
    days = (OwnDay(0, 20), OwnDay(2, 20), OwnDay(5, 40))
    assert words.own_day_lines(days, week) == [
        "- Lunes y miércoles: cardio, 20 min",
        "- Sábado: cardio, 40 min",
    ]
    # In any other cycle, by the kind of day, even with the same minutes.
    assert words.own_day_lines((OwnDay(0, 20), OwnDay(2, 20), OwnDay(5, 20)), CYCLE) == [
        "- Días de trabajo 1 y 3: cardio, 20 min",
        "- Día libre 2: cardio, 20 min",
    ]
    off = (OwnDay(4, 20), OwnDay(6, 20), OwnDay(7, 20))
    assert words.own_day_lines(off, CYCLE) == ["- Días libres 1, 3 y 4: cardio, 20 min"]
    assert words.own_day_lines((), CYCLE) == []


def test_when_there_is_no_room_for_more_he_is_told_what_he_can_change() -> None:
    # With nothing said, both ways are his, and what each costs.
    assert words.MORE_AEROBIC in told_of(OFF_DAYS, 30)
    assert "un día sin pesas" in words.MORE_AEROBIC
    assert "saldrán de la fuerza" in words.MORE_AEROBIC
    # With a figure of his for a session, the other way is what is left to offer.
    capped = OFF_DAYS.model_copy(update={"aerobic_session_minutes": 15})
    assert words.OWN_DAYS_TOO in told_of(capped, 30)
    # Sessions too short for any, the same.
    brief = OFF_DAYS.model_copy(update={"off_day_minutes": SHORTEST_SESSION_MIN + 4})
    lines = told_of(brief)
    assert lines[lines.index(words.NO_ROOM_FOR_AEROBIC) + 1] == words.OWN_DAYS_TOO
    # With days of its own that are full, he is told of both again.
    little = told_of(OWN_DAYS.model_copy(update={"aerobic_work_day_minutes": 20}), 30)
    at = little.index(
        "Es lo que cabe en esos días y en tus sesiones. La OMS recomienda 150 min semanales."
    )
    assert little[at + 1].startswith("Si quieres más, dime más minutos para un día sin pesas, o")
    # And of the days alone, if he wants none in his sessions.
    alone = OWN_DAYS.model_copy(update={"aerobic_session_minutes": 0})
    assert "Es lo que cabe en esos días. La OMS recomienda 150 min semanales." in told_of(alone, 30)
    assert "Si quieres más, dime más minutos para un día sin pesas." in told_of(alone, 30)
    assert words.NO_AEROBIC not in told_of(alone, 30)


def test_what_he_asked_for_and_has_no_day_is_said_with_the_reason() -> None:
    nowhere = "El cardio en días sin pesas no tiene sitio: "
    # Every day off of his holds a session.
    off = OFF_DAYS.model_copy(update={"aerobic_off_day_minutes": 45})
    (taken,) = [line for line in told_of(off) if line.startswith(nowhere)]
    assert "llevan sesión" in taken
    # And then he is not told again that such days are a way to have more.
    assert words.MORE_A_SESSION in told_of(off, 30)
    assert words.MORE_AEROBIC not in told_of(off, 30)
    # The only day left of his week is the one he rests on.
    six = OFF_DAYS.model_copy(
        update={
            "cycle": WEEK,
            "work_day_minutes": 60,
            "training_days": 6,
            "aerobic_work_day_minutes": 30,
            "aerobic_off_day_minutes": 30,
        }
    )
    (rest,) = [line for line in told_of(six) if line.startswith(nowhere)]
    assert rest.endswith("los que te quedan los dejo para que descanses.")
    # He said on how many days and not for how long.
    days = OFF_DAYS.model_copy(update={"aerobic_days": 2})
    assert words.OWN_DAYS_HOW_LONG in told_of(days)
    # Where he asked for nothing, or for none, nothing is missing.
    for none in (OFF_DAYS, OFF_DAYS.model_copy(update={"aerobic_off_day_minutes": 0}), OWN_DAYS):
        plan = planned(none)
        assert words.own_days_missing(none, plan.conditioning.own) == []


def test_a_day_of_aerobic_work_says_how_long_how_hard_and_how() -> None:
    lines = words.aerobic_day_lines(22)
    assert lines == [
        "Hoy no hay pesas. Toca cardio: 22 min a ritmo moderado, un 5 o 6 sobre 10. A ese ritmo"
        " puedes hablar, pero no cantar.",
        "Vale andar deprisa, bici, elíptica, remo o correr.",
        "Si corres, no pases de un 10 % más que tu carrera más larga del último mes. Si no has"
        " corrido, alterna con andar.",
        "Apunta los minutos que hagas, así: cardio 22.",
    ]
    assert words.aerobic_day_lines(22, did=30) == [
        *lines[:-1],
        "Hoy ya has apuntado 30 min de cardio.",
    ]
    # With a sore knee he is told of nothing that loads it, and nothing of running.
    knee = words.aerobic_day_lines(22, sore=(Area.KNEE,))
    assert knee[1:] == [
        "Por lo que te molesta, mejor andar deprisa, bici o elíptica, y para si te duele.",
        "Apunta los minutos que hagas, así: cardio 22.",
    ]
    assert not any("corr" in line for line in knee)
    # So is the aerobic work that follows a session.
    (after,) = words.follows_lines(Follows(aerobic_min=12), sore=(Area.KNEE,))
    assert after.endswith(knee[1])
    assert words.ways_line(list(Area)) == "Por lo que te molesta, mejor bici, y para si te duele."
    # On a day with less time it says that it was cut.
    assert words.aerobic_day_lines(15, cut=True)[0].startswith(
        "Hoy no hay pesas. Toca cardio, recortado: 15 min "
    )


def test_aerobic_work_he_reports_is_told_back_with_where_it_leaves_his_cycle() -> None:
    today = Bout(day=TODAY, minutes=30)
    monday = Bout(day=date(2026, 12, 21), minutes=20)
    assert words.bout_lines([today], TODAY, so_far=52, planned=66) == [
        "Apuntado: cardio, 30 min hoy.",
        "Este ciclo llevas 52 de los 66 min de tu plan.",
        words.UNDO_HINT,
    ]
    assert words.bout_lines([monday, today], TODAY, so_far=70, planned=66)[:2] == [
        "Apuntado: cardio, 20 min el lunes 21 dic y 30 min hoy.",
        "Este ciclo llevas 70 min: ya tienes los 66 de tu plan.",
    ]
    # Exactly what the plan has is all of it. With none in his plan there is nothing to
    # set it against, and with no plan, or nothing of this cycle, nothing is said.
    assert "ya tienes los 66" in words.bout_lines([today], TODAY, so_far=66, planned=66)[1]
    assert words.bout_lines([today], TODAY, so_far=30)[1] == "Este ciclo llevas 30 min."
    assert words.bout_lines([monday], TODAY) == [
        "Apuntado: cardio, 20 min el lunes 21 dic.",
        words.UNDO_HINT,
    ]
    assert words.undone_bouts_lines([today], TODAY) == [
        "Quitado: cardio, 30 min hoy.",
        "Sigue guardado como retirado: no se borra y ya no cuenta.",
    ]
    # He is told of the short form wherever he is told what the trainer takes.
    assert any(line.startswith("- cardio 30: ") for line in words.HELP)


def test_a_session_in_the_place_of_aerobic_work_says_so() -> None:
    session = planned(OFF_DAYS).strength.sessions[0]
    lines = words.session_lines(session, planned=TODAY, in_its_place=True)
    assert lines[1:3] == [words.moved_here(TODAY), words.IN_ITS_PLACE]
    assert words.IN_ITS_PLACE not in words.session_lines(session, planned=TODAY)


def test_what_he_said_of_days_with_no_lifting_is_told_back_by_the_kind_of_day() -> None:
    assert words.said(Said(Topic.AEROBIC_WORK_DAY, 30)) == (
        "- cardio en día de trabajo sin pesas: hasta 30 minutos"
    )
    assert words.said(Said(Topic.AEROBIC_OFF_DAY, 0)) == "- cardio en día libre sin pesas: ninguno"
    assert words.said(Said(Topic.AEROBIC_DAYS, 2)) == (
        "- días de cardio sin pesas por ciclo: 2 como mucho"
    )
    assert words.profile_lines(OWN_DAYS)[-1] == (
        "- Cardio en días sin pesas: hasta 30 minutos en día de trabajo"
    )
    both = OWN_DAYS.model_copy(update={"aerobic_off_day_minutes": 0, "aerobic_days": 2})
    assert words.profile_lines(both)[-2:] == [
        "- Cardio en días sin pesas: hasta 30 minutos en día de trabajo y ninguno en día libre",
        "- Días de cardio sin pesas por ciclo: 2 como mucho",
    ]
    assert not any("sin pesas" in line for line in words.profile_lines(OFF_DAYS))
