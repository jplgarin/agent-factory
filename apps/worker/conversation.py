"""Listening to the owner, inside the worker (docs/CONVERSATION.md, ADR 0008).

The worker asks the provider what was written to the bot and waits on that request. Nothing
calls this machine, so there is still nothing of it on the internet to be found.

What arrives goes through the same few steps every time, and the order is the point:

- whose it is. Only the owner's own account in its private chat with the bot is listened
  to. The rest is dropped: no answer, no row, nothing of it in a log;
- written down, under the provider's number for it, before anything is done about it. So
  a message that is delivered twice, or that a worker died in the middle of, is answered
  once;
- what it asks for, found by code from a short list. No model reads it;
- the answer, built from the record and carried by the channel under everything a brief
  is under.

This is a loop of the worker and not a workflow. The provider keeps what was written until
it is told it arrived, so nothing is lost while the worker is down, and a workflow that
never ends would have to be kept the same through every change of this code. Work that is
long, or that must survive a crash half done, is what a workflow is for, and when
something the owner asks for is that kind of work, this is where it will be started from.
"""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio.client import Client

from apps.shared.conversation import OFF as NOT_LISTENING
from apps.shared.conversation import Conversation
from apps.shared.messaging import OFF as NO_CHANNEL
from apps.shared.messaging import ZONE, Messaging
from apps.shared.space_config import ConfigFileError
from apps.worker.brain import BrainActivities
from apps.worker.jobs import JobTrackerActivities
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.mail_digest_messages import DigestRequest
from apps.worker.markets import MarketsActivities
from apps.worker.markets_messages import ListMarkets
from apps.worker.messages import WORKFLOW, RunRequest
from apps.worker.messaging import MessagingActivities, attention_lines, brief_of
from apps.worker.news import NewsActivities
from apps.worker.news_messages import ListNews
from apps.worker.spend import SpendActivities
from apps.worker.spend_messages import SpendRequest
from apps.worker.trainer import Claim, TrainerDesk
from core.brain.words_es import OFF as BRAIN_OFF
from core.domain.agent import instance_id
from core.domain.space import Space
from core.domain.task import TaskOrigin
from core.markets.telling import message_of as markets_message
from core.messaging.channel import ChannelRefusedError, ChannelUnreachableError, Listener
from core.messaging.inbound import (
    FILES_OFF_LINE,
    HELP_LINES,
    JOBS_OFF_LINE,
    MAX_A_DAY,
    NOT_UNDERSTOOD_LINE,
    REFUSALS,
    Command,
    Handled,
    Incoming,
    Verdict,
    is_the_owners,
    judge,
    late_line,
)
from core.messaging.models import MAX_ATTENTION_LINES, Channel, Document, Message, Reply
from core.messaging.reading import (
    READ_BUDGET,
    READER_ACTOR,
    READER_AGENT,
    Heard,
    read_asked,
    reading_brief,
)
from core.messaging.render import one_line
from core.news.stories import message_of as news_message
from core.runtime.state import RunResult
from core.spend.money import places_needed, written_amount
from core.spend.periods import first_of_month
from core.trainer.words_es import ALARM, fitted
from core.trainer.words_es import OFF as TRAINER_OFF
from db.inbound import Received, finish_inbound, receive_message
from db.messaging import said_since
from integrations.sheets.job_workbook import FILE_NAME as JOB_REPORT_NAME
from integrations.sheets.job_workbook import MEDIA_TYPE as JOB_REPORT_TYPE

log = structlog.get_logger(__name__)

# How long one request waits at the provider for something to be written.
WAIT_S = 25
# How long until the owner's files are looked at again while nothing is listened to.
IDLE_S = 30.0
# How long after a failure that may pass, the first time and at most.
FIRST_PAUSE_S, LONGEST_PAUSE_S = 5.0, 60.0
# How long after one that will not pass until somebody puts something right.
REFUSED_PAUSE_S = 300.0
# The least a round of asking takes. A provider that answers at once with nothing, and
# not after the wait it was asked for, must not be asked as fast as the network allows.
SHORTEST_ROUND_S = 1.0
# How long building one answer may take.
ANSWER_TIMEOUT_S = 45.0
# How many agents an answer about spending names.
MAX_AGENTS_SHOWN = 5
# How far back the news and the markets are looked for something that was told.
LOOKED_BACK = 3
# How long a model may take to read one sentence.
READ_TIMEOUT_S = 30.0
# How long the trainer may take over one message. It may have a model read it first.
TRAINER_TIMEOUT_S = 75.0
DAY = timedelta(days=1)
NO_MOMENT = datetime(1970, 1, 1, tzinfo=UTC)
# What he is told when a model sees a sign of alarm in what he wrote. It is made here, once
# and before anything arrives, so that nothing is left that can go wrong when it is needed.
GET_CARE = Reply(lines=fitted(ALARM), private=True)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Answering(Protocol):
    async def to(self, command: Command) -> Message:
        """The answer to one thing the owner can ask for."""
        ...


class Answers:
    """The answer to each thing the owner can ask for, built from the record.

    Every one of them reads and changes nothing, asks no model, and holds only what the
    channel carries already: his mail as the brief has it, the news and the closes as
    they were told, what was spent, and the system's own words about itself.
    """

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        digests: MailDigestActivities,
        spend: SpendActivities,
        news: NewsActivities,
        markets: MarketsActivities,
        jobs: JobTrackerActivities,
        channel: Callable[[], Messaging],
        conversation: Callable[[], Conversation],
        brain: BrainActivities | None = None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._space = space
        self._engine = engine
        self._digests = digests
        self._spend = spend
        self._news = news
        self._markets = markets
        self._jobs = jobs
        self._brain = brain
        self._channel = channel
        self._conversation = conversation
        self._now = now

    async def to(self, command: Command) -> Message:
        match command:
            case Command.HELP:
                return Reply(lines=HELP_LINES)
            case Command.MAIL:
                return await self._mail()
            case Command.NEWS:
                return await self._last_news()
            case Command.MARKETS:
                return await self._last_markets()
            case Command.SPEND:
                return await self._spending()
            case Command.STATUS:
                return await self._status()
            case Command.JOBS:
                return await self._applications()
            case Command.TRAINER:
                # Not built here: the listening hands what is the trainer's to its desk
                # (apps/worker/trainer.py). This is what is said where there is none.
                return Reply(lines=TRAINER_OFF)
            case Command.BRAIN:
                # The one answer that holds lines of his own. He typed each of them at
                # his terminal, and it is shown under its number and never acted on.
                if self._brain is None:
                    return Reply(lines=BRAIN_OFF)
                return await self._brain.answer()

    async def _applications(self) -> Message:
        """The report of his job applications as a file, made now from the record.

        It is the one answer that is the whole of something and not a few lines about it,
        and it holds names out of his mail. So it is sent only if his own file says files
        may be, and otherwise he is told how to say so."""
        if not self._conversation().files:
            return Reply(lines=(FILES_OFF_LINE,))
        made = await self._jobs.workbook()
        if made is None:
            return Reply(lines=(JOBS_OFF_LINE,))
        content, applications = made
        return Document(
            lines=(
                f"Your job applications as they stand now: {applications}.",
                "Your own notes are as you last saved them on your computer.",
            ),
            filename=JOB_REPORT_NAME,
            media_type=JOB_REPORT_TYPE,
            content=content,
        )

    async def _mail(self) -> Message:
        """Today's mail so far, as the morning's brief would say it."""
        digest = await self._digests.digest(DigestRequest(space=self._space, until_now=True))
        return brief_of(digest, digest.since.date(), senders=self._channel().senders)

    async def _last_news(self) -> Message:
        """The last news that was told, as it was told. Asking is the owner's own act, so
        it is answered whether or not the news is being sent on its schedule."""
        listed = await self._news.listed(ListNews(space=self._space, limit=LOOKED_BACK))
        for told in listed.lines:
            if told.stories:
                return news_message(told.day, told.stories, told.feeds)
        return Reply(lines=("No news has been told lately.",))

    async def _last_markets(self) -> Message:
        listed = await self._markets.listed(ListMarkets(space=self._space, limit=LOOKED_BACK))
        for told in listed.lines:
            if told.reading is not None and told.reading.figures:
                return markets_message(told.reading)
        return Reply(lines=("No close of the markets has been told lately.",))

    async def _spending(self) -> Message:
        read = await self._spend.read(SpendRequest(space=self._space))
        today = next((one.cost_usd for one in read.days if one.day == read.today), Decimal(0))
        this_month = first_of_month(read.today)
        month = next((m.cost_usd for m in read.months if m.month == this_month), Decimal(0))
        agents = sorted(read.agents_this_month, key=lambda one: (-one.cost_usd, one.agent))
        agents = agents[:MAX_AGENTS_SHOWN]
        places = places_needed([today, month, *(one.cost_usd for one in agents)])
        lines = [
            "What the agents cost, in US dollars.",
            f"Today: {written_amount(today, places)}",
            f"This month: {written_amount(month, places)}",
        ]
        lines += [
            f"- {one_line(one.agent, 60)}: {written_amount(one.cost_usd, places)}"
            for one in agents
            if one_line(one.agent, 60)
        ]
        return Reply(lines=tuple(lines))

    async def _status(self) -> Message:
        """What was said today and what needs the owner, in the system's own words."""
        zone = ZoneInfo(ZONE)
        here = self._now().astimezone(zone)
        midnight = datetime.combine(here.date(), time.min, tzinfo=zone)
        async with self._engine.connect() as conn:
            said = await said_since(conn, self._space, midnight)
        digest = await self._digests.digest(DigestRequest(space=self._space, until_now=True))
        carried, left_out = attention_lines(digest)
        counted = Counter({(kind, outcome or "not finished"): n for kind, outcome, n in said})
        told = ", ".join(
            f"{kind} {outcome.replace('_', ' ')}" + (f" x{n}" if n > 1 else "")
            for (kind, outcome), n in sorted(counted.items())
        )
        lines = [
            f"Status at {here:%H:%M}.",
            f"Said today: {told}." if told else "Nothing was said today yet.",
        ]
        if carried:
            lines.append("Needs you:")
            lines += [f"- {one_line(line)}" for line in carried[:MAX_ATTENTION_LINES]]
            if left_out:
                lines.append(f"- and {left_out} more")
        else:
            lines.append("Nothing needs you.")
        return Reply(lines=tuple(lines))


class Reading(Protocol):
    async def read(self, text: str) -> Heard:
        """The thing of the list a sentence asks for, and whether it tells of a sign of
        alarm."""
        ...


class ModelReading:
    """Has a model say which thing of the list a sentence asks for, and whether it tells of
    a sign of alarm (core/messaging/reading.py). An ordinary run of an agent with no tools:
    its budget, its audit events, its place on the bill and the owner's pause switch are
    those of any other."""

    def __init__(self, *, space: Space, client: Client) -> None:
        self._space = space
        self._client = client

    async def read(self, text: str) -> Heard:
        task_id = uuid4()
        run = RunRequest(
            space=self._space,
            task_id=task_id,
            agent_id=instance_id(READER_AGENT, self._space),
            brief=reading_brief(text),
            budget=READ_BUDGET,
            origin=TaskOrigin.API,
            requested_by=READER_ACTOR,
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
        return read_asked(result)


@dataclass(frozen=True, slots=True)
class _Asked:
    """A message as it arrived, for the one answer that needs more of it than a word."""

    incoming: Incoming
    channel: Channel


class Listening:
    """Reads what the owner writes and answers it, for as long as the worker lives."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        listeners: Mapping[Channel, Listener],
        messaging: MessagingActivities,
        answers: Answering,
        conversation: Callable[[], Conversation],
        channel: Callable[[], Messaging],
        reader: Reading | None = None,
        trainer: TrainerDesk | None = None,
        now: Callable[[], datetime] = _utc_now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.space = space
        self._reader = reader
        self._trainer = trainer
        self._engine = engine
        self._listeners = listeners
        self._messaging = messaging
        self._answers = answers
        self._conversation = conversation
        self._channel = channel
        self._now = now
        self._sleep = sleep
        # The number of the last thing that was taken. It is kept here and nowhere else:
        # after a restart the provider gives again what it was not told had arrived, and
        # the record is what keeps that from being acted on twice.
        self._after: int | None = None
        self._pause = FIRST_PAUSE_S

    async def run(self) -> None:
        """Listen until the worker stops. Nothing that goes wrong here ends it: it is
        said in the log and listened for again after a while."""
        while True:
            try:
                wait = await self.step()
            except Exception as error:
                # Only the kind of error. Its text may be a provider's or a database's.
                log.error("listening_broke", space=self.space.value, error=type(error).__name__)
                wait = self._longer()
            if wait:
                await self._sleep(wait)

    def _longer(self) -> float:
        pause = self._pause
        self._pause = min(self._pause * 2, LONGEST_PAUSE_S)
        return pause

    def _settings(self) -> tuple[Conversation, Messaging]:
        """What the owner decided, read every time, so that switching it on or off, or
        leaving shadow mode, takes no restart."""
        try:
            return self._conversation(), self._channel()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("conversation_unreadable", space=self.space.value, problem=str(error))
            return NOT_LISTENING, NO_CHANNEL

    async def step(self) -> float:
        """Ask once for what was written, deal with it, and say how long to wait before
        asking again."""
        conversation, channel = self._settings()
        listener = self._listeners.get(channel.channel)
        if not (conversation.enabled and channel.enabled and listener is not None):
            return IDLE_S
        clock = asyncio.get_running_loop()
        asked_at = clock.time()
        try:
            arrived = await listener.receive(after=self._after, wait_s=WAIT_S)
        except ChannelRefusedError as refusal:
            # The adapter's own words, which hold no token and nothing that was written.
            log.error("listening_refused", space=self.space.value, reason=str(refusal))
            return REFUSED_PAUSE_S
        except ChannelUnreachableError:
            return self._longer()
        self._pause = FIRST_PAUSE_S
        if not arrived:
            return max(0.0, SHORTEST_ROUND_S - (clock.time() - asked_at))
        await self._take(arrived, channel, conversation)
        # Only now, when each of them is written down or was nobody's to keep.
        self._after = max(one.update_id for one in arrived)
        return 0.0

    async def _take(
        self, arrived: Sequence[Incoming], channel: Messaging, conversation: Conversation
    ) -> None:
        shadow = conversation.shadow
        mine = sorted(
            (one for one in arrived if is_the_owners(one, channel.to)),
            key=lambda one: one.update_id,
        )
        if len(mine) < len(arrived):
            # How many, and nothing else about them.
            log.info(
                "messages_not_the_owners", space=self.space.value, count=len(arrived) - len(mine)
            )
        late: list[Received] = []
        for incoming in mine:
            now = self._now()
            verdict = judge(incoming, now=now)
            received = await self._write_down(incoming, channel.channel, now)
            if not received.unfinished or received.seq is None:
                # Dealt with before, or one more than a day takes.
                continue
            if verdict.outcome is Handled.TOO_OLD:
                late.append(received)
                continue
            if verdict.outcome is Handled.NOT_UNDERSTOOD:
                # Not a word of the list. It is written down by now, so a sentence that
                # arrives twice is read by a model, and paid for, once.
                claim = await self._claim(incoming, channel.channel, now)
                read = None
                if claim is not Claim.SURE and conversation.sentences:
                    read = await self._read(incoming.text or "")
                if read is not None:
                    verdict = read
                elif claim is not Claim.NO:
                    # An alarm or a measure, which need nobody to say whose they are. Or
                    # the trainer has just asked him something and this asks for nothing
                    # else of the list: then it is the answer.
                    verdict = Verdict(Handled.ANSWERED, Command.TRAINER)
            asked = _Asked(incoming, channel.channel)
            await self._answer(received, verdict, shadow=shadow, asked=asked)
        if late:
            await self._say_late(late, shadow=shadow)

    async def _claim(self, incoming: Incoming, channel: Channel, now: datetime) -> Claim:
        """What the trainer makes of a message that is not a word of the list."""
        if self._trainer is None or not incoming.text:
            return Claim.NO
        try:
            return await self._trainer.claims(
                incoming.text, channel=channel, account=incoming.sender_id, now=now
            )
        except Exception as error:
            log.error("trainer_not_asked", space=self.space.value, error=type(error).__name__)
            return Claim.NO

    async def _read(self, text: str) -> Verdict | None:
        """What a model makes of a sentence, or None if it names nothing of the list or
        cannot be asked. Then the sentence is not understood, which is what it was."""
        if self._reader is None or not text:
            return None
        try:
            async with asyncio.timeout(READ_TIMEOUT_S + 5):
                heard = await self._reader.read(text)
        except Exception as error:
            log.error("sentence_not_read", space=self.space.value, error=type(error).__name__)
            return None
        # One word of the list, or that there was none, and whether the fixed words for an
        # alarm are what he is told. Nothing of the sentence.
        log.info(
            "sentence_read",
            space=self.space.value,
            command=heard.command.value if heard.command else None,
            alarm=heard.alarm,
        )
        if heard.alarm:
            # Whose the sentence is no longer matters. It is recorded as the trainer's, so
            # that what he wrote of his body is emptied from the record like the rest.
            return Verdict(Handled.ANSWERED, Command.TRAINER, alarm=True)
        return None if heard.command is None else Verdict(Handled.ANSWERED, heard.command)

    async def _write_down(self, incoming: Incoming, channel: Channel, now: datetime) -> Received:
        async with self._engine.begin() as conn:
            return await receive_message(
                conn,
                self.space,
                message_id=uuid4(),
                channel=channel,
                update_id=incoming.update_id,
                day=now.astimezone(ZoneInfo(ZONE)).date(),
                # A message is known by its number and this moment together, so one
                # without a moment that can be read is given the same one every time.
                sent_at=incoming.sent_at or NO_MOMENT,
                text=incoming.text,
                since=now - DAY,
                limit=MAX_A_DAY,
                now=now,
            )

    async def _message(
        self, verdict: Verdict, received: Received, asked: "_Asked | None"
    ) -> Message:
        if verdict.alarm:
            # Said at once, with nobody else asked and whether or not there is a trainer.
            return GET_CARE
        if verdict.command is Command.TRAINER:
            if self._trainer is None or asked is None:
                return Reply(lines=TRAINER_OFF)
            return await self._trainer.answer(
                asked.incoming.text or "",
                channel=asked.channel,
                account=asked.incoming.sender_id,
                cause=received.id,
                today=received.day,
                now=self._now(),
            )
        if verdict.command is not None:
            return await self._answers.to(verdict.command)
        if verdict.outcome is Handled.NOT_UNDERSTOOD:
            return Reply(lines=(NOT_UNDERSTOOD_LINE, *HELP_LINES))
        return Reply(lines=(REFUSALS[verdict.outcome],))

    async def _answer(
        self,
        received: Received,
        verdict: Verdict,
        *,
        shadow: bool,
        asked: "_Asked | None" = None,
    ) -> None:
        if received.seq is None:
            return
        outcome = verdict.outcome
        for_trainer = verdict.command is Command.TRAINER
        try:
            async with asyncio.timeout(TRAINER_TIMEOUT_S if for_trainer else ANSWER_TIMEOUT_S):
                message = await self._message(verdict, received, asked)
        except Exception as error:
            # The owner is told that it did not work and the log says what kind of thing
            # went wrong. An answer that cannot be built must not stop the listening.
            log.error(
                "answer_failed",
                space=self.space.value,
                command=verdict.command.value if verdict.command else None,
                error=type(error).__name__,
            )
            message, outcome = Reply(lines=(REFUSALS[Handled.FAILED],)), Handled.FAILED
        carried = await self._carry(message, received, shadow=shadow)
        if carried is None:
            outcome = Handled.FAILED
        async with self._engine.begin() as conn:
            await finish_inbound(
                conn,
                self.space,
                received.id,
                outcome=outcome,
                command=verdict.command,
                now=self._now(),
                # What he tells his trainer is kept sealed in the trainer's own tables,
                # and not a second time here in the clear.
                forget_text=for_trainer,
            )
        # Fixed words. Nothing of what he wrote and nothing of the answer.
        log.info(
            "owner_message_handled",
            space=self.space.value,
            outcome=outcome.value,
            command=verdict.command.value if verdict.command else None,
            said=carried,
        )

    async def _carry(self, message: Message, received: Received, *, shadow: bool) -> str | None:
        """Say an answer in the place its message has, and give back how that ended.

        None if it could not even be tried. The message is then closed as failed and the
        ones behind it are dealt with: one answer that cannot be said must not hold up
        the rest. The owner sees no answer and asks again.
        """
        if received.seq is None:
            return None
        try:
            said = await self._messaging.reply(
                message, covers=received.day, slot=received.seq, shadow=shadow
            )
        except Exception as error:
            log.error("answer_not_said", space=self.space.value, error=type(error).__name__)
            return None
        return said.outcome.value

    async def _say_late(self, late: Sequence[Received], *, shadow: bool) -> None:
        """One line for all the messages that waited too long, and not one for each."""
        carried = await self._carry(Reply(lines=(late_line(len(late)),)), late[0], shadow=shadow)
        now = self._now()
        async with self._engine.begin() as conn:
            for one in late:
                await finish_inbound(
                    conn, self.space, one.id, outcome=Handled.TOO_OLD, command=None, now=now
                )
        log.info(
            "owner_messages_too_old",
            space=self.space.value,
            count=len(late),
            said=carried,
        )
