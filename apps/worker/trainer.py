"""The trainer's desk: what becomes of something the owner tells his trainer
(docs/TRAINER.md, ADR 0009).

It is the one place in the conversation that writes, and it writes only in the trainer's
own tables. A model reads a sentence and answers with a form of numbers and fixed words
(core/trainer/reading.py). Everything after that is code: each number is checked, the
rule of core/trainer/profile.py decides what is taken and what waits for his yes, what is
kept is sealed with the space's key, and the answer is built from fixed sentences.

Nothing here knows about mail, sending or any other part of the system, and a test holds
it to that.
"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

import structlog
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from temporalio.client import Client

from apps.shared.space_config import ConfigFileError
from apps.shared.trainer import Trainer
from apps.worker.messages import WORKFLOW, RunRequest
from core.domain.agent import instance_id
from core.domain.space import Space
from core.domain.task import TaskOrigin
from core.messaging.inbound import plain
from core.messaging.models import Channel, Reply
from core.runtime.state import RunResult
from core.trainer import words_es as words
from core.trainer.cycle import CycleDay, day_of
from core.trainer.intent import WORDS, Word
from core.trainer.measures import WEEK, Measure, Measurement, quick, week_mean
from core.trainer.models import Profile, ProfilePatch, Shifts
from core.trainer.plan import shortened
from core.trainer.planning import cycle_plan, day_in_cycle
from core.trainer.profile import (
    MAX_QUESTIONS,
    Topic,
    asked_about,
    awaits_a_day,
    change,
    confirmed,
    to_ask,
    turned_down,
)
from core.trainer.reading import (
    READ_BUDGET,
    TRAINER_ACTOR,
    TRAINER_AGENT,
    TrainerRead,
    Understood,
    Wants,
    read_trainer,
    trainer_brief,
    understood,
)
from core.trainer.safety import alarm_in
from db import trainer as store
from integrations.crypto.envelope import Envelope, KeyRing

log = structlog.get_logger(__name__)

# How long a run of the reader may take before the desk stops waiting for it.
READ_TIMEOUT_S = 45.0
# How long a change waits for his yes.
PENDING_LIFE = timedelta(minutes=10)
# How long after the trainer asked something a message is read as the answer to it.
ASKED_WINDOW = timedelta(minutes=10)
DAY = timedelta(days=1)


class Claim(StrEnum):
    """What the trainer makes of a message before anybody reads it."""

    NO = "no"
    # It holds a sign of alarm, or it is a measure in the short form.
    SURE = "sure"
    # The trainer asked him something a moment ago. If the message asks for nothing
    # else of the list, it is the answer.
    ASKED = "asked"


class Reading(Protocol):
    async def read(
        self, text: str, *, today: date, waiting_for: Sequence[Topic], shifts: Shifts | None
    ) -> TrainerRead | None:
        """What a sentence states, as the reader's form, or None if it could not be read.
        `shifts` are the ones on record, for a sentence that only says when they start."""
        ...


class ModelTrainerReading:
    """Has a model read a sentence for the trainer. An ordinary run of an agent with no
    tools: its budget, its audit events, its place on the bill and the owner's pause
    switch are those of any other."""

    def __init__(self, *, space: Space, client: Client) -> None:
        self._space = space
        self._client = client

    async def read(
        self, text: str, *, today: date, waiting_for: Sequence[Topic], shifts: Shifts | None
    ) -> TrainerRead | None:
        task_id = uuid4()
        run = RunRequest(
            space=self._space,
            task_id=task_id,
            agent_id=instance_id(TRAINER_AGENT, self._space),
            brief=trainer_brief(text, today=today, waiting_for=waiting_for, shifts=shifts),
            budget=READ_BUDGET,
            origin=TaskOrigin.API,
            requested_by=TRAINER_ACTOR,
            # It arrived over a channel. The run is tainted from its start, as one that
            # reads mail is.
            tainted_brief=True,
        )
        result = await self._client.execute_workflow(
            WORKFLOW,
            run,
            id=str(task_id),
            task_queue=self._space.task_queue,
            result_type=RunResult,
            execution_timeout=timedelta(seconds=READ_TIMEOUT_S),
        )
        return read_trainer(result)


@dataclass(frozen=True, slots=True)
class _Turn:
    """One message of his, and what is needed to deal with it."""

    keys: KeyRing
    channel: Channel
    account: str
    # The message itself, as the record knows it. Every write carries it.
    cause: UUID
    today: date
    now: datetime
    shadow: bool


def _reply(lines: Sequence[str]) -> Reply:
    # What the trainer says may speak of his health, so its words are not written down.
    return Reply(lines=words.fitted(lines), private=True)


def _waiting(user: store.User | None, now: datetime) -> tuple[Topic, ...]:
    """What the trainer asked him for a moment ago, if it did."""
    if user is None or user.asked_at is None or now - user.asked_at > ASKED_WINDOW:
        return ()
    known = {topic.value: topic for topic in Topic}
    return tuple(known[one] for one in user.asked if one in known)


def _where(profile: Profile, today: date) -> CycleDay | None:
    return None if profile.cycle is None else day_of(profile.cycle, today)


def _shifts(profile: Profile) -> Shifts | None:
    """His shifts as they are on record, with or without the day they are counted from."""
    # The ones that wait for their day are the newest he gave.
    if profile.shifts is not None or profile.cycle is None:
        return profile.shifts
    return Shifts(work_days=profile.cycle.work_days, off_days=profile.cycle.off_days)


def _asking(
    profile: Profile, *, before: Profile | None = None
) -> tuple[tuple[Topic, ...], list[str]]:
    """What is still to be asked of him, and the lines that ask it. `before`: what was
    known of him until this message, when the message changed something. With nothing
    left to ask, the lines say what the change did to his plan, if it did anything."""
    ask = to_ask(profile)[:MAX_QUESTIONS]
    if ask:
        return ask, words.question_lines(ask, awaits_day=awaits_a_day(profile))
    if before is None:
        return ask, []
    was, now = cycle_plan(before), cycle_plan(profile)
    if was is None:
        return ask, [words.PLAN_READY]
    # His height, say, changes nothing of it, and then nothing is claimed.
    return ask, [words.PLAN_ADJUSTED] if now != was else []


def _still_missing(profile: Profile) -> list[str]:
    """Why there is no plan yet: what he has still to say."""
    return [words.NO_PLAN_YET, *_asking(profile)[1][1:]]


def _today(profile: Profile, today: date, *, minutes: int | None = None) -> list[str]:
    """Where today falls in his cycle and what he does on it. `minutes`: what he has
    today, when it is not what his days usually give."""
    lines = words.today_lines(profile, today, _where(profile, today))
    place = day_in_cycle(profile, today)
    if place is None:
        return lines
    plan = cycle_plan(profile)
    if plan is None:
        return [*lines, *_still_missing(profile)]
    if not plan.strength.sessions:
        return [*lines, *words.NO_DAYS]
    session = plan.session_at(place)
    if session is None:
        return [*lines, words.REST_DAY]
    if minutes is None or minutes >= session.minutes:
        return [*lines, *words.session_lines(session)]
    if minutes == 0:
        return [*lines, words.SKIPPED_TODAY]
    return [*lines, *words.session_lines(shortened(session, minutes), cut_to=minutes)]


def _plan(profile: Profile) -> list[str]:
    plan = cycle_plan(profile)
    return _still_missing(profile) if plan is None else words.plan_lines(profile, plan)


class TrainerDesk:
    """Deals with what the owner tells his trainer, one message at a time."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        keys: KeyRing | None,
        reader: Reading | None,
        settings: Callable[[], Trainer],
    ) -> None:
        self._space = space
        self._engine = engine
        self._keys = keys
        self._reader = reader
        self._settings = settings

    def _on(self) -> Trainer | None:
        """What the owner decided, read every time, or None while there is no trainer."""
        try:
            settings = self._settings()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("trainer_unreadable", space=self._space.value, problem=str(error))
            return None
        return settings if settings.enabled else None

    async def claims(self, text: str, *, channel: Channel, account: str, now: datetime) -> Claim:
        """Whether a message that is not a word of the list is the trainer's, with no
        model asked whose it is."""
        if alarm_in(text):
            return Claim.SURE
        if self._on() is None:
            return Claim.NO
        if quick(text) is not None:
            return Claim.SURE
        async with self._engine.begin() as conn:
            user = await store.user_of(conn, self._space, channel=channel, account=account)
        return Claim.ASKED if _waiting(user, now) else Claim.NO

    async def answer(
        self, text: str, *, channel: Channel, account: str, cause: UUID, today: date, now: datetime
    ) -> Reply:
        """Deal with one message and give back what to say to it."""
        if alarm_in(text):
            # Before everything else, switched on or not, and with no model in between.
            self._said("alarm", kept=False, shadow=False)
            return _reply(words.ALARM)
        settings = self._on()
        if settings is None:
            return _reply(words.OFF)
        if self._keys is None:
            return _reply(words.NO_KEY)
        turn = _Turn(
            keys=self._keys,
            channel=channel,
            account=account,
            cause=cause,
            today=today,
            now=now,
            shadow=settings.shadow,
        )
        word = WORDS.get(plain(text))
        if word is not None:
            return _reply(await self._word(word, turn))
        stated = quick(text)
        if stated is not None:
            short = Understood(measurements=stated.measurements, doubtful=stated.doubtful)
            return _reply(await self._apply(short, turn, how="short"))
        return _reply(await self._sentence(text, turn))

    def _said(self, how: str, *, kept: bool | None, shadow: bool) -> None:
        # How it was dealt with and, where that is known here, whether anything was kept.
        # Nothing of what he said.
        log.info("trainer_turn", space=self._space.value, how=how, kept=kept, shadow=shadow)

    # What is sealed

    def _seal(self, turn: _Turn, value: BaseModel, *, table: str, record: str) -> Envelope:
        return turn.keys.seal(value.model_dump_json().encode(), table=table, record_id=record)

    async def _user(self, conn: AsyncConnection, turn: _Turn, *, create: bool) -> store.User | None:
        if create and not turn.shadow:
            return await store.ensure_user(
                conn, self._space, channel=turn.channel, account=turn.account, user_id=uuid4()
            )
        return await store.user_of(conn, self._space, channel=turn.channel, account=turn.account)

    async def _profile(
        self, conn: AsyncConnection, turn: _Turn, user: store.User | None
    ) -> tuple[Profile, int]:
        """What is known of him and which version it is. Nothing, and zero, at first."""
        stored = None if user is None else await store.latest_profile(conn, self._space, user.id)
        if user is None or stored is None:
            return Profile(), 0
        opened = turn.keys.open(
            stored.envelope,
            table=store.PROFILES_TABLE,
            record_id=store.profile_record(user.id, stored.version),
        )
        return Profile.model_validate_json(opened), stored.version

    async def _keep_profile(
        self,
        conn: AsyncConnection,
        turn: _Turn,
        user: store.User | None,
        profile: Profile,
        version: int,
    ) -> None:
        if user is None or turn.shadow:
            return
        sealed = self._seal(
            turn,
            profile,
            table=store.PROFILES_TABLE,
            record=store.profile_record(user.id, version),
        )
        await store.add_profile(
            conn, self._space, user_id=user.id, version=version, cause=turn.cause, envelope=sealed
        )

    def _measure(self, turn: _Turn, stored: store.StoredMeasurement) -> Measurement:
        opened = turn.keys.open(
            stored.envelope, table=store.MEASUREMENTS_TABLE, record_id=str(stored.id)
        )
        return Measurement.model_validate_json(opened)

    async def _keep_measures(
        self,
        conn: AsyncConnection,
        turn: _Turn,
        user: store.User | None,
        measures: Sequence[Measurement],
    ) -> tuple[Decimal, int] | None:
        """Keep the measures of one message and give back the week's mean weight, if one
        of them is a weight."""
        kept = user is not None and not turn.shadow
        if user is not None and kept:
            sealed = []
            for one in measures:
                measurement_id = uuid4()
                envelope = self._seal(
                    turn, one, table=store.MEASUREMENTS_TABLE, record=str(measurement_id)
                )
                sealed.append((measurement_id, envelope))
            await store.add_measurements(
                conn, self._space, user_id=user.id, day=turn.today, cause=turn.cause, sealed=sealed
            )
        if not any(one.measure is Measure.WEIGHT for one in measures):
            return None
        # What was just kept is read back with the rest. What was not kept is added by hand.
        points = [
            (turn.today, one.value)
            for one in measures
            if not kept and one.measure is Measure.WEIGHT
        ]
        if user is not None:
            since = turn.today - WEEK + DAY
            for row in await store.measurements_since(conn, self._space, user.id, since=since):
                one = self._measure(turn, row)
                if one.measure is Measure.WEIGHT:
                    points.append((row.day, one.value))
        return week_mean(points, turn.today)

    # A word

    async def _word(self, word: Word, turn: _Turn) -> Sequence[str]:
        async with self._engine.begin() as conn:
            asks_him = word in (Word.HELP, Word.PROFILE, Word.PLAN)
            user = await self._user(conn, turn, create=asks_him)
            profile, version = await self._profile(conn, turn, user)
            lines: list[str]
            if word is Word.TODAY:
                lines = _today(profile, turn.today)
            elif asks_him:
                ask, questions = _asking(profile)
                if word is Word.PLAN:
                    lines = _plan(profile)
                else:
                    lines = list(words.HELP) if word is Word.HELP else words.profile_lines(profile)
                    lines += questions
                await self._asked(conn, turn, user, ask)
            elif word is Word.UNDO:
                lines = await self._undo(conn, turn, user)
            else:
                lines = await self._answered(conn, turn, user, profile, version, word is Word.YES)
        self._said(word.value, kept=None, shadow=turn.shadow)
        return lines

    async def _asked(
        self, conn: AsyncConnection, turn: _Turn, user: store.User | None, ask: Sequence[Topic]
    ) -> None:
        if user is not None and not turn.shadow:
            await store.set_asked(
                conn, self._space, user.id, topics=[one.value for one in ask], now=turn.now
            )

    async def _undo(self, conn: AsyncConnection, turn: _Turn, user: store.User | None) -> list[str]:
        last = [] if user is None else await store.last_measurements(conn, self._space, user.id)
        if not last:
            return list(words.NOTHING_TO_UNDO)
        if not turn.shadow:
            await store.withdraw(conn, self._space, [one.id for one in last], now=turn.now)
        lines = words.undone_lines([self._measure(turn, one) for one in last])
        return [*lines, words.SHADOW] if turn.shadow else lines

    def _asks(self, turn: _Turn, pending: store.StoredPending) -> ProfilePatch:
        opened = turn.keys.open(
            pending.envelope, table=store.PENDING_TABLE, record_id=str(pending.id)
        )
        return ProfilePatch.model_validate_json(opened)

    async def _answered(
        self,
        conn: AsyncConnection,
        turn: _Turn,
        user: store.User | None,
        profile: Profile,
        version: int,
        yes: bool,
    ) -> list[str]:
        """His yes or no to a change that was waiting."""
        pending = None if user is None else await store.pending_of(conn, self._space, user.id)
        if user is None or pending is None:
            return list(words.NOTHING_WAITING)
        lines: list[str]
        if turn.now >= pending.expires_at:
            how, lines = store.EXPIRED, list(words.EXPIRED)
        elif not yes:
            how, lines = store.NO, list(words.REJECTED)
            left = turned_down(profile, self._asks(turn, pending))
            if left != profile:
                await self._keep_profile(conn, turn, user, left, version + 1)
        else:
            asks = self._asks(turn, pending)
            before, profile = profile, confirmed(profile, asks)
            await self._keep_profile(conn, turn, user, profile, version + 1)
            ask, questions = _asking(profile, before=before)
            how = store.YES
            lines = [words.ACCEPTED, *(words.said(one) for one in asked_about(asks))]
            lines += questions
            await self._asked(conn, turn, user, ask)
        if turn.shadow:
            return [*lines, words.SHADOW]
        await store.close_pending(conn, self._space, pending.id, how=how, now=turn.now)
        return lines

    # A sentence

    async def _sentence(self, text: str, turn: _Turn) -> Sequence[str]:
        if self._reader is None:
            return words.NOT_UNDERSTOOD
        async with self._engine.begin() as conn:
            user = await store.user_of(
                conn, self._space, channel=turn.channel, account=turn.account
            )
            profile, _ = await self._profile(conn, turn, user)
        try:
            async with asyncio.timeout(READ_TIMEOUT_S + 5):
                # His shifts go with the sentence, so that one which only says when a
                # block of work starts can be read. They are two small numbers.
                read = await self._reader.read(
                    text,
                    today=turn.today,
                    waiting_for=_waiting(user, turn.now),
                    shifts=_shifts(profile),
                )
        except Exception as error:
            # Only the kind of error. Its text may be a provider's.
            log.error("trainer_not_read", space=self._space.value, error=type(error).__name__)
            read = None
        if read is None:
            self._said("unread", kept=False, shadow=turn.shadow)
            return words.READ_FAILED
        got = understood(read, today=turn.today)
        if got.alarm:
            self._said("alarm", kept=False, shadow=turn.shadow)
            return words.ALARM
        if got.nothing:
            self._said("nothing", kept=False, shadow=turn.shadow)
            return words.NOT_UNDERSTOOD
        return await self._apply(got, turn, how="sentence")

    async def _apply(self, got: Understood, turn: _Turn, *, how: str) -> Sequence[str]:
        """Do what was understood: keep what the rule lets be kept, ask about the rest,
        and say all of it back to him."""
        lines: list[str] = []
        kept = False
        async with self._engine.begin() as conn:
            writes = got.patch is not None or bool(got.measurements)
            user = await self._user(conn, turn, create=writes)
            if writes and not turn.shadow and await store.caused(conn, self._space, turn.cause):
                # This very message was dealt with before, and the worker died on it.
                return words.ALREADY
            profile, version = await self._profile(conn, turn, user)
            ask: tuple[Topic, ...] = ()
            if got.patch is not None:
                result = change(profile, got.patch)
                before = profile
                if result.now != profile:
                    # Also when nothing is told back: shifts that waited and were dropped.
                    profile, kept = result.now, True
                    await self._keep_profile(conn, turn, user, profile, version + 1)
                if result.took:
                    lines += words.took_lines(result.took)
                if result.asks is not None:
                    kept = True
                    await self._keep_pending(conn, turn, user, result.asks)
                    lines += words.asking_lines(result.asking)
                elif result.took:
                    ask, questions = _asking(profile, before=before)
                    lines += questions
                if result.nothing:
                    lines += words.NOTHING_NEW
            if got.measurements:
                kept = True
                mean = await self._keep_measures(conn, turn, user, got.measurements)
                lines += words.measure_lines(got.measurements, mean)
            lines += words.doubt_lines(got.doubtful)
            # What he spoke of and did not make clear is said, never passed over.
            lines += words.unclear_lines(got.unclear)
            if got.minutes_today is not None:
                # Only for today, and nothing of it is kept: his days stay as they were.
                lines += _today(profile, turn.today, minutes=got.minutes_today)
            elif got.wants is Wants.TODAY:
                lines += _today(profile, turn.today)
            elif got.wants is Wants.PLAN:
                lines += _plan(profile)
            elif got.wants is Wants.PROFILE:
                lines += words.profile_lines(profile)
            elif got.wants is Wants.HELP:
                lines += words.HELP
            await self._asked(conn, turn, user, ask)
        if turn.shadow and kept:
            lines.append(words.SHADOW)
        self._said(how, kept=kept, shadow=turn.shadow)
        return lines or words.NOT_UNDERSTOOD

    async def _keep_pending(
        self, conn: AsyncConnection, turn: _Turn, user: store.User | None, asks: ProfilePatch
    ) -> None:
        if user is None or turn.shadow:
            return
        pending_id = uuid4()
        await store.open_pending(
            conn,
            self._space,
            pending_id=pending_id,
            user_id=user.id,
            cause=turn.cause,
            envelope=self._seal(turn, asks, table=store.PENDING_TABLE, record=str(pending_id)),
            now=turn.now,
            expires_at=turn.now + PENDING_LIFE,
        )
