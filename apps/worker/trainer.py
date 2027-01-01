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
from collections.abc import Callable, Iterable, Sequence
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
from core.domain.task import RunStatus, TaskOrigin
from core.messaging.inbound import plain
from core.messaging.models import Channel, Reply
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult
from core.trainer import words_es as words
from core.trainer.cycle import CycleDay, day_of
from core.trainer.exercises import BY_ID, Exercise
from core.trainer.intent import WORDS, Word
from core.trainer.log import (
    HISTORY,
    Done,
    Numbered,
    Proposal,
    cycles_trained,
    done,
    history,
    proposal,
    quick_sets,
)
from core.trainer.measures import WEEK, Measure, Measurement, quick, week_mean
from core.trainer.models import Profile, ProfilePatch, Shifts
from core.trainer.moves import (
    Offer,
    Why,
    aerobic_on,
    held_on,
    holds,
    moved,
    moved_from,
    to_come,
)
from core.trainer.plan import Session, top_of
from core.trainer.planning import CyclePlan, cycle_plan, day_in_cycle
from core.trainer.profile import (
    MAX_QUESTIONS,
    OWN_DAY_TOPICS,
    Said,
    Topic,
    asked_about,
    awaits_a_day,
    change,
    confirmed,
    to_ask,
    turned_down,
)
from core.trainer.progress import WINDOW, progress
from core.trainer.reading import (
    DAY_AGENT,
    PROFILE_AGENT,
    READ_BUDGET,
    TRAINER_ACTOR,
    TrainerRead,
    Unclear,
    Understood,
    Wants,
    day_brief,
    profile_brief,
    read_trainer,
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
        self,
        text: str,
        *,
        today: date,
        waiting_for: Sequence[Topic],
        shifts: Shifts | None,
        session: Sequence[Exercise],
    ) -> TrainerRead | None:
        """What a sentence states, as the reader's form, or None if it could not be read.
        `shifts` are the ones on record, for a sentence that only says when they start.
        `session` is the exercises of his day, for sets he reports by name or by place."""
        ...


class ModelTrainerReading:
    """Has models read a sentence for the trainer: two runs at once, of two agents with
    no tools, each held to a small form of its own. Each is an ordinary run: its budget,
    its audit events, its place on the bill and the owner's pause switch are those of
    any other."""

    def __init__(self, *, space: Space, client: Client) -> None:
        self._space = space
        self._client = client

    async def read(
        self,
        text: str,
        *,
        today: date,
        waiting_for: Sequence[Topic],
        shifts: Shifts | None,
        session: Sequence[Exercise],
    ) -> TrainerRead | None:
        profile, day = await asyncio.gather(
            self._run(
                PROFILE_AGENT,
                profile_brief(text, today=today, waiting_for=waiting_for, shifts=shifts),
            ),
            self._run(DAY_AGENT, day_brief(text, today=today, session=session)),
        )
        return read_trainer(profile, day)

    async def _run(self, agent: str, brief: TaskBrief) -> RunResult:
        task_id = uuid4()
        run = RunRequest(
            space=self._space,
            task_id=task_id,
            agent_id=instance_id(agent, self._space),
            brief=brief,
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
        if result.status is not RunStatus.DONE:
            # Which reader, and the fixed label of how its run ended: `llm_rejected` is
            # the provider refusing the request, which no second try mends. Nothing of
            # what he wrote and nothing a model wrote.
            log.warning(
                "trainer_reader_not_done",
                space=self._space.value,
                agent=agent,
                status=result.status.value,
                reason=result.reason,
            )
        return result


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


@dataclass(frozen=True, slots=True)
class _Record:
    """What he has done, as far as one message needs it."""

    # The cycles he trained in before this one. The weekly sets rise with them.
    cycles_done: int = 0
    # The sets he reported in the last months, each with its day, oldest first.
    entries: tuple[tuple[date, Done], ...] = ()


NO_RECORD = _Record()


def _asking(
    profile: Profile, *, before: Profile | None = None, cycles_done: int = 0
) -> tuple[tuple[Topic, ...], list[str]]:
    """What is still to be asked of him, and the lines that ask it. `before`: what was
    known of him until this message, when the message changed something. With nothing
    left to ask, the lines say what the change did to his plan, if it did anything."""
    ask = to_ask(profile)[:MAX_QUESTIONS]
    if ask:
        return ask, words.question_lines(ask, awaits_day=awaits_a_day(profile))
    if before is None:
        return ask, []
    was = cycle_plan(before, cycles_done=cycles_done)
    now = cycle_plan(profile, cycles_done=cycles_done)
    if was is None:
        return ask, [words.PLAN_READY]
    # His height, say, changes nothing of it, and then nothing is claimed.
    return ask, [words.PLAN_ADJUSTED] if now != was else []


def _not_in_his_plan(profile: Profile, took: Sequence[Said], cycles_done: int) -> list[str]:
    """Why the aerobic work he has just asked for on days with no lifting is not in his
    plan. He is told now, and not only when he asks for the plan."""
    if not any(one.topic in OWN_DAY_TOPICS for one in took):
        return []
    plan = cycle_plan(profile, cycles_done=cycles_done)
    if plan is None or not plan.strength.sessions:
        return []
    return words.own_days_missing(profile, plan.conditioning.own)


def _still_missing(profile: Profile) -> list[str]:
    """Why there is no plan yet: what he has still to say."""
    return [words.NO_PLAN_YET, *_asking(profile)[1][1:]]


def _session(profile: Profile, today: date, cycles_done: int) -> Session | None:
    """The session he does on a day, moved there or not, or None if he does none."""
    plan = cycle_plan(profile, cycles_done=cycles_done)
    held = None if plan is None else held_on(profile, plan, today)
    return None if held is None else held.session


def _proposals(
    profile: Profile, entries: Iterable[tuple[date, Done]], exercises: Iterable[Exercise]
) -> tuple[dict[str, Proposal], dict[str, int]]:
    """For each exercise he has done: what he did last and the load that follows, and
    the top of the range the load is judged by. Rule `progression`."""
    if profile.goal is None or profile.experience is None:
        return {}, {}
    did = history(entries)
    found: dict[str, Proposal] = {}
    tops: dict[str, int] = {}
    for exercise in exercises:
        tops[exercise.id] = top_of(profile.goal, profile.experience, exercise)
        one = proposal(did.get(exercise.id, ()), exercise, top=tops[exercise.id])
        if one is not None:
            found[exercise.id] = one
    return found, tops


def _today(
    profile: Profile, today: date, *, minutes: int | None = None, record: _Record = NO_RECORD
) -> list[str]:
    """Where today falls in his cycle and what he does on it. `minutes`: what he has
    today, when it is not what his days usually give."""
    lines = words.today_lines(profile, today, _where(profile, today))
    if profile.cycle is None:
        return lines
    plan = cycle_plan(profile, cycles_done=record.cycles_done)
    if plan is None:
        return [*lines, *_still_missing(profile)]
    if not plan.strength.sessions:
        return [*lines, *words.NO_DAYS]
    sore = frozenset(one.area for one in profile.limitations)
    held = held_on(profile, plan, today, minutes=minutes or None)
    if held is None:
        gone, aerobic = moved_from(profile, plan, today), aerobic_on(profile, plan, today)
        if gone is not None:
            return [*lines, words.moved_away(gone)]
        if not aerobic:
            return [*lines, words.REST_DAY]
        if minutes == 0:
            return [*lines, words.SKIPPED_AEROBIC]
        has = aerobic if minutes is None else min(minutes, aerobic)
        return [*lines, *words.aerobic_day_lines(has, sore=sore, cut=has < aerobic)]
    if minutes == 0:
        return [*lines, words.SKIPPED_TODAY]
    found, _ = _proposals(profile, record.entries, [slot.exercise for slot in held.session.slots])
    return [
        *lines,
        *words.session_lines(
            held.session,
            cut_to=held.cut_to,
            found=found,
            follows=held.follows,
            planned=None if held.planned == today else held.planned,
            in_its_place=plan.aerobic_at(day_in_cycle(profile, today) or 0) > 0,
            sore=sore,
        ),
    ]


def _plan(profile: Profile, today: date, cycles_done: int = 0) -> list[str]:
    plan = cycle_plan(profile, cycles_done=cycles_done)
    if plan is None:
        return _still_missing(profile)
    return words.plan_lines(
        profile, plan, cycles_done=cycles_done, moves=to_come(profile, plan, today)
    )


@dataclass(frozen=True, slots=True)
class _Missed:
    """What became of a session he cannot do on its day."""

    # The move he is asked about, or None if there is none to ask about.
    offer: Offer | None = None
    lines: tuple[str, ...] = ()


def _missed(
    profile: Profile,
    plan: CyclePlan | None,
    got: Understood,
    *,
    today: date,
    trained: Sequence[date],
    waits: bool,
) -> _Missed:
    """Where the session of a day he misses can go. `trained`: the days he reported sets
    on. `waits`: something else this message said already waits for his yes."""
    first, *others = got.missed
    if plan is None or not plan.strength.sessions:
        if got.minutes_today == 0:
            # What the plan lacks has just been said, with where today falls in it.
            return _Missed()
        lacks = _still_missing(profile) if plan is None else words.NO_DAYS
        return _Missed(lines=tuple(lacks))
    found = moved(
        profile, plan, missed=first, today=today, to=got.move_to, trained=trained, barred=others
    )
    if isinstance(found, Offer) and not waits:
        return _Missed(found, tuple(words.offer_lines(found, today)))
    why = Why.WAITS if isinstance(found, Offer) else found
    nothing_to_move = why in (Why.NO_SESSION, Why.AEROBIC)
    if nothing_to_move and got.minutes_today == 0 and first == today:
        # That today is a day of rest, or that its aerobic work is let go, has just been
        # said.
        return _Missed()
    return _Missed(lines=tuple(words.not_moved_lines(why, first, got.move_to, today)))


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
        if quick(text) is not None or quick_sets(text) is not None:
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
        numbered = quick_sets(text)
        if numbered is not None:
            return _reply(await self._numbered(numbered, turn))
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

    # What he did

    def _did(self, turn: _Turn, stored: store.StoredSets) -> Done:
        opened = turn.keys.open(stored.envelope, table=store.SETS_TABLE, record_id=str(stored.id))
        return Done.model_validate_json(opened)

    async def _cycles(
        self, conn: AsyncConnection, user: store.User | None, profile: Profile, today: date
    ) -> int:
        """The cycles he trained in before this one. Told by the days alone."""
        plan = cycle_plan(profile)
        if user is None or profile.cycle is None or plan is None:
            return 0
        days = await store.days_with_sets(conn, self._space, user.id)
        return cycles_trained(profile.cycle, days, today, sessions=len(plan.placement.days))

    async def _record(
        self, conn: AsyncConnection, turn: _Turn, user: store.User | None, profile: Profile
    ) -> _Record:
        if user is None:
            return NO_RECORD
        since = turn.today - HISTORY
        rows = await store.sets_since(conn, self._space, user.id, since=since)
        return _Record(
            cycles_done=await self._cycles(conn, user, profile, turn.today),
            entries=tuple((row.day, self._did(turn, row)) for row in rows),
        )

    async def _keep_sets(
        self, conn: AsyncConnection, turn: _Turn, user: store.User | None, reported: Sequence[Done]
    ) -> None:
        if user is None or turn.shadow:
            return
        sealed = []
        for one in reported:
            row_id = uuid4()
            sealed.append(
                (row_id, self._seal(turn, one, table=store.SETS_TABLE, record=str(row_id)))
            )
        await store.add_sets(
            conn, self._space, user_id=user.id, day=turn.today, cause=turn.cause, sealed=sealed
        )

    async def _numbered(self, short: Numbered, turn: _Turn) -> Sequence[str]:
        """Sets reported by the place of the exercise in today's session."""
        async with self._engine.begin() as conn:
            user = await store.user_of(
                conn, self._space, channel=turn.channel, account=turn.account
            )
            profile, _ = await self._profile(conn, turn, user)
            cycles_done = await self._cycles(conn, user, profile, turn.today)
        session = _session(profile, turn.today, cycles_done)
        if session is None:
            self._said("short", kept=False, shadow=turn.shadow)
            if cycle_plan(profile) is None:
                return _still_missing(profile)
            return words.NO_SESSION_TO_NUMBER
        if not 1 <= short.number <= len(session.slots):
            self._said("short", kept=False, shadow=turn.shadow)
            return words.no_such_number(len(session.slots))
        exercise = session.slots[short.number - 1].exercise
        reported = done(exercise.id, short.load_kg, short.reps)
        if reported is None:
            self._said("short", kept=False, shadow=turn.shadow)
            return words.unclear_lines([Unclear.SETS])
        return await self._apply(Understood(done=(reported,)), turn, how="short")

    async def _progress(
        self, conn: AsyncConnection, turn: _Turn, user: store.User | None, profile: Profile
    ) -> list[str]:
        """What he reported in the last weeks, set side by side. Nothing is written."""
        if user is None:
            return [words.NO_PROGRESS]
        rows = await store.measurements_since(
            conn, self._space, user.id, since=turn.today - WINDOW + DAY
        )
        record = await self._record(conn, turn, user, profile)
        found = progress(
            measured=[(row.day, self._measure(turn, row)) for row in rows],
            entries=record.entries,
            today=turn.today,
        )
        return words.progress_lines(found, cycles_done=record.cycles_done)

    # A word

    async def _word(self, word: Word, turn: _Turn) -> Sequence[str]:
        async with self._engine.begin() as conn:
            asks_him = word in (Word.HELP, Word.PROFILE, Word.PLAN)
            user = await self._user(conn, turn, create=asks_him)
            profile, version = await self._profile(conn, turn, user)
            lines: list[str]
            if word is Word.TODAY:
                record = await self._record(conn, turn, user, profile)
                lines = _today(profile, turn.today, record=record)
            elif word is Word.PROGRESS:
                lines = await self._progress(conn, turn, user, profile)
            elif asks_him:
                ask, questions = _asking(profile)
                if word is Word.PLAN:
                    cycles_done = await self._cycles(conn, user, profile, turn.today)
                    lines = _plan(profile, turn.today, cycles_done)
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
        """Take back the last thing he reported: the measures of a message or its sets,
        whichever came later."""
        measures = [] if user is None else await store.last_measurements(conn, self._space, user.id)
        sets = [] if user is None else await store.last_sets(conn, self._space, user.id)
        if not measures and not sets:
            return list(words.NOTHING_TO_UNDO)
        if sets and (not measures or sets[0].at >= measures[0].at):
            if not turn.shadow:
                await store.withdraw_sets(conn, self._space, [one.id for one in sets], now=turn.now)
            lines = words.undone_sets_lines([self._did(turn, one) for one in sets])
        else:
            if not turn.shadow:
                await store.withdraw(conn, self._space, [one.id for one in measures], now=turn.now)
            lines = words.undone_lines([self._measure(turn, one) for one in measures])
        return [*lines, words.SHADOW] if turn.shadow else lines

    def _asks(self, turn: _Turn, pending: store.StoredPending) -> ProfilePatch:
        opened = turn.keys.open(
            pending.envelope, table=store.PENDING_TABLE, record_id=str(pending.id)
        )
        return ProfilePatch.model_validate_json(opened)

    @staticmethod
    def _still_fits(profile: Profile, asks: ProfilePatch) -> bool:
        """Whether a move that waits for his yes can still be made: what he said since
        may have given that day a session of its own, or left him no time on it."""
        if asks.move is None or asks.move.to == asks.move.day:
            return True
        plan = cycle_plan(profile)
        return plan is not None and holds(profile, plan, asks.move)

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
        elif not self._still_fits(profile, asks := self._asks(turn, pending)):
            how, lines = store.EXPIRED, list(words.MOVE_GONE)
        else:
            before, profile = profile, confirmed(profile, asks)
            await self._keep_profile(conn, turn, user, profile, version + 1)
            cycles_done = await self._cycles(conn, user, profile, turn.today)
            ask, questions = _asking(profile, before=before, cycles_done=cycles_done)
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
            cycles_done = await self._cycles(conn, user, profile, turn.today)
        session = _session(profile, turn.today, cycles_done)
        try:
            async with asyncio.timeout(READ_TIMEOUT_S + 5):
                # His shifts go with the sentence, so that one which only says when a
                # block of work starts can be read. They are two small numbers. So do
                # the names of the exercises of his day, which come from the list in code.
                read = await self._reader.read(
                    text,
                    today=turn.today,
                    waiting_for=_waiting(user, turn.now),
                    shifts=_shifts(profile),
                    session=() if session is None else [one.exercise for one in session.slots],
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
            writes = got.patch is not None or bool(got.measurements) or bool(got.done)
            user = await self._user(conn, turn, create=writes)
            if writes and not turn.shadow and await store.caused(conn, self._space, turn.cause):
                # This very message was dealt with before, and the worker died on it.
                return words.ALREADY
            profile, version = await self._profile(conn, turn, user)
            ask: tuple[Topic, ...] = ()
            patch, missed = got.patch, _Missed()
            if got.missed:
                missed = await self._recover(conn, turn, user, profile, got)
                if missed.offer is not None:
                    move = {"move": missed.offer.move}
                    patch = (patch or ProfilePatch()).model_copy(update=move)
            if patch is not None:
                result = change(profile, patch)
                before = profile
                cycles_done = await self._cycles(conn, user, result.now, turn.today)
                if result.now != profile:
                    # Also when nothing is told back: shifts that waited and were dropped.
                    profile, kept = result.now, True
                    await self._keep_profile(conn, turn, user, profile, version + 1)
                if result.took:
                    lines += words.took_lines(result.took)
                if result.asks is not None:
                    kept = True
                    await self._keep_pending(conn, turn, user, result.asks)
                    if missed.offer is None:
                        lines += words.asking_lines(result.asking)
                elif result.took:
                    ask, questions = _asking(profile, before=before, cycles_done=cycles_done)
                    lines += questions
                lines += _not_in_his_plan(profile, result.took, cycles_done)
                if result.nothing:
                    lines += words.NOTHING_NEW
            if got.measurements:
                kept = True
                mean = await self._keep_measures(conn, turn, user, got.measurements)
                lines += words.measure_lines(got.measurements, mean)
            # What he did is opened only for an answer that goes by it.
            shows = got.minutes_today is not None or got.wants in (Wants.TODAY, Wants.PLAN)
            record = NO_RECORD
            if got.done or shows:
                record = await self._record(conn, turn, user, profile)
            if got.done:
                kept = True
                await self._keep_sets(conn, turn, user, got.done)
                # What he has just reported counts for the load of next time.
                entries = (*record.entries, *((turn.today, one) for one in got.done))
                record = _Record(record.cycles_done, entries)
                found, tops = _proposals(
                    profile, entries, [BY_ID[one.exercise] for one in got.done]
                )
                lines += words.done_lines(got.done, found, tops)
            lines += words.doubt_lines(got.doubtful)
            # What he spoke of and did not make clear is said, never passed over.
            lines += words.unclear_lines(got.unclear)
            if got.minutes_today is not None:
                # Only for today, and nothing of it is kept: his days stay as they were.
                lines += _today(profile, turn.today, minutes=got.minutes_today, record=record)
            elif got.wants is Wants.TODAY:
                lines += _today(profile, turn.today, record=record)
            elif got.wants is Wants.PLAN:
                lines += _plan(profile, turn.today, record.cycles_done)
            elif got.wants is Wants.PROFILE:
                lines += words.profile_lines(profile)
            elif got.wants is Wants.HELP:
                lines += words.HELP
            # Last, so that what he is asked is what he reads last.
            lines += missed.lines
            await self._asked(conn, turn, user, ask)
        if turn.shadow and kept:
            lines.append(words.SHADOW)
        self._said(how, kept=kept, shadow=turn.shadow)
        return lines or words.NOT_UNDERSTOOD

    async def _recover(
        self,
        conn: AsyncConnection,
        turn: _Turn,
        user: store.User | None,
        profile: Profile,
        got: Understood,
    ) -> _Missed:
        """Look for another day for a session he misses, by what is known of him once the
        rest of his message is taken. Nothing is written here."""
        told = None if got.patch is None else change(profile, got.patch)
        known = profile if told is None else told.now
        cycles_done = await self._cycles(conn, user, known, turn.today)
        return _missed(
            known,
            cycle_plan(known, cycles_done=cycles_done),
            got,
            today=turn.today,
            # Told by the days alone: nothing he reported is opened.
            trained=(
                [] if user is None else await store.days_with_sets(conn, self._space, user.id)
            ),
            waits=told is not None and told.asks is not None,
        )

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
