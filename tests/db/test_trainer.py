"""The trainer with a real database, and the model that reads a sentence played by a
fake that answers with the form it is told to (docs/TRAINER.md).

What is held down here: what is kept and what waits for his yes, that a message writes
once, that what is kept cannot be read without the space's key, and that nothing he
tells his trainer is left in the clear in the record of the conversation.
"""

import os
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime, timedelta
from itertools import count
from typing import Any, cast

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.shared.conversation import Conversation
from apps.shared.messaging import Messaging
from apps.shared.space_config import ConfigFileError
from apps.shared.trainer import Trainer
from apps.worker.conversation import Listening
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.messaging import NOT_KEPT, MessagingActivities
from apps.worker.trainer import ASKED_WINDOW, PENDING_LIFE, Claim, TrainerDesk
from core.domain.space import Space
from core.messaging.inbound import HELP_LINES, Command, Incoming
from core.messaging.models import Channel, Message, Reply
from core.messaging.reading import Heard
from core.trainer import words_es as words
from core.trainer.exercises import Exercise
from core.trainer.measures import Measure
from core.trainer.models import Shifts
from core.trainer.moves import Why
from core.trainer.profile import Topic
from core.trainer.reading import TrainerRead, Unclear
from db.engine import create_engine
from db.trainer import rewrap_trainer
from integrations.crypto.envelope import KeyRing, SecretError
from tests.db.conftest import Database
from tests.unit.test_trainer_reading import aerobic, form
from tests.unit.test_trainer_words import RISES

OWN = Space.PERSONAL
STRANGER = "2000000002"
TODAY = date(2026, 12, 25)
NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
TELEGRAM = Channel.TELEGRAM
# Four days of work from the day before today, then four off.
SHIFTS = {"work_days": 4, "off_days": 4}
CYCLE = {"shifts": SHIFTS, "first_work_day": "2026-12-24"}
FIRST_DAY_OFF = date(2026, 12, 28)
WEIGHS_80 = {"measure": "weight", "value": 80, "side": "unsaid"}
USERS = "SELECT count(*) FROM trainer_users WHERE account = $1"
EVERYTHING = {
    "goal": "build_muscle",
    "experience": "intermediate",
    "equipment_add": ["dumbbells", "bench"],
    "work_day_minutes": 20,
    "off_day_minutes": 60,
    "limitations_add": [{"area": "knee", "side": "left"}],
    **CYCLE,
}
# Somebody with a gym who trains on his four days off.
GYM_ON_DAYS_OFF = {
    "goal": "recomposition",
    "experience": "advanced",
    "equipment_add": ["gym"],
    "work_day_minutes": 0,
    "off_day_minutes": 90,
    "no_limitations": True,
    **CYCLE,
}

# The same person with time on a day of work too: he trains on every other day.
GYM_EVERY_DAY = GYM_ON_DAYS_OFF | {"work_day_minutes": 90}


@pytest.fixture
async def engine(database: Database) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database.space_url(OWN))
    yield engine
    await engine.dispose()


@pytest.fixture
async def worker(database: Database) -> AsyncIterator[asyncpg.Connection]:
    conn = await database.connect(OWN.db_role)
    yield conn
    await conn.close()


@pytest.fixture
def account() -> str:
    """An account of its own for each test, so that each has a user of its own."""
    return str(uuid.uuid4().int % 10**15)


def ring(versions: int = 1) -> KeyRing:
    return KeyRing(OWN, {n: os.urandom(32) for n in range(1, versions + 1)})


class Reader:
    """A model that answers with the forms it was given, in order, and remembers what it
    was shown."""

    def __init__(self, *answers: dict[str, Any] | Exception | None) -> None:
        self.answers = list(answers)
        self.shown: list[tuple[str, date, tuple[Topic, ...]]] = []
        # The shifts on record that went with each sentence.
        self.known: list[Shifts | None] = []
        # The exercises of his day that went with each sentence, by their names in code.
        self.sessions: list[tuple[str, ...]] = []

    async def read(
        self,
        text: str,
        *,
        today: date,
        waiting_for: Sequence[Topic],
        shifts: Shifts | None,
        session: Sequence[Exercise],
    ) -> TrainerRead | None:
        self.shown.append((text, today, tuple(waiting_for)))
        self.known.append(shifts)
        self.sessions.append(tuple(one.id for one in session))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return None if answer is None else TrainerRead.model_validate(answer)


class Desk:
    """A trainer's desk and one person writing to it."""

    def __init__(
        self,
        engine: AsyncEngine,
        account: str,
        *answers: dict[str, Any] | Exception | None,
        keys: KeyRing | None = None,
        settings: Trainer | None = None,
        keyless: bool = False,
    ) -> None:
        self.reader = Reader(*answers)
        self.account = account
        self.settings = Trainer(enabled=True, shadow=False) if settings is None else settings
        self.keys = None if keyless else (keys or ring())
        self.desk = TrainerDesk(
            space=OWN,
            engine=engine,
            keys=self.keys,
            reader=self.reader,
            settings=lambda: self.settings,
        )
        self.now = NOW

    async def says(
        self, text: str, *, cause: uuid.UUID | None = None, today: date = TODAY
    ) -> list[str]:
        self.now += timedelta(seconds=20)
        reply = await self.desk.answer(
            text,
            channel=TELEGRAM,
            account=self.account,
            cause=cause or uuid.uuid4(),
            today=today,
            now=self.now,
        )
        # What the trainer says is never written down in the record of what was said.
        assert reply.private
        return list(reply.lines)

    async def claims(self, text: str) -> Claim:
        return await self.desk.claims(text, channel=TELEGRAM, account=self.account, now=self.now)


async def sets_kept(worker: asyncpg.Connection, account: str) -> tuple[int, int]:
    """How many rows of sets an account has, and how many of them he took back."""
    row = await worker.fetchrow(
        "SELECT count(*) AS kept, count(s.withdrawn_at) AS withdrawn FROM trainer_sets s"
        " JOIN trainer_users u ON u.space = s.space AND u.id = s.user_id WHERE u.account = $1",
        account,
    )
    assert row is not None
    return row["kept"], row["withdrawn"]


async def bouts_kept(worker: asyncpg.Connection, account: str) -> list[tuple[date, bool]]:
    """The days of the aerobic work an account reported, and whether each still counts."""
    rows = await worker.fetch(
        "SELECT a.day, a.withdrawn_at IS NULL AS stands FROM trainer_aerobic a"
        " JOIN trainer_users u ON u.space = a.space AND u.id = a.user_id WHERE u.account = $1"
        " ORDER BY a.created_at, a.position",
        account,
    )
    return [(row["day"], row["stands"]) for row in rows]


async def counts(worker: asyncpg.Connection, account: str) -> dict[str, int]:
    """How many rows each of the trainer's tables holds for one account."""
    found = {}
    for table in ("trainer_profiles", "trainer_measurements", "trainer_pending"):
        found[table.removeprefix("trainer_")] = await worker.fetchval(
            f"SELECT count(*) FROM {table} t JOIN trainer_users u"
            " ON u.space = t.space AND u.id = t.user_id WHERE u.account = $1",
            account,
        )
    return found


def lines_of(*parts: Sequence[str]) -> list[str]:
    return list(words.fitted([line for part in parts for line in part]))


# What he tells it about himself


async def test_what_he_tells_it_is_kept_said_back_and_followed_by_what_is_still_missing(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    told = {"goal": "build_muscle", "equipment_add": ["dumbbells"]}
    he = Desk(engine, account, form(told))
    answer = await he.says("quiero ganar músculo y tengo mancuernas")
    assert answer[:3] == [
        "Apuntado en tu perfil:",
        "- objetivo: ganar músculo",
        "- material: mancuernas",
    ]
    # Three questions at most, in the trainer's own order, and only for what is missing.
    assert answer[3] == "Para seguir necesito saber:"
    assert words.fitted([f"- {words.QUESTIONS[Topic.EXPERIENCE]}"])[0] in answer
    assert not any("objetivo" in line and line.startswith("- ¿") for line in answer)
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 0}
    shown = await he.says("perfil")
    assert "- Objetivo: ganar músculo" in shown
    assert "- Material: mancuernas" in shown
    assert "- Experiencia: sin decir" in shown
    # The reader was shown his sentence, today, and that nothing had been asked yet.
    assert he.reader.shown == [("quiero ganar músculo y tengo mancuernas", TODAY, ())]


async def test_each_change_is_a_version_and_the_one_before_is_still_there(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form({"goal": "fitness"}), form({"experience": "beginner"}))
    await he.says("quiero estar en forma")
    await he.says("soy principiante")
    versions = await worker.fetch(
        "SELECT p.version FROM trainer_profiles p JOIN trainer_users u"
        " ON u.id = p.user_id WHERE u.account = $1 ORDER BY p.version",
        account,
    )
    assert [row["version"] for row in versions] == [1, 2]
    # A worker can add a version. It cannot change one or take one away.
    for statement in (
        "UPDATE trainer_profiles SET version = 9",
        "UPDATE trainer_profiles SET ciphertext = ciphertext",
        "UPDATE trainer_profiles SET cause = cause",
        "DELETE FROM trainer_profiles",
        "DELETE FROM trainer_measurements",
        "DELETE FROM trainer_sets",
        "UPDATE trainer_sets SET day = day",
        "UPDATE trainer_sets SET ciphertext = ciphertext",
        "DELETE FROM trainer_aerobic",
        "UPDATE trainer_aerobic SET day = day",
        "UPDATE trainer_aerobic SET ciphertext = ciphertext",
        "DELETE FROM trainer_users",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await worker.execute(statement)


async def test_a_short_answer_after_a_question_is_read_as_the_answer(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(engine, account, form({"goal": "strength"}), form({"experience": "intermediate"}))
    assert await he.claims("intermedio") is Claim.NO
    await he.says("quiero ganar fuerza")
    # The trainer has just asked, so the next thing he writes may be the answer.
    assert await he.claims("intermedio") is Claim.ASKED
    await he.says("intermedio")
    asked = he.reader.shown[1][2]
    assert asked == (Topic.EXPERIENCE, Topic.EQUIPMENT, Topic.WORK_MINUTES)
    # And a while later it is no longer taken for an answer.
    he.now += ASKED_WINDOW + timedelta(minutes=1)
    assert await he.claims("mancuernas") is Claim.NO


async def test_a_change_to_what_he_said_before_waits_for_his_yes(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(EVERYTHING), form({"goal": "lose_fat"}))
    done = await he.says("todo de una vez")
    assert done[-1] == words.PLAN_READY
    asked = await he.says("ahora quiero perder grasa")
    assert asked == lines_of(
        ["Esto cambia algo que ya me habías dicho, así que te lo consulto:"],
        ["- objetivo: perder grasa"],
        ["Contesta sí para aplicarlo o no para dejarlo como estaba. Espero diez minutos."],
    )
    assert "- Objetivo: ganar músculo" in await he.says("perfil")
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 1}
    # The sessions for both goals are the same ones, so nothing is said of his plan.
    assert await he.says("sí") == [words.ACCEPTED, "- objetivo: perder grasa"]
    assert "- Objetivo: perder grasa" in await he.says("perfil")
    assert await counts(worker, account) == {"profiles": 2, "measurements": 0, "pending": 1}
    closed = await worker.fetchval(
        "SELECT closed_as FROM trainer_pending p JOIN trainer_users u ON u.id = p.user_id"
        " WHERE u.account = $1",
        account,
    )
    assert closed == "yes"
    # A yes with nothing waiting changes nothing.
    assert await he.says("sí") == list(words.NOTHING_WAITING)


async def test_a_limit_is_added_at_once_and_lifted_only_with_his_yes(
    engine: AsyncEngine, account: str
) -> None:
    knee = [{"area": "knee", "side": "left"}]
    he = Desk(
        engine,
        account,
        form({"limitations_add": knee}),
        form({"limitations_remove": knee}),
        form({"no_limitations": True}),
    )
    assert await he.says("me duele la rodilla izquierda") == lines_of(
        ["Apuntado en tu perfil:", "- zona que cuidar: rodilla (lado izquierdo)"],
        words.question_lines([Topic.GOAL, Topic.EXPERIENCE, Topic.EQUIPMENT]),
    )
    asked = await he.says("la rodilla ya está bien")
    assert "- quitar zona que cuidar: rodilla (lado izquierdo)" in asked
    assert "- Zonas que cuidar: rodilla (lado izquierdo)" in await he.says("perfil")
    assert await he.says("no") == list(words.REJECTED)
    assert "- Zonas que cuidar: rodilla (lado izquierdo)" in await he.says("perfil")
    # Saying that nothing hurts cannot quietly clear it either.
    again = await he.says("no me duele nada")
    assert "- quitar zona que cuidar: rodilla (lado izquierdo)" in again
    assert await he.says("sí") == lines_of(
        [words.ACCEPTED, "- quitar zona que cuidar: rodilla (lado izquierdo)"],
        words.question_lines([Topic.GOAL, Topic.EXPERIENCE, Topic.EQUIPMENT]),
    )
    assert "- Zonas que cuidar: ninguna" in await he.says("perfil")


async def test_a_yes_that_comes_too_late_changes_nothing(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(EVERYTHING), form({"goal": "lose_fat"}))
    await he.says("todo")
    await he.says("quiero perder grasa")
    he.now += PENDING_LIFE
    assert await he.says("sí") == list(words.EXPIRED)
    assert "- Objetivo: ganar músculo" in await he.says("perfil")
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 1}
    assert await he.says("sí") == list(words.NOTHING_WAITING)


async def test_asking_again_closes_what_was_waiting_before(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine, account, form(EVERYTHING), form({"goal": "lose_fat"}), form({"goal": "strength"})
    )
    await he.says("todo")
    await he.says("quiero perder grasa")
    await he.says("mejor fuerza")
    how = await worker.fetch(
        "SELECT closed_as FROM trainer_pending p JOIN trainer_users u ON u.id = p.user_id"
        " WHERE u.account = $1 ORDER BY p.asked_at",
        account,
    )
    assert [row["closed_as"] for row in how] == ["replaced", None]
    assert (await he.says("sí"))[:2] == [words.ACCEPTED, "- objetivo: ganar fuerza"]


# What he measures


async def test_a_measure_in_the_short_form_is_kept_with_no_model_asked(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account)
    assert await he.claims("peso 80,4") is Claim.SURE
    assert await he.says("peso 80,4") == [
        "Apuntado: peso 80,4 kg.",
        "Tu media de peso de los últimos siete días: 80,4 kg, con 1 día.",
        "Escribe deshacer para quitar lo último.",
    ]
    assert he.reader.shown == []
    assert await counts(worker, account) == {"profiles": 0, "measurements": 1, "pending": 0}


async def test_weight_is_said_back_as_the_mean_of_the_week_and_of_how_many_days(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(engine, account)
    await he.says("peso 82", today=TODAY - timedelta(days=7))
    await he.says("peso 81", today=TODAY - timedelta(days=6))
    await he.says("peso 80,6", today=TODAY - timedelta(days=1))
    await he.says("peso 80,2", today=TODAY - timedelta(days=1))
    answer = await he.says("peso 80, cintura 85")
    # Six days ago, yesterday as one day, and today. Not the day a week ago.
    assert answer == [
        "Apuntado: peso 80,0 kg, cintura 85,0 cm.",
        "Tu media de peso de los últimos siete días: 80,5 kg, con 3 días.",
        "Escribe deshacer para quitar lo último.",
    ]


async def test_a_number_that_cannot_be_the_measure_is_said_and_not_kept(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account)
    assert await he.says("peso 800") == lines_of(words.doubt_lines([Measure.WEIGHT]))
    assert await counts(worker, account) == {"profiles": 0, "measurements": 0, "pending": 0}


async def test_undo_takes_back_the_measures_of_his_last_message_and_keeps_them(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account)
    await he.says("peso 80")
    await he.says("peso 90, cintura 95")
    assert await he.says("deshacer") == lines_of(
        ["Quitado: peso 90,0 kg, cintura 95,0 cm."],
        ["Sigue guardado como retirado: no se borra y ya no cuenta."],
    )
    # The mean no longer counts what was taken back, and the rows are still there.
    again = await he.says("peso 80,4", today=TODAY + timedelta(days=1))
    assert "Tu media de peso de los últimos siete días: 80,2 kg, con 2 días." in again
    kept = await worker.fetch(
        "SELECT withdrawn_at IS NOT NULL AS withdrawn FROM trainer_measurements m"
        " JOIN trainer_users u ON u.id = m.user_id WHERE u.account = $1 ORDER BY m.created_at",
        account,
    )
    assert sorted(row["withdrawn"] for row in kept) == [False, False, True, True]
    await he.says("deshacer")
    await he.says("deshacer")
    assert await he.says("deshacer") == list(words.NOTHING_TO_UNDO)


async def test_a_sentence_can_hold_a_measure_a_fact_about_him_and_a_question(
    engine: AsyncEngine, account: str
) -> None:
    said = form(
        {"limitations_add": [{"area": "lower_back", "side": "unsaid"}], **CYCLE},
        measurements=[{"measure": "weight", "value": 80.4, "side": "unsaid"}],
        wants="today",
    )
    he = Desk(engine, account, said)
    answer = await he.says("hoy peso 80,4, me molesta la lumbar, trabajo 4 y libro 4. ¿qué toca?")
    assert "- zona que cuidar: zona lumbar" in answer
    assert "Apuntado: peso 80,4 kg." in answer
    assert "Hoy, 25 dic, es tu día de trabajo 2 de 4." in answer


# His plan


async def test_his_plan_is_made_from_what_he_told_and_nothing_of_it_is_kept(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF))
    assert (await he.says("todo de una vez"))[-1] == words.PLAN_READY
    plan = await he.says("plan")
    assert plan[0] == "Tu plan para cada ciclo de 8 días: cuerpo completo, 4 sesiones."
    assert [line.split(",")[0] for line in plan if line.startswith("- ")] == [
        f"- Día libre {number}: cuerpo completo" for number in (1, 2, 3, 4)
    ]
    # His four days off are days running, and the plan says what it does about that.
    assert set(words.DAYS_RUNNING) <= set(plan)
    assert await he.says("rutina") == plan
    # Asked for twice, it is the same plan. And it is worked out, not stored.
    assert await he.says("plan") == plan
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 0}
    assert he.reader.shown == [("todo de una vez", TODAY, ())]


async def test_a_change_says_that_the_plan_changed_only_when_it_did(
    engine: AsyncEngine, account: str
) -> None:
    shoulder = {"limitations_add": [{"area": "shoulder", "side": "right"}]}
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF), form({"height_cm": 180}), form(shoulder))
    await he.says("todo de una vez")
    before = await he.says("hoy", today=FIRST_DAY_OFF)
    assert await he.says("mido 1,80") == ["Apuntado en tu perfil:", "- altura: 180 cm"]
    assert await he.says("hoy", today=FIRST_DAY_OFF) == before
    assert await he.says("me molesta el hombro derecho") == [
        "Apuntado en tu perfil:",
        "- zona que cuidar: hombro (lado derecho)",
        words.PLAN_ADJUSTED,
    ]
    after = await he.says("hoy", today=FIRST_DAY_OFF)
    assert after != before
    assert not any("Press militar" in line for line in after)


async def test_today_is_the_session_of_the_day_or_a_day_of_rest(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF))
    await he.says("todo de una vez")
    # Today is his second day of work, and he does not train on those.
    assert await he.says("hoy") == ["Hoy, 25 dic, es tu día de trabajo 2 de 4.", words.REST_DAY]
    session = await he.says("hoy", today=FIRST_DAY_OFF)
    assert session[0] == "Hoy, 28 dic, es tu día libre 1 de 4."
    assert session[1].startswith("Sesión de hoy: cuerpo completo, ")
    assert session[2].startswith("1. Sentadilla con barra: ")
    assert session[3].startswith("· ")
    assert session[-3:-1] == [words.LEGEND, words.LOG_HINT]
    # The day after is the whole body again, led by another movement.
    after = await he.says("hoy", today=FIRST_DAY_OFF + timedelta(days=1))
    assert after[1].startswith("Sesión de hoy: cuerpo completo, ")
    assert after[2].startswith("1. Peso muerto rumano: ")
    # Eight days on it is the same day of his cycle and the same session.
    assert (await he.says("hoy", today=FIRST_DAY_OFF + timedelta(days=8)))[1:] == session[1:]


async def test_before_he_has_told_enough_the_plan_says_what_is_missing(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(engine, account, form({"goal": "fitness", **CYCLE}))
    await he.says("quiero estar en forma, trabajo 4 y libro 4 desde ayer")
    missing = [f"- {words.QUESTIONS[topic]}" for topic in (Topic.EXPERIENCE, Topic.EQUIPMENT)]
    plan = await he.says("plan")
    assert plan[0] == words.NO_PLAN_YET
    assert lines_of(missing)[0] in plan
    today = await he.says("hoy")
    assert today[:2] == ["Hoy, 25 dic, es tu día de trabajo 2 de 4.", words.NO_PLAN_YET]
    # Having asked, what he writes next may be the answer.
    assert await he.claims("principiante") is Claim.ASKED


async def test_a_day_with_less_time_gets_a_shorter_session_and_nothing_of_it_is_kept(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(GYM_ON_DAYS_OFF),
        form(minutes_today=30),
        form(minutes_today=0),
        form(minutes_today=240),
    )
    await he.says("todo de una vez")
    usual = await he.says("hoy", today=FIRST_DAY_OFF)
    short = await he.says("hoy solo tengo media hora", today=FIRST_DAY_OFF)
    assert short[0] == usual[0]
    assert short[1].startswith("Sesión de hoy, recortada: cuerpo completo, ")
    # All of it fits the half hour: the lifting, and the aerobic work a day that short
    # keeps, which is less than the day as planned has.
    whole, lifting = (int(part.split()[0]) for part in short[1].split(", ")[-2:])
    assert lifting < whole <= 30
    assert short[-4] == (
        "Después, cardio: 7 min a ritmo moderado, un 5 o 6 sobre 10. Vale andar deprisa, bici,"
        " elíptica, remo o correr."
    )
    assert usual[-4].startswith("Después, cardio: 11 min ")
    assert len(short) < len(usual)
    # A day he cannot train is said, and the plan is as it was.
    assert (await he.says("hoy no puedo ir", today=FIRST_DAY_OFF))[1] == words.SKIPPED_TODAY
    # More time than the session takes is the session as it is.
    assert await he.says("hoy tengo cuatro horas", today=FIRST_DAY_OFF) == usual
    assert await he.says("hoy", today=FIRST_DAY_OFF) == usual
    assert "- Día de trabajo: no entrenas. Día libre: 90 minutos" in await he.says("perfil")
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 0}


# A session he cannot do on its day


async def test_a_session_he_misses_goes_to_another_day_only_with_his_yes(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_EVERY_DAY), form(minutes_today=0), form(minutes_today=0))
    await he.says("todo de una vez")
    today, tomorrow = FIRST_DAY_OFF, FIRST_DAY_OFF + timedelta(days=1)
    usual, plan = await he.says("hoy", today=today), await he.says("plan", today=today)
    assert usual[1].startswith("Sesión de hoy: ")
    asked = await he.says("hoy no puedo entrenar", today=today)
    assert asked[:3] == [
        "Hoy, 28 dic, es tu día libre 1 de 4.",
        words.SKIPPED_TODAY,
        "Puedo pasar la sesión de hoy (cuerpo completo) al martes 29 dic.",
    ]
    assert asked[-1] == words.OTHER_DAY
    # Nothing has changed until he says so, and a no leaves it all as it was.
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 1}
    assert await he.says("no", today=today) == list(words.REJECTED)
    assert await he.says("hoy", today=today) == usual
    # Asked again, and yes.
    assert await he.says("hoy no puedo entrenar", today=today) == asked
    assert await he.says("sí", today=today) == [
        words.ACCEPTED,
        "- sesión movida: la del lunes 28 dic pasa al martes 29 dic",
    ]
    assert await counts(worker, account) == {"profiles": 2, "measurements": 0, "pending": 2}
    assert (await he.says("hoy", today=today))[1] == (
        "Hoy no te toca entrenar: la sesión de hoy va el martes 29 dic."
    )
    # The next day holds the very same session, and says whose it is.
    moved = await he.says("hoy", today=tomorrow)
    assert moved[1] == usual[1]
    assert moved[2] == "Es la sesión del lunes 28 dic, que moviste a hoy."
    assert moved[3:] == usual[2:]
    # What he does of it is told by the places it has there.
    assert (await he.says("1 60 8 8 8", today=tomorrow))[0] == "Apuntado:"
    # The plan is the same plan, with the one session out of its place while it matters.
    line = "Sesiones movidas: la del lunes 28 dic pasa al martes 29 dic."
    assert line in await he.says("plan", today=tomorrow)
    later = await he.says("plan", today=tomorrow + timedelta(days=1))
    assert line not in later
    assert later == plan
    assert (await he.says("hoy", today=today + timedelta(days=8)))[1] == usual[1]


async def test_a_day_he_missed_or_will_miss_is_told_by_its_date_and_he_can_name_the_other(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(GYM_EVERY_DAY),
        form(missed_day="2026-12-28"),
        form(missed_day="2026-12-30", move_to="2026-12-31"),
        form(missed_day="2026-12-31", move_to="2026-12-30"),
        form(missed_day="2026-12-30", move_to="2027-01-01"),
        form(missed_day="2026-12-29"),
    )
    await he.says("todo de una vez")
    tuesday = FIRST_DAY_OFF + timedelta(days=1)
    late = await he.says("ayer no entrené", today=tuesday)
    assert late[0] == "Puedo pasar la sesión del lunes 28 dic (cuerpo completo) a hoy."
    # Another day he asks for closes what was waiting, and is what his yes is for.
    named = await he.says("mueve la sesión del miércoles al jueves", today=tuesday)
    assert named[0] == "Puedo pasar la sesión del miércoles 30 dic (cuerpo completo) al jueves" + (
        " 31 dic."
    )
    assert (await he.says("sí", today=tuesday))[1].endswith("pasa al jueves 31 dic")
    # Yesterday's was not moved: he let that one go.
    assert (await he.says("hoy", today=tuesday))[1] == words.REST_DAY
    # And it can go back to where it was, which leaves nothing moved.
    await he.says("al final déjala el miércoles", today=tuesday)
    assert (await he.says("sí", today=tuesday))[1].endswith("miércoles 30 dic vuelve a su día")
    assert not any("movidas" in line for line in await he.says("plan", today=tuesday))
    # A day that holds a session takes no other, and one with none has nothing to move.
    assert (await he.says("mejor el viernes", today=tuesday))[0].startswith(
        "El viernes 1 ene ya tiene una sesión"
    )
    assert (await he.says("hoy no voy", today=tuesday))[0].startswith("Hoy no te toca entrenar")


async def test_a_day_with_sets_reported_is_done_and_not_missed(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_EVERY_DAY), form(missed_day="2026-12-28"))
    await he.says("todo de una vez")
    await he.says("1 60 8 8 8", today=FIRST_DAY_OFF)
    told = await he.says("ayer no entrené", today=FIRST_DAY_OFF + timedelta(days=1))
    assert told[0].startswith("El lunes 28 dic apuntaste series")
    assert (await counts(worker, account))["pending"] == 0


async def test_when_there_is_no_day_for_it_that_is_said_and_nothing_waits(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF), form(minutes_today=0), form(minutes_today=0))
    await he.says("todo de una vez")
    told = await he.says("hoy no puedo ir", today=FIRST_DAY_OFF)
    assert told == lines_of(
        ["Hoy, 28 dic, es tu día libre 1 de 4.", words.SKIPPED_TODAY],
        words.not_moved_lines(Why.NOWHERE, FIRST_DAY_OFF, None, FIRST_DAY_OFF),
    )
    # A day of rest he cannot train on is a day of rest, and there is nothing to add.
    assert await he.says("hoy no puedo ir") == [
        "Hoy, 25 dic, es tu día de trabajo 2 de 4.",
        words.REST_DAY,
    ]
    assert (await counts(worker, account))["pending"] == 0


async def test_a_session_is_moved_by_the_plan_he_has_and_one_thing_waits_at_a_time(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(GYM_EVERY_DAY),
        # Another goal waits for his yes, so the session does not wait beside it.
        form({"goal": "strength"}, minutes_today=0),
        # What fills in or adjusts is taken first, and the session goes by it.
        form({"work_day_minutes": 0, "training_days": 3}, minutes_today=0),
        form(minutes_today=0),
        form({"off_day_minutes": 0, "work_day_minutes": 90}),
    )
    await he.says("todo de una vez")
    both = await he.says("ahora quiero fuerza, y hoy no puedo", today=FIRST_DAY_OFF)
    assert "- objetivo: ganar fuerza" in both
    waits = words.not_moved_lines(Why.WAITS, FIRST_DAY_OFF, None, FIRST_DAY_OFF)
    assert both[-1:] == lines_of(waits)[-1:]
    accepted = [words.ACCEPTED, "- objetivo: ganar fuerza", words.PLAN_ADJUSTED]
    assert await he.says("sí", today=FIRST_DAY_OFF) == accepted
    # Three sessions in four days off leave one free, and none on a day of work.
    three = await he.says("los días de trabajo no entreno, tres días", today=FIRST_DAY_OFF)
    assert "Apuntado en tu perfil:" in three
    (asked,) = [line for line in three if line.startswith("Puedo pasar ")]
    assert asked.startswith("Puedo pasar la sesión de hoy (cuerpo completo) al ")
    # Then his life changes before he answers, and the yes finds no day to put it on.
    await he.says("hoy no puedo", today=FIRST_DAY_OFF)
    await he.says("libro sin tiempo", today=FIRST_DAY_OFF)
    assert await he.says("sí", today=FIRST_DAY_OFF) == list(words.MOVE_GONE)
    assert await he.says("sí", today=FIRST_DAY_OFF) == list(words.NOTHING_WAITING)


async def test_a_missed_session_before_there_is_a_plan_asks_for_what_is_missing(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(missed_day="2026-12-28"), form({"goal": "fitness"}))
    told = await he.says("el lunes no puedo entrenar")
    assert told[0] == words.NO_PLAN_YET
    assert await worker.fetchval(USERS, account) == 0


async def test_in_shadow_a_move_is_offered_and_nothing_waits_for_a_yes(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    keys = ring()
    he = Desk(engine, account, form(GYM_EVERY_DAY), keys=keys)
    await he.says("todo de una vez")
    shadow = Desk(
        engine,
        account,
        form(minutes_today=0),
        keys=keys,
        settings=Trainer(enabled=True, shadow=True),
    )
    told = await shadow.says("hoy no puedo", today=FIRST_DAY_OFF)
    assert any(line.startswith("Puedo pasar la sesión de hoy") for line in told)
    assert told[-1] == words.SHADOW
    assert await shadow.says("sí", today=FIRST_DAY_OFF) == list(words.NOTHING_WAITING)
    assert (await counts(worker, account))["profiles"] == 1


async def test_what_a_sentence_left_unclear_is_said_and_never_passed_over(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    told = form({"experience": "advanced"}, unclear=["minutes", "shifts"])
    he = Desk(engine, account, told, form(unclear=["minutes"]))
    answer = await he.says("soy avanzado, entre 75 y 90 min cada 4 días")
    assert answer[:2] == ["Apuntado en tu perfil:", "- experiencia: avanzado"]
    # What it caught is kept, and what it did not is told with a way of saying it.
    for one in (Unclear.MINUTES, Unclear.SHIFTS):
        assert lines_of([words.UNCLEAR[one]])[0] in answer
    assert await he.says("75 y 90") == lines_of([words.UNCLEAR[Unclear.MINUTES]])
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 0}


async def test_shifts_said_without_their_first_day_wait_for_it_and_only_it_is_asked(
    engine: AsyncEngine, account: str
) -> None:
    rest = {key: value for key, value in GYM_ON_DAYS_OFF.items() if key != "first_work_day"}
    he = Desk(engine, account, form(rest), form({"first_work_day": "2026-12-24"}))
    first = await he.says("libro 4 y trabajo 4, gimnasio, avanzado, 90 minutos los libres")
    assert "- turnos: 4 días de trabajo y 4 libres" in first
    assert first[-2:] == lines_of(["Para seguir necesito saber:", f"- {words.QUESTION_START}"])[-2:]
    assert (await he.says("plan"))[0] == words.NO_PLAN_YET
    done = await he.says("empecé a trabajar ayer")
    # The reader was given the shifts on record, to work the day out from them.
    assert he.reader.known == [None, Shifts(work_days=4, off_days=4)]
    assert done == lines_of(
        ["Apuntado en tu perfil:"],
        ["- turnos: 4 días de trabajo y 4 libres, contando desde el 24 dic"],
        [words.PLAN_READY],
    )
    assert (await he.says("plan"))[0].startswith("Tu plan para cada ciclo de 8 días")


async def test_another_job_is_one_sentence_one_yes_and_another_plan(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    """From four days on and four off to Monday to Friday, with an hour on those days."""
    week = {
        "shifts": {"work_days": 5, "off_days": 2},
        "first_work_day": "2026-12-28",
        "work_day_minutes": 60,
    }
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF), form(week))
    await he.says("todo de una vez")
    before = await he.says("plan")
    asked = await he.says("ahora trabajo de lunes a viernes y entre semana tengo una hora")
    assert asked == lines_of(
        ["Apuntado en tu perfil:", "- minutos en día de trabajo: 60 minutos"],
        ["Esto cambia algo que ya me habías dicho, así que te lo consulto:"],
        ["- turnos: 5 días de trabajo y 2 libres, contando desde el 28 dic"],
        ["Contesta sí para aplicarlo o no para dejarlo como estaba. Espero diez minutos."],
    )
    # Until his yes his shifts are the ones he had.
    assert (await he.says("plan"))[0].startswith("Tu plan para cada ciclo de 8 días")
    assert await he.says("sí") == [
        words.ACCEPTED,
        "- turnos: 5 días de trabajo y 2 libres, contando desde el 28 dic",
        words.PLAN_ADJUSTED,
    ]
    after = await he.says("plan")
    assert after != before
    assert after[0] == "Tu plan para cada ciclo de 7 días: cuerpo completo, 4 sesiones."
    assert [line[2:].split(":")[0] for line in after if line.startswith("- ")] == [
        "Martes",
        "Jueves",
        "Sábado",
        "Domingo",
    ]
    # A Tuesday is a session of an hour at most, and a Monday is rest.
    tuesday = await he.says("hoy", today=date(2026, 12, 29))
    assert tuesday[0] == "Hoy, 29 dic, es tu día de trabajo 2 de 5."
    assert int(tuesday[1].split(", ")[-1].split()[0]) <= 60
    assert (await he.says("hoy", today=date(2026, 12, 28)))[1] == words.REST_DAY
    # Nothing else of him was touched, and nothing was set up again.
    profile = await he.says("perfil")
    assert "- Objetivo: perder grasa y ganar músculo a la vez" in profile
    assert "- Material: gimnasio completo" in profile
    assert await counts(worker, account) == {"profiles": 3, "measurements": 0, "pending": 1}


async def test_other_shifts_without_a_day_leave_his_plan_alone_until_the_day_is_said(
    engine: AsyncEngine, account: str
) -> None:
    week = {"shifts": {"work_days": 5, "off_days": 2}}
    he = Desk(
        engine,
        account,
        form(GYM_ON_DAYS_OFF),
        form(week),
        form({"first_work_day": "2026-12-28"}),
        form(week),
        form({"first_work_day": "2026-12-28"}),
    )
    await he.says("todo de una vez")
    before = await he.says("plan")
    told = await he.says("ahora trabajo cinco días y libro dos")
    # Kept, and never counted from the day the old ones were: the day is asked for.
    assert told == lines_of(
        ["Apuntado en tu perfil:", "- turnos: 5 días de trabajo y 2 libres"],
        ["Para seguir necesito saber:", f"- {words.QUESTION_START}"],
    )
    assert await he.says("plan") == before
    assert "- Turnos nuevos, a falta de su primer día: 5 días de trabajo y 2 libres" in (
        await he.says("perfil")
    )
    asked = await he.says("empiezo el lunes")
    assert he.reader.known[-1] == Shifts(work_days=5, off_days=2)
    assert "- turnos: 5 días de trabajo y 2 libres, contando desde el 28 dic" in asked
    # His no leaves everything as it was, and the shifts that waited go with it.
    assert await he.says("no") == list(words.REJECTED)
    assert await he.says("plan") == before
    assert not any("Turnos nuevos" in line for line in await he.says("perfil"))
    # Said again and answered yes, it is his cycle.
    await he.says("ahora trabajo cinco días y libro dos")
    await he.says("empiezo el lunes")
    assert (await he.says("sí"))[-1] == words.PLAN_ADJUSTED
    assert (await he.says("plan"))[0].startswith("Tu plan para cada ciclo de 7 días")


async def test_the_routine_and_the_days_he_asks_for_change_the_plan_at_once(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(GYM_ON_DAYS_OFF),
        form({"routine": "full_body"}),
        form({"routine": "upper_lower"}),
        form({"training_days": 3, "routine": "push_pull_legs"}),
        form({}, wants="plan"),
    )
    await he.says("todo de una vez")
    # The routine the trainer chose, asked for by name: kept, and the plan is the same.
    assert await he.says("prefiero cuerpo completo") == [
        "Apuntado en tu perfil:",
        "- rutina: cuerpo completo",
    ]
    assert await he.says("mejor torso y pierna") == [
        "Apuntado en tu perfil:",
        "- rutina: torso y pierna",
        words.PLAN_ADJUSTED,
    ]
    split = await he.says("plan")
    assert split[0] == "Tu plan para cada ciclo de 8 días: torso y pierna, 4 sesiones."
    assert not set(words.DAYS_RUNNING) & set(split)
    await he.says("mejor empuje, tirón y pierna, tres días")
    # Asked for in a sentence, it is the same plan as asked for with the word.
    asked = await he.says("enséñame mi rutina")
    assert asked[0] == "Tu plan para cada ciclo de 8 días: empuje, tirón y pierna, 3 sesiones."
    assert asked == await he.says("plan")


async def test_a_muscle_group_he_wants_to_bring_up_changes_the_plan_until_he_says_to_stop(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(GYM_ON_DAYS_OFF),
        form({"focus_add": ["chest"]}),
        form({"focus_add": ["chest", "back", "glutes"]}),
        form({"focus_remove": ["chest"]}),
    )
    await he.says("todo de una vez")
    before = await he.says("plan")
    assert await he.says("quiero mejorar el pecho") == [
        "Apuntado en tu perfil:",
        "- prioridad: pecho",
        words.PLAN_ADJUSTED,
    ]
    focused = await he.says("plan")
    assert "Prioridad: pecho, con unas 14 series semanales." in focused
    assert "- Prioridad: pecho" in await he.says("perfil")
    # Three at once is no priority: nothing is kept and he is told why.
    assert await he.says("quiero mejorar pecho, espalda y glúteo") == [words.FOCUS_TWO]
    assert await he.says("plan") == focused
    assert await he.says("ya no hace falta priorizar el pecho") == [
        "Apuntado en tu perfil:",
        "- quitar prioridad: pecho",
        words.PLAN_ADJUSTED,
    ]
    assert await he.says("plan") == before
    assert await counts(worker, account) == {"profiles": 3, "measurements": 0, "pending": 0}


# What follows the lifting


async def test_aerobic_work_follows_the_lifting_in_his_plan_and_in_his_day(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF))
    await he.says("todo de una vez")
    plan = await he.says("plan")
    # He has not said what he does now, so it starts as from nothing, and says so.
    assert plan[-7:-2] == [
        "Cardio: 11 min después de las pesas, a ritmo moderado. Unos 38 min semanales.",
        RISES,
        "Para que cuente, apúntalo así: cardio 11.",
        "Parto de cero: si ya haces cardio, dime cuántos minutos a la semana.",
        words.NO_STRETCHING,
    ]
    session = await he.says("hoy", today=FIRST_DAY_OFF)
    whole, lifting = (int(part.split()[0]) for part in session[1].split(", ")[-2:])
    # The lifting was planned for what is left of his ninety minutes.
    assert whole == lifting + 11 <= 90
    assert session[-4].startswith("Después, cardio: 11 min a ritmo moderado, un 5 o 6 sobre 10.")
    assert session[-3:] == [
        words.LEGEND,
        words.LOG_HINT,
        "Apunta los minutos que hagas, así: cardio 11.",
    ]
    # None of it is kept: it is worked out from what he told.
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 0}


async def test_a_tight_muscle_and_what_he_does_now_change_what_follows_at_once(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(GYM_ON_DAYS_OFF),
        form({"tight_add": ["hamstrings", "hip_flexors"]}),
        form(aerobic(week_now=60)),
        form({"tight_add": ["calves", "chest", "lats", "glutes"]}),
        form({"tight_remove": ["hamstrings"]}),
    )
    await he.says("todo de una vez")
    before = await he.says("plan")
    assert await he.says("tengo los isquios y la cadera muy acortados") == [
        "Apuntado en tu perfil:",
        "- estirar: femorales",
        "- estirar: flexores de cadera",
        words.PLAN_ADJUSTED,
    ]
    stretched = await he.says("plan")
    assert (
        "Estiramientos al final de cada sesión: femorales y flexores de cadera, 30 s por lado."
        in stretched
    )
    assert words.NO_STRETCHING not in stretched
    session = await he.says("hoy", today=FIRST_DAY_OFF)
    assert session[-5].startswith("Después, cardio: 11 min ")
    assert session[-4] == (
        "Para acabar, estira sin dolor: femorales y flexores de cadera, 30 s por lado."
    )
    # What he does now is where the aerobic work starts, and nothing is assumed any more.
    assert await he.says("corro una hora a la semana") == [
        "Apuntado en tu perfil:",
        "- cardio que haces ahora: 60 minutos a la semana",
        words.PLAN_ADJUSTED,
    ]
    running = await he.says("plan")
    assert (
        "Cardio: 17 min después de las pesas, a ritmo moderado. Unos 59 min semanales." in running
    )
    assert not any(line.startswith("Parto de cero") for line in running)
    # Four at once are more than can be stretched: nothing is kept and he is told why.
    assert await he.says("estira gemelos, pecho, dorsales y glúteos") == [words.TIGHT_THREE]
    assert await he.says("plan") == running
    assert await he.says("los isquios ya están bien") == [
        "Apuntado en tu perfil:",
        "- quitar estirar: femorales",
        words.PLAN_ADJUSTED,
    ]
    profile = await he.says("perfil")
    assert profile[-2:] == [
        "- Cardio que haces ahora: 60 minutos a la semana",
        "- Estirar: flexores de cadera",
    ]
    assert before != stretched != running
    # Every one of them was taken at once: nothing waited for a yes.
    assert await counts(worker, account) == {"profiles": 4, "measurements": 0, "pending": 0}


async def test_he_can_ask_for_more_aerobic_work_in_a_session_or_for_none(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(GYM_ON_DAYS_OFF),
        form({"off_day_minutes": 120}),
        form(aerobic(session=45)),
        form(aerobic(week_now=150)),
        form(aerobic(session=0)),
    )
    await he.says("todo de una vez")
    longer = await he.says("los días libres tengo 120 minutos")
    assert longer[-1] == words.PLAN_ADJUSTED
    share = await he.says("plan")
    # It is a ceiling and not a jump: the aerobic work still rises from where he is, so
    # while it fits the share that was kept, no session changes and none is said to.
    assert await he.says("quiero 45 minutos de cardio por sesión") == [
        "Apuntado en tu perfil:",
        "- cardio por sesión: hasta 45 minutos",
    ]
    assert await he.says("plan") == share
    # He already does what is recommended, so it starts there: more than the share
    # holds, in the minutes he asked for, and the lifting has what is left of the day.
    assert (await he.says("ya hago 150 minutos de cardio a la semana"))[-1] == words.PLAN_ADJUSTED
    more = await he.says("plan")
    assert any(line.startswith("Cardio: 42 min después de las pesas") for line in more)
    assert "Con eso estás en los 150 min semanales que recomienda la OMS." in more
    session = await he.says("hoy", today=FIRST_DAY_OFF)
    whole, lifting = (int(part.split()[0]) for part in session[1].split(", ")[-2:])
    assert whole == lifting + 42 <= 120
    # None is an answer too: the lifting has the day, and nothing is said about room.
    assert await he.says("no quiero cardio en mis sesiones") == [
        "Apuntado en tu perfil:",
        "- cardio por sesión: ninguno",
        words.PLAN_ADJUSTED,
    ]
    none = await he.says("plan")
    assert words.NO_AEROBIC in none
    assert not any(
        line.startswith("Después, cardio") for line in await he.says("hoy", today=FIRST_DAY_OFF)
    )
    assert await counts(worker, account) == {"profiles": 5, "measurements": 0, "pending": 0}


async def test_he_can_have_aerobic_work_on_the_days_he_does_not_lift(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(GYM_ON_DAYS_OFF),
        form(aerobic(work_day=30)),
        form(minutes_today=15),
        form(minutes_today=0),
        form(missed_day="2026-12-26"),
        form({"limitations_add": [{"area": "knee", "side": "left"}]}),
        form(aerobic(days=0)),
        form(aerobic(work_day=30)),
    )
    await he.says("todo de una vez")
    second, third = TODAY, TODAY + timedelta(days=1)
    assert (await he.says("hoy", today=second))[1] == words.REST_DAY
    # A sentence is enough: it is kept at once, said back, and his plan is another.
    assert await he.says("los días de trabajo puedo hacer 30 minutos de cardio") == [
        "Apuntado en tu perfil:",
        "- cardio en día de trabajo sin pesas: hasta 30 minutos",
        words.PLAN_ADJUSTED,
    ]
    plan = await he.says("plan")
    assert "- Días de trabajo 2 y 3: cardio, 22 min" in plan
    # He lifts on the same days, and as he said before he has no time for it on the others.
    assert [line.split(":")[0] for line in plan if line.startswith("- Día libre")] == [
        f"- Día libre {number}" for number in (1, 2, 3, 4)
    ]
    assert "- Día de trabajo: no entrenas. Día libre: 90 minutos" in await he.says("perfil")
    # The day says what it holds, and the days on either side are days of rest.
    day = await he.says("hoy", today=second)
    assert day == [
        "Hoy, 25 dic, es tu día de trabajo 2 de 4.",
        *lines_of(words.aerobic_day_lines(22)),
    ]
    assert (await he.says("hoy", today=third))[1:] == day[1:]
    for rest in (TODAY - timedelta(days=1), TODAY + timedelta(days=2)):
        assert (await he.says("hoy", today=rest))[1] == words.REST_DAY
    # A session of his has none after it while those days hold it all.
    session = await he.says("hoy", today=FIRST_DAY_OFF)
    assert not any("cardio" in line for line in session)
    # With less time it is cut for today, and a day he cannot is let go and not moved.
    short = await he.says("hoy solo tengo un cuarto de hora", today=second)
    assert short[1:] == lines_of(words.aerobic_day_lines(15, cut=True))
    assert await he.says("hoy no puedo", today=second) == [
        "Hoy, 25 dic, es tu día de trabajo 2 de 4.",
        words.SKIPPED_AEROBIC,
    ]
    later = await he.says("mañana no puedo entrenar", today=second)
    assert later == lines_of(words.not_moved_lines(Why.AEROBIC, third, None, second))
    assert (await counts(worker, account))["pending"] == 0
    assert await he.says("hoy", today=second) == day
    # What hurts changes how he is told to do it, the next time he asks.
    await he.says("me molesta la rodilla", today=second)
    sore = await he.says("hoy", today=second)
    assert sore[0] == day[0]
    assert sore[-2] == (
        "Por lo que te molesta, mejor andar deprisa, bici o elíptica, y para si te duele."
    )
    # And none is one sentence too.
    assert await he.says("al final no quiero cardio los días sin pesas", today=second) == [
        "Apuntado en tu perfil:",
        "- cardio en día de trabajo sin pesas: ninguno",
        "- cardio en día libre sin pesas: ninguno",
        words.PLAN_ADJUSTED,
    ]
    assert (await he.says("hoy", today=second))[1] == words.REST_DAY
    # Minutes are all it takes to have such days again.
    assert words.PLAN_ADJUSTED in await he.says("venga, 30 los de trabajo", today=second)
    assert await he.says("hoy", today=second) == sore
    assert (await counts(worker, account))["measurements"] == 0


async def test_what_he_asks_for_and_cannot_be_placed_is_said_at_once(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        form(aerobic(off_day=45)),
        form(GYM_ON_DAYS_OFF),
        form(aerobic(off_day=40)),
        form(aerobic(off_day=0, days=2)),
        form({"height_cm": 180}),
        form(aerobic(work_day=3)),
        form(unclear=["aerobic"]),
    )
    # Before there is a plan there is nothing to say of it: what is missing is asked.
    early = await he.says("los días libres quiero 45 minutos de cardio")
    assert early[1] == "- cardio en día libre sin pesas: hasta 45 minutos"
    assert not any("no tiene sitio" in line for line in early)
    assert (await he.says("todo de una vez"))[-1] == words.PLAN_READY
    # Every day off of his holds a session, so it goes nowhere. It is kept, and he is told.
    nowhere = await he.says("mejor 40")
    assert nowhere[:2] == [
        "Apuntado en tu perfil:",
        "- cardio en día libre sin pesas: hasta 40 minutos",
    ]
    assert nowhere[2].startswith("El cardio en días sin pesas no tiene sitio: ")
    assert words.PLAN_ADJUSTED not in nowhere
    # A number of days and no minutes: he is asked for them.
    days = await he.says("quiero cardio dos días sin pesas")
    assert days[-2:] == lines_of([words.OWN_DAYS_HOW_LONG])
    # Something else he says is not answered with this again.
    assert await he.says("mido 1,80") == ["Apuntado en tu perfil:", "- altura: 180 cm"]
    # A figure that cannot be right is named and dropped, and a wish with none is asked
    # about in words that show how to say it.
    assert await he.says("3 minutos los días de trabajo") == [
        "No me cuadra el número que me das para: cardio en día de trabajo sin pesas.",
        "No lo he apuntado. Dímelo otra vez si me he equivocado.",
    ]
    assert await he.says("quiero más cardio") == lines_of([words.UNCLEAR[Unclear.AEROBIC]])
    assert await counts(worker, account) == {"profiles": 5, "measurements": 0, "pending": 0}


async def test_a_session_moved_to_a_day_of_aerobic_work_takes_its_place_for_once(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(
        engine,
        account,
        # He lifts on every other day, and two of the days between hold aerobic work.
        form(GYM_EVERY_DAY | aerobic(work_day=30, off_day=30)),
        form(missed_day="2026-12-24", move_to="2026-12-25"),
    )
    await he.says("todo de una vez")
    thursday, friday = TODAY - timedelta(days=1), TODAY
    usual = await he.says("hoy", today=thursday)
    assert usual[1].startswith("Sesión de hoy: cuerpo completo, ")
    own = await he.says("hoy", today=friday)
    assert own[1].startswith("Hoy no hay pesas. Toca cardio: ")
    asked = await he.says("pasa la de hoy a mañana", today=thursday)
    assert asked[0] == "Puedo pasar la sesión de hoy (cuerpo completo) al viernes 25 dic."
    assert words.IN_ITS_PLACE_THEN in asked
    assert (await he.says("sí", today=thursday))[0] == words.ACCEPTED
    moved = await he.says("hoy", today=friday)
    assert moved[1] == usual[1]
    assert moved[2:4] == [
        "Es la sesión del jueves 24 dic, que moviste a hoy.",
        words.IN_ITS_PLACE,
    ]
    assert not any(line.startswith("Hoy no hay pesas") for line in moved)
    # The next time that day comes round it has its aerobic work again.
    again = await he.says("hoy", today=friday + timedelta(days=8))
    assert again[1:] == own[1:]


# What he did


async def test_sets_are_reported_by_the_number_of_the_exercise_and_kept_sealed(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF))
    await he.says("todo de una vez")
    # Read by code: no model is asked, even whose message it is.
    assert await he.claims("1 80 8 8 8 7") is Claim.SURE
    assert await he.says("1 80 8 8 8 7", today=FIRST_DAY_OFF) == [
        "Apuntado:",
        "- Sentadilla con barra, 80 kg: 8, 8, 8, 7",
        "  Próxima vez: 80 kg. Sube cuando hagas 10 en todas las series dos sesiones seguidas.",
    ]
    assert await he.says("7 0 15 14", today=FIRST_DAY_OFF) == [
        "Apuntado:",
        "- Crunch en polea, sin peso: 15, 14",
    ]
    assert await sets_kept(worker, account) == (2, 0)
    assert len(he.reader.shown) == 1
    # A number the session does not have, and a day with no session.
    assert await he.says("12 80 8 8", today=FIRST_DAY_OFF) == words.no_such_number(7)
    assert await he.says("1 80 8 8") == list(words.NO_SESSION_TO_NUMBER)
    assert await he.says("1 900 8 8", today=FIRST_DAY_OFF) == words.unclear_lines([Unclear.SETS])
    assert await sets_kept(worker, account) == (2, 0)
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 0}


async def test_a_number_means_nothing_to_somebody_who_has_no_plan_yet(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account)
    answer = await he.says("1 80 8 8 8 7")
    assert answer[0] == words.NO_PLAN_YET
    assert await sets_kept(worker, account) == (0, 0)


async def test_what_he_did_last_is_shown_under_the_exercise_and_the_load_rises_when_earned(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF))
    await he.says("todo de una vez")
    first = await he.says("hoy", today=FIRST_DAY_OFF)
    assert first[3].startswith("· Baja hasta donde")
    await he.says("1 80 10 10 10 10", today=FIRST_DAY_OFF)
    # The same day of his next cycle: what he did, and the same load.
    again = FIRST_DAY_OFF + timedelta(days=8)
    second = await he.says("hoy", today=again)
    assert second[3] == "· Última vez, 28 dic: 80 kg, series de 10, 10, 10, 10. Hoy: 80 kg."
    # An exercise he has not reported keeps what to keep in mind.
    assert second[5] == first[5]
    earned = await he.says("1 80 10 10 10 10", today=again)
    assert earned[2] == (
        "  Próxima vez sube a 85 kg: llevas dos sesiones seguidas con 10 en todas las series."
    )
    third = await he.says("hoy", today=again + timedelta(days=8))
    assert third[3] == "· Última vez, 5 ene: 80 kg, series de 10, 10, 10, 10. Hoy sube a 85 kg."


async def test_sets_said_in_a_sentence_are_read_with_the_exercises_of_his_day(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    said = form(
        sets=[
            {"exercise": "bench_press", "load_kg": 62.5, "reps": [8, 8, 7]},
            {"exercise": "pull_up", "load_kg": 0, "reps": [10, 9]},
        ]
    )
    wrong = form(sets=[{"exercise": "bench_press", "load_kg": 62.5, "reps": [400]}])
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF), said, wrong, form(unclear=["sets"]))
    await he.says("todo de una vez")
    answer = await he.says("press de banca 62,5 kg 8 8 7 y dominadas 10 y 9", today=FIRST_DAY_OFF)
    assert answer == [
        "Apuntado:",
        "- Press de banca, 62,5 kg: 8, 8, 7",
        "  Próxima vez: 62,5 kg. Sube cuando hagas 10 en todas las series dos sesiones seguidas.",
        "- Dominadas, sin peso: 10, 9",
    ]
    # The reader was given the exercises of that day, which come from the list in code.
    assert he.reader.sessions[0] == ()
    assert he.reader.sessions[1][:3] == ("back_squat", "bench_press", "lat_pulldown")
    assert await sets_kept(worker, account) == (2, 0)
    # A number that cannot be right, and an exercise it could not tell: nothing is kept.
    unclear = lines_of([words.UNCLEAR[Unclear.SETS]])
    assert await he.says("banca 62,5 400 repeticiones", today=FIRST_DAY_OFF) == unclear
    assert await he.says("hice lo de siempre con 60", today=FIRST_DAY_OFF) == unclear
    assert await sets_kept(worker, account) == (2, 0)


async def test_his_progress_is_what_he_reported_set_side_by_side_and_nothing_is_written(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF))
    # Before there is anything of his, and before there is anything to compare.
    assert await he.says("progreso") == [words.NO_PROGRESS]
    await he.says("todo de una vez")
    assert await he.says("progreso", today=FIRST_DAY_OFF) == [words.NO_PROGRESS]
    await he.says("peso 84, cintura 92", today=FIRST_DAY_OFF)
    await he.says("1 80 10 10 10 10", today=FIRST_DAY_OFF)
    await he.says("2 60 8 8 7", today=FIRST_DAY_OFF)
    again = FIRST_DAY_OFF + timedelta(days=8)
    await he.says("peso 83,4", today=again - timedelta(days=1))
    await he.says("1 80 10 10 10 10", today=again)
    # Something he takes back is no part of it.
    await he.says("peso 99", today=again)
    await he.says("deshacer", today=again)
    last = again + timedelta(days=8)
    await he.says("peso 82,8, cintura 90,5", today=last)
    await he.says("1 85 9 8 8", today=last)
    before = (await counts(worker, account), await sets_kept(worker, account))
    assert await he.says("progreso", today=last) == [
        "Tu progreso de las últimas 12 semanas:",
        "Peso: 82,8 kg de media esta semana, con 1 día.",
        "2 semanas antes era 84,0 kg: -1,2 kg, unos -0,6 kg por semana.",
        "Cintura: 90,5 cm el 13 ene. Era 92,0 cm el 28 dic: -1,5 cm.",
        "Cargas, de la primera sesión a la última, con la mejor serie de cada día:",
        "- Sentadilla con barra: de 80 kg x 10 a 85 kg x 9, en 3 sesiones",
        "Hechos un solo día, todavía sin comparación: 1.",
        "Series apuntadas en 3 días de los últimos 28. Llevas 0 ciclos entrenados.",
    ]
    # Asking is free: no model, and nothing kept, changed or taken back.
    assert [shown[0] for shown in he.reader.shown] == ["todo de una vez"]
    assert (await counts(worker, account), await sets_kept(worker, account)) == before
    # What is older than the weeks it looks at is no longer part of it.
    late = await he.says("progreso", today=last + timedelta(days=100))
    assert late == [words.NO_PROGRESS]


async def test_undo_takes_back_the_last_thing_he_reported_whatever_it_was(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF))
    await he.says("todo de una vez")
    await he.says("1 80 8 8 8 7", today=FIRST_DAY_OFF)
    await he.says("peso 80,4", today=FIRST_DAY_OFF)
    await he.says("2 60 8 8 8", today=FIRST_DAY_OFF)
    assert await he.says("deshacer") == [
        "Quitado:",
        "- Press de banca, 60 kg: 8, 8, 8",
        "Sigue guardado como retirado: no se borra y ya no cuenta.",
    ]
    assert (await he.says("deshacer"))[0] == "Quitado: peso 80,4 kg."
    assert (await he.says("deshacer"))[1] == "- Sentadilla con barra, 80 kg: 8, 8, 8, 7"
    assert await he.says("deshacer") == list(words.NOTHING_TO_UNDO)
    # Taken back, they stay and count for nothing.
    assert await sets_kept(worker, account) == (2, 2)
    today = await he.says("hoy", today=FIRST_DAY_OFF + timedelta(days=8))
    assert not any(line.startswith("· Última vez") for line in today)


async def test_the_weekly_sets_rise_with_the_cycles_he_trained_in(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF))
    await he.says("todo de una vez")
    before = await he.says("plan", today=FIRST_DAY_OFF)
    assert any(line.startswith("Parte de unas 10 series") for line in before)
    # Two days of each of his first four cycles, and one day of the fifth.
    for cycle in range(4):
        for day in (0, 1):
            await he.says("1 80 8 8 8", today=FIRST_DAY_OFF + timedelta(days=8 * cycle + day))
    await he.says("1 80 8 8 8", today=FIRST_DAY_OFF + timedelta(days=32))
    # During a cycle only the ones before it count.
    during = await he.says("plan", today=FIRST_DAY_OFF + timedelta(days=25))
    assert any(line.startswith("Llevas 3 ciclos entrenados: ahora van unas 11") for line in during)
    after = await he.says("plan", today=FIRST_DAY_OFF + timedelta(days=41))
    # The fifth had one day, so it does not count.
    assert any(line.startswith("Llevas 4 ciclos entrenados: ahora van unas 12") for line in after)
    assert after != before
    # The aerobic work does not rise with them: it goes by what he did of it, and he has
    # reported none.
    for plan in (before, during, after):
        assert any(line.startswith("Cardio: 11 min ") for line in plan)


async def test_aerobic_work_is_reported_by_its_minutes_and_kept_sealed(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF | aerobic(work_day=30)))
    await he.says("todo de una vez")
    # Read by code: no model is asked, even whose message it is.
    for text in ("cardio 30", "ayer cardio 20 min"):
        assert await he.claims(text) is Claim.SURE
    # Two days of 22 minutes in the eight, which is what his plan starts with.
    assert await he.says("cardio 25") == [
        "Apuntado: cardio, 25 min hoy.",
        "Este ciclo llevas 25 de los 44 min de tu plan.",
        words.UNDO_HINT,
    ]
    yesterday = TODAY - timedelta(days=1)
    assert (await he.says("cardio 20 ayer"))[:2] == [
        "Apuntado: cardio, 20 min el jueves 24 dic.",
        "Este ciclo llevas 45 min: ya tienes los 44 de tu plan.",
    ]
    # The day he names is the day it is kept under, which is what a cycle is told by.
    assert await bouts_kept(worker, account) == [(TODAY, True), (yesterday, True)]
    # Of a day before this cycle there is nothing to say of this one.
    assert await he.says("cardio 15 ayer", today=yesterday) == [
        "Apuntado: cardio, 15 min el miércoles 23 dic.",
        words.UNDO_HINT,
    ]
    # Minutes nobody did are not kept, and he is told how to say it.
    unclear = lines_of([words.UNCLEAR[Unclear.AEROBIC_DONE]])
    for wrong in ("cardio 0", "cardio 2000"):
        assert await he.says(wrong) == unclear
    assert len(await bouts_kept(worker, account)) == 3
    assert len(he.reader.shown) == 1
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 0}


async def test_aerobic_work_can_be_reported_by_somebody_with_no_plan_yet(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account)
    assert await he.says("cardio 30") == ["Apuntado: cardio, 30 min hoy.", words.UNDO_HINT]
    assert await bouts_kept(worker, account) == [(TODAY, True)]


async def test_aerobic_work_said_in_a_sentence_is_read_with_its_day(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    yesterday = TODAY - timedelta(days=1)
    told = [
        {"day": yesterday.isoformat(), "minutes": 40},
        {"day": TODAY.isoformat(), "minutes": 20},
    ]
    he = Desk(
        engine,
        account,
        form(GYM_ON_DAYS_OFF),
        form(aerobic_done=told, wants="plan"),
        form(aerobic_done=[{"day": "2027-12-24", "minutes": 30}]),
        form(unclear=["aerobic_done"]),
    )
    await he.says("todo de una vez")
    answer = await he.says("ayer corrí 40 minutos y hoy he hecho 20 de bici. ¿Y mi plan?")
    assert answer[:2] == [
        "Apuntado: cardio, 40 min el jueves 24 dic y 20 min hoy.",
        "Este ciclo llevas 60 min: ya tienes los 44 de tu plan.",
    ]
    assert answer[3].startswith("Tu plan para cada ciclo")
    # What he did changes nothing of what is known of him.
    assert await bouts_kept(worker, account) == [(yesterday, True), (TODAY, True)]
    assert await counts(worker, account) == {"profiles": 1, "measurements": 0, "pending": 0}
    # A day that has not come and minutes he did not give: nothing is kept, and it is said.
    unclear = lines_of([words.UNCLEAR[Unclear.AEROBIC_DONE]])
    assert await he.says("el año que viene corro 30 minutos") == unclear
    assert await he.says("he salido a correr") == unclear
    assert len(await bouts_kept(worker, account)) == 2


async def test_his_aerobic_minutes_rise_only_after_a_cycle_he_did_them_in(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF | aerobic(work_day=30)))
    await he.says("todo de una vez")
    first = date(2026, 12, 24)

    async def minutes_in(cycle: int) -> str:
        plan = await he.says("plan", today=first + timedelta(days=8 * cycle))
        (told,) = [line for line in plan if line.startswith("Cardio: ")]
        return told.split(" semanales")[0].split("Unos ")[1]

    async def does(cycle: int, *minutes: int) -> None:
        for day, each in enumerate(minutes, start=1):
            await he.says(f"cardio {each}", today=first + timedelta(days=8 * cycle + day))

    assert await minutes_in(0) == "38 min"
    # Lifting earns him none of it, and neither does half of what the plan has.
    for day in (4, 5, 6):
        await he.says("1 80 8 8 8", today=first + timedelta(days=day))
    await does(0, 22)
    assert await minutes_in(1) == "38 min"
    # Three quarters is enough: 33 minutes of the 44 his plan had.
    await does(1, 20, 13)
    assert await minutes_in(2) == "43 min"
    await does(2, 22, 22)
    assert await minutes_in(3) == "47 min"
    plan = await he.says("plan", today=first + timedelta(days=24))
    assert "Para que cuente, apúntalo así: cardio 27. Llevas 2 ciclos." in plan
    # A cycle away takes nothing from him, and three months away start him over.
    assert await minutes_in(5) == "47 min"
    assert await minutes_in(16) == "38 min"


async def test_today_says_how_to_report_his_aerobic_work_and_then_that_he_has(
    engine: AsyncEngine, account: str
) -> None:
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF | aerobic(work_day=30)))
    await he.says("todo de una vez")
    # The second day of work is one of his days of aerobic work.
    assert (await he.says("hoy"))[-1] == "Apunta los minutos que hagas, así: cardio 22."
    await he.says("cardio 10")
    await he.says("cardio 12")
    assert (await he.says("hoy"))[-1] == "Hoy ya has apuntado 22 min de cardio."
    # What he did today is of today.
    tomorrow = await he.says("hoy", today=TODAY + timedelta(days=1))
    assert tomorrow[-1] == "Apunta los minutos que hagas, así: cardio 22."


async def test_aerobic_work_is_taken_back_and_shown_in_his_progress(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    both = form(measurements=[WEIGHS_80], aerobic_done=[{"day": TODAY.isoformat(), "minutes": 50}])
    he = Desk(engine, account, both)
    for week, minutes in enumerate((40, 45, 35)):
        await he.says(f"cardio {minutes}", today=TODAY - timedelta(days=7 * (2 - week)))
    await he.says("peso 80,4")
    await he.says("cardio 300")
    assert await he.says("deshacer") == [
        "Quitado: cardio, 300 min hoy.",
        "Sigue guardado como retirado: no se borra y ya no cuenta.",
    ]
    told = await he.says("progreso")
    assert "Cardio, min por semana (la última es esta): 40, 45, 35." in told
    # Then what he reported before it, whatever it was.
    assert (await he.says("deshacer"))[0] == "Quitado: peso 80,4 kg."
    assert (await he.says("deshacer"))[0] == "Quitado: cardio, 35 min hoy."
    assert [stands for _, stands in await bouts_kept(worker, account)] == [True, True, False, False]
    # Two things of one message are taken back one at a time, and both can be.
    await he.says("peso 80 y 50 minutos de bici")
    assert (await he.says("deshacer"))[0] == "Quitado: cardio, 50 min hoy."
    assert (await he.says("deshacer"))[0] == "Quitado: peso 80,0 kg."
    assert (await he.says("deshacer"))[0] == "Quitado: cardio, 45 min el viernes 18 dic."


async def test_aerobic_work_reported_in_shadow_or_twice_is_kept_never_or_once(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    keys = ring()
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF | aerobic(work_day=30)), keys=keys)
    await he.says("todo de una vez")
    cause = uuid.uuid4()
    await he.says("cardio 30", cause=cause)
    assert await he.says("cardio 30", cause=cause) == list(words.ALREADY)
    assert len(await bouts_kept(worker, account)) == 1
    quiet = Desk(engine, account, keys=keys, settings=Trainer(enabled=True, shadow=True))
    answer = await quiet.says("cardio 10")
    assert answer == [
        "Apuntado: cardio, 10 min hoy.",
        "Este ciclo llevas 40 de los 44 min de tu plan.",
        words.UNDO_HINT,
        words.SHADOW,
    ]
    # And what it says it would take back stays as it was.
    assert (await quiet.says("deshacer"))[-1] == words.SHADOW
    assert await bouts_kept(worker, account) == [(TODAY, True)]


async def test_sets_reported_in_shadow_or_twice_are_kept_never_or_once(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    keys = ring()
    he = Desk(engine, account, form(GYM_ON_DAYS_OFF), keys=keys)
    await he.says("todo de una vez")
    cause = uuid.uuid4()
    await he.says("1 80 8 8 8 7", today=FIRST_DAY_OFF, cause=cause)
    assert await he.says("1 80 8 8 8 7", today=FIRST_DAY_OFF, cause=cause) == list(words.ALREADY)
    assert await sets_kept(worker, account) == (1, 0)
    quiet = Desk(engine, account, keys=keys, settings=Trainer(enabled=True, shadow=True))
    answer = await quiet.says("2 60 8 8 8", today=FIRST_DAY_OFF)
    assert answer[:2] == ["Apuntado:", "- Press de banca, 60 kg: 8, 8, 8"]
    assert answer[-1] == words.SHADOW
    assert await sets_kept(worker, account) == (1, 0)


# A message writes once


async def test_a_message_that_is_dealt_with_twice_writes_once(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    told = form(
        {"goal": "fitness"}, measurements=[{"measure": "weight", "value": 80, "side": "unsaid"}]
    )
    he = Desk(engine, account, told, told)
    cause = uuid.uuid4()
    first = await he.says("quiero estar en forma y peso 80", cause=cause)
    assert first[0] == "Apuntado en tu perfil:"
    assert await he.says("quiero estar en forma y peso 80", cause=cause) == list(words.ALREADY)
    assert await counts(worker, account) == {"profiles": 1, "measurements": 1, "pending": 0}
    short = uuid.uuid4()
    await he.says("cintura 85", cause=short)
    assert await he.says("cintura 85", cause=short) == list(words.ALREADY)
    assert await counts(worker, account) == {"profiles": 1, "measurements": 2, "pending": 0}


# Alarm


async def test_a_sign_of_alarm_is_answered_with_fixed_words_and_nothing_else_happens(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form({"goal": "strength"}, alarm=True))
    # Seen by code: no model is asked.
    assert await he.claims("me duele el pecho cuando entreno") is Claim.SURE
    assert await he.says("me duele el pecho cuando entreno") == lines_of(words.ALARM)
    assert he.reader.shown == []
    # Seen by the model only: the same words, and what else the sentence said is not kept.
    assert await he.says("noto algo raro en el torax al correr") == lines_of(words.ALARM)
    assert len(he.reader.shown) == 1
    assert await counts(worker, account) == {"profiles": 0, "measurements": 0, "pending": 0}


async def test_a_sign_of_alarm_is_answered_even_where_there_is_no_trainer(
    engine: AsyncEngine, account: str
) -> None:
    off = Desk(engine, account, settings=Trainer(enabled=False))
    assert await off.claims("me he desmayado") is Claim.SURE
    assert await off.says("me he desmayado") == lines_of(words.ALARM)
    assert await off.claims("peso 80") is Claim.NO
    assert await off.says("peso 80") == list(words.OFF)
    assert await off.says("hoy") == list(words.OFF)


# What can go wrong


async def test_what_the_model_could_not_read_is_said_plainly_and_nothing_is_kept(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, None, TimeoutError("the provider's own words"), form())
    assert await he.says("quiero ganar músculo") == list(words.READ_FAILED)
    assert await he.says("quiero ganar músculo") == list(words.READ_FAILED)
    assert await he.says("qué tiempo hace") == list(words.NOT_UNDERSTOOD)
    assert await counts(worker, account) == {"profiles": 0, "measurements": 0, "pending": 0}


async def test_in_its_shadow_mode_it_answers_and_keeps_nothing(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, form({"goal": "fitness"}), settings=Trainer(enabled=True))
    answer = await he.says("quiero estar en forma")
    assert answer[:2] == ["Apuntado en tu perfil:", "- objetivo: estar en forma"]
    assert answer[-1] == words.SHADOW
    measured = await he.says("peso 80,4")
    assert measured[0] == "Apuntado: peso 80,4 kg."
    assert measured[-1] == words.SHADOW
    assert "- Objetivo: sin decir" in await he.says("perfil")
    assert await worker.fetchval(USERS, account) == 0


async def test_without_the_spaces_key_it_keeps_nothing_and_says_why(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    he = Desk(engine, account, keyless=True)
    assert await he.says("peso 80,4") == lines_of(words.NO_KEY)
    assert await worker.fetchval(USERS, account) == 0


async def test_a_settings_file_that_cannot_be_read_means_no_trainer(
    engine: AsyncEngine, account: str
) -> None:
    def broken() -> Trainer:
        raise ConfigFileError("spaces/personal/trainer.yaml: enabled: bool_type")

    desk = TrainerDesk(space=OWN, engine=engine, keys=ring(), reader=None, settings=broken)
    reply = await desk.answer(
        "hoy", channel=TELEGRAM, account=account, cause=uuid.uuid4(), today=TODAY, now=NOW
    )
    assert list(reply.lines) == list(words.OFF)
    claim = await desk.claims("peso 80", channel=TELEGRAM, account=account, now=NOW)
    assert claim is Claim.NO


# What is kept cannot be read without the key


async def test_what_is_kept_is_sealed_and_bound_to_its_place(
    engine: AsyncEngine, worker: asyncpg.Connection, superuser: asyncpg.Connection, account: str
) -> None:
    keys = ring()
    lifted = form(sets=[{"exercise": "bench_press", "load_kg": 61.5, "reps": [9, 9, 7]}])
    he = Desk(engine, account, form(EVERYTHING), form({"goal": "lose_fat"}), lifted, keys=keys)
    await he.says("todo")
    await he.says("quiero perder grasa")
    await he.says("peso 80,4, cintura 85")
    await he.says("press de banca 61,5 kg 9 9 7")
    await he.says("cardio 137")
    stored = b""
    for table in (
        "trainer_profiles",
        "trainer_measurements",
        "trainer_pending",
        "trainer_sets",
        "trainer_aerobic",
    ):
        rows = await superuser.fetch(
            f"SELECT t.* FROM {table} t JOIN trainer_users u ON u.id = t.user_id"
            " WHERE u.account = $1",
            account,
        )
        assert rows
        for row in rows:
            stored += b"|".join(str(value).encode() for value in dict(row).values())
            stored += bytes(row["ciphertext"])
    # Nothing he said can be found in what the database holds, by anybody.
    said = (b"build_muscle", b"lose_fat", b"knee", b"80.4", b"weight", b"dumbbells")
    for word in (*said, b"bench_press", b"61.5", b"[9, 9, 7]", b"9,9,7", b"minutes", b":137"):
        assert word not in stored
    # Another key does not open it, and neither does this one for a row that was moved.
    other = Desk(engine, account, keys=ring())
    with pytest.raises(SecretError):
        await other.says("perfil")
    await superuser.execute(
        "UPDATE trainer_profiles p SET ciphertext = m.ciphertext, nonce = m.nonce,"
        " wrapped_key = m.wrapped_key FROM trainer_measurements m, trainer_users u"
        " WHERE u.id = p.user_id AND m.user_id = u.id AND u.account = $1",
        account,
    )
    with pytest.raises(SecretError):
        await he.says("perfil")


async def test_rotating_the_key_rewraps_what_the_trainer_keeps_and_it_still_opens(
    engine: AsyncEngine, superuser: asyncpg.Connection, account: str
) -> None:
    # Rows other tests sealed with keys of their own are not this ring's to rewrap.
    await superuser.execute(
        "TRUNCATE trainer_pending, trainer_measurements, trainer_sets, trainer_aerobic,"
        " trainer_profiles, trainer_users"
    )
    old_key, new_key = os.urandom(32), os.urandom(32)
    old = KeyRing(OWN, {1: old_key})
    lifted = form(sets=[{"exercise": "bench_press", "load_kg": 61.5, "reps": [9, 9, 7]}])
    he = Desk(engine, account, form(EVERYTHING), form({"goal": "lose_fat"}), lifted, keys=old)
    await he.says("todo")
    await he.says("quiero perder grasa")
    await he.says("peso 80,4")
    await he.says("press de banca 61,5 kg 9 9 7")
    await he.says("cardio 30")
    both = KeyRing(OWN, {1: old_key, 2: new_key})
    async with engine.begin() as conn:
        # A profile, a change that waits, a measure, the sets of an exercise and a bout of
        # aerobic work. The second time there is nothing.
        assert await rewrap_trainer(conn, both) == 5
        assert await rewrap_trainer(conn, both) == 0
    only_new = Desk(engine, account, keys=KeyRing(OWN, {2: new_key}))
    assert "- Objetivo: ganar músculo" in await only_new.says("perfil")
    assert (await only_new.says("sí"))[:2] == [words.ACCEPTED, "- objetivo: perder grasa"]
    # The last thing he reported is taken back first, and then the one before it.
    assert (await only_new.says("deshacer"))[0] == "Quitado: cardio, 30 min hoy."
    assert (await only_new.says("deshacer"))[:2] == [
        "Quitado:",
        "- Press de banca, 61,5 kg: 9, 9, 7",
    ]
    assert await only_new.says("deshacer") == lines_of(
        ["Quitado: peso 80,4 kg."], ["Sigue guardado como retirado: no se borra y ya no cuenta."]
    )
    with pytest.raises(SecretError):
        await Desk(engine, account, keys=old).says("perfil")


# Through the conversation


class Phone:
    def __init__(self, owner: str, *batches: Sequence[Incoming]) -> None:
        self.owner = owner
        self.batches = list(batches)
        self.carried: list[Message] = []

    async def receive(self, *, after: int | None, wait_s: int) -> Sequence[Incoming]:
        return self.batches.pop(0) if self.batches else ()

    async def send(self, message: Message, *, to: str) -> str:
        assert to == self.owner
        self.carried.append(message)
        return "1"


class Sorter:
    """The model that says which thing of the list a sentence is for, and whether it tells
    of a sign of alarm."""

    def __init__(self, *answers: Command | Heard | None) -> None:
        self.answers = list(answers)
        self.read_: list[str] = []

    async def read(self, text: str) -> Heard:
        self.read_.append(text)
        answer = self.answers.pop(0)
        return answer if isinstance(answer, Heard) else Heard(answer)


class Canned:
    async def to(self, command: Command) -> Message:
        return Reply(lines=(f"the answer to {command.value}",))


class Clock:
    """A day of its own for each test, far from today, so that no test's messages count
    against another's day or take the place of another's answers."""

    _days = iter(range(1, 10_000))
    # Rising, as a provider's are: messages are dealt with in the order of their numbers.
    _numbers = count(uuid.uuid4().int % 10**12)

    def __init__(self) -> None:
        self.now = datetime(2031, 1, 1, 9, 0, tzinfo=UTC) + timedelta(days=next(self._days))

    def __call__(self) -> datetime:
        return self.now

    def written(self, text: str, *, sender: str) -> Incoming:
        return Incoming(
            update_id=next(self._numbers),
            chat_id=sender,
            sender_id=sender,
            private=True,
            from_a_bot=False,
            sent_at=self.now - timedelta(seconds=3),
            text=text,
        )


def listening(
    engine: AsyncEngine,
    phone: Phone,
    clock: Clock,
    *,
    desk: TrainerDesk | None,
    sorter: Sorter | None = None,
) -> Listening:
    goes = Messaging(enabled=True, to=phone.owner, shadow=False)
    heard = Conversation(enabled=True, shadow=False, sentences=sorter is not None)
    return Listening(
        space=OWN,
        engine=engine,
        listeners={TELEGRAM: phone},
        messaging=MessagingActivities(
            space=OWN,
            engine=engine,
            digests=cast(MailDigestActivities, None),
            channels={TELEGRAM: phone},
            messaging=lambda: goes,
        ),
        answers=Canned(),
        conversation=lambda: heard,
        channel=lambda: goes,
        reader=sorter,
        trainer=desk,
        now=clock,
    )


async def record(worker: asyncpg.Connection, incoming: Incoming) -> tuple[Any, ...]:
    row = await worker.fetchrow(
        "SELECT i.text, i.command, i.outcome, o.text AS answer, o.outcome AS said"
        " FROM inbound_messages i LEFT JOIN outbound_messages o ON o.space = i.space"
        " AND o.kind = 'reply' AND o.covers = i.day AND o.slot = i.seq WHERE i.update_id = $1",
        incoming.update_id,
    )
    assert row is not None
    return tuple(row.values())


async def test_what_he_tells_his_trainer_is_not_left_in_the_clear_in_the_conversation(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    clock = Clock()
    measure = clock.written("peso 80,4", sender=account)
    word = clock.written("perfil", sender=account)
    other = clock.written("news", sender=account)
    phone = Phone(account, [measure, word, other])
    he = Desk(engine, account)
    await listening(engine, phone, clock, desk=he.desk).step()
    first, second, third = phone.carried
    assert isinstance(first, Reply)
    assert first.lines[0] == "Apuntado: peso 80,4 kg."
    assert isinstance(second, Reply)
    assert second.lines[0] == "Lo que sé de ti:"
    # His words are emptied and the answer's are not written down. That there was a
    # message, what it was for and how it ended is still on record.
    assert await record(worker, measure) == (None, "trainer", "answered", NOT_KEPT, "sent")
    assert await record(worker, word) == (None, "trainer", "answered", NOT_KEPT, "sent")
    # Anything else is kept as it always was.
    assert await record(worker, other) == ("news", "news", "answered", "the answer to news", "sent")
    assert third == Reply(lines=("the answer to news",))


async def test_a_sentence_reaches_the_trainer_and_so_does_the_answer_to_its_question(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    clock = Clock()
    sentence = clock.written("quiero ganar músculo", sender=account)
    answer = clock.written("intermedio", sender=account)
    markets = clock.written("cómo cerró la bolsa", sender=account)
    # The sorter says the sentence is the trainer's, that the short answer is nothing of
    # the list, and that the last one asks for the markets.
    sorter = Sorter(Command.TRAINER, None, Command.MARKETS)
    he = Desk(engine, account, form({"goal": "build_muscle"}), form({"experience": "intermediate"}))
    phone = Phone(account, [sentence], [answer, markets])
    loop = listening(engine, phone, clock, desk=he.desk, sorter=sorter)
    await loop.step()
    clock.now += timedelta(minutes=1)
    await loop.step()
    assert sorter.read_ == ["quiero ganar músculo", "intermedio", "cómo cerró la bolsa"]
    # The trainer had just asked, so what named nothing else of the list was its answer,
    # and it was read with what had been asked. What asked for the markets got them.
    assert [shown[0] for shown in he.reader.shown] == ["quiero ganar músculo", "intermedio"]
    assert he.reader.shown[1][2][0] is Topic.EXPERIENCE
    assert (await record(worker, sentence))[:3] == (None, "trainer", "answered")
    assert (await record(worker, answer))[:3] == (None, "trainer", "answered")
    assert (await record(worker, markets))[:4] == (
        "cómo cerró la bolsa",
        "markets",
        "answered",
        "the answer to markets",
    )
    assert "- Experiencia: intermedio" in await he.says("perfil")


async def test_a_sign_of_alarm_the_first_reader_sees_is_answered_at_once(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    """It is for nothing of the list, as somebody writes it who feels like that. So it must
    not hang on whose the sentence is, on there being a trainer, or on his readers."""
    clock = Clock()
    on, off = Desk(engine, account), Desk(engine, account, settings=Trainer(enabled=False))
    for desk in (on.desk, off.desk, None):
        felt = clock.written("se me va la cabeza y todo se pone negro", sender=account)
        # And one that asks for something else in the same breath.
        both = clock.written("me va a estallar el pecho, qué correos hay", sender=account)
        phone = Phone(account, [felt, both])
        sorter = Sorter(Heard(None, alarm=True), Heard(Command.MAIL, alarm=True))
        await listening(engine, phone, clock, desk=desk, sorter=sorter).step()
        assert len(sorter.read_) == 2
        for message, answer in zip((felt, both), phone.carried, strict=True):
            assert isinstance(answer, Reply)
            assert list(answer.lines) == lines_of(words.ALARM)
            # Nothing of it is left in the clear: not what he wrote, and not what he was told.
            assert await record(worker, message) == (None, "trainer", "answered", NOT_KEPT, "sent")
    assert (on.reader.shown, off.reader.shown) == ([], [])


async def test_where_there_is_no_trainer_its_words_say_so_and_the_rest_goes_on(
    engine: AsyncEngine, account: str
) -> None:
    clock = Clock()
    phone = Phone(
        account, [clock.written("hoy", sender=account), clock.written("help", sender=account)]
    )
    await listening(engine, phone, clock, desk=None).step()
    assert phone.carried == [Reply(lines=words.OFF), Reply(lines=("the answer to help",))]
    assert any("trainer (entrenador)" in line for line in HELP_LINES)


async def test_a_trainer_that_breaks_is_said_and_the_listening_goes_on(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    clock = Clock()
    broken = clock.written("perfil", sender=account)
    after = clock.written("help", sender=account)
    # A desk whose key is another's: what is kept of him cannot be opened.
    first = Desk(engine, account, form({"goal": "fitness"}))
    await first.says("quiero estar en forma")
    other = Desk(engine, account, keys=ring())
    phone = Phone(account, [broken, after])
    await listening(engine, phone, clock, desk=other.desk).step()
    assert [type(message) for message in phone.carried] == [Reply, Reply]
    assert phone.carried[1] == Reply(lines=("the answer to help",))
    # Closed as failed, and his words emptied all the same: it was for the trainer.
    assert (await record(worker, broken))[:3] == (None, "trainer", "failed")


async def test_a_stranger_reaches_no_trainer(
    engine: AsyncEngine, worker: asyncpg.Connection, account: str
) -> None:
    clock = Clock()
    phone = Phone(account, [clock.written("peso 80,4", sender=STRANGER)])
    he = Desk(engine, account)
    await listening(engine, phone, clock, desk=he.desk).step()
    assert phone.carried == []
    assert (
        await worker.fetchval("SELECT count(*) FROM trainer_users WHERE account = $1", STRANGER)
        == 0
    )
