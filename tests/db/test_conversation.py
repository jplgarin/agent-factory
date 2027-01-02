"""Listening to the owner, with a real database and the provider played by a list
(docs/CONVERSATION.md).

What is held down here is the path of one message: whose it is, written down, understood
by code, answered once. And that nothing on that path can end the listening.
"""

import asyncio
import io
import json
import os
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import asyncpg
import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.shared.conversation import Conversation
from apps.shared.job_tracker import JobTracking
from apps.shared.messaging import Messaging
from apps.shared.space_config import ConfigFileError
from apps.worker import conversation as listening_module
from apps.worker import messaging as messaging_module
from apps.worker.conversation import (
    FIRST_PAUSE_S,
    IDLE_S,
    LONGEST_PAUSE_S,
    REFUSED_PAUSE_S,
    SHORTEST_ROUND_S,
    WAIT_S,
    Answers,
    Listening,
)
from apps.worker.jobs import JobTrackerActivities
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.mail_digest_messages import Attention, DigestMailbox, DigestRequest, MailDigest
from apps.worker.mail_sync import MailReach
from apps.worker.markets import MarketsActivities
from apps.worker.markets_messages import ListMarkets, MarketsListed, MarketsRead
from apps.worker.messaging import MessagingActivities
from apps.worker.news import NewsActivities
from apps.worker.news_messages import ListNews, NewsListed, NewsRead
from apps.worker.spend import SpendActivities
from apps.worker.spend_messages import SpendRead, SpendRequest
from core.domain.space import Space
from core.messaging.channel import ChannelRefusedError, ChannelUnreachableError
from core.messaging.inbound import (
    FILES_OFF_LINE,
    HELP_LINES,
    JOBS_OFF_LINE,
    MAX_AGE,
    REFUSALS,
    Command,
    Handled,
    Incoming,
)
from core.messaging.models import Brief, Channel, Document, Markets, Message, News, Reply
from core.messaging.reading import Heard
from core.messaging.render import written_message
from core.news.models import Story
from core.spend.models import AgentSpend, DaySpend, MonthSpend
from db.engine import create_engine
from db.messaging import said_since, sent_since
from integrations.messaging.telegram import TelegramChannel
from tests.db.conftest import Database
from tests.unit.test_cli_news import story
from tests.unit.test_markets import look

OWN = Space.PERSONAL
OWNER = "1000000001"
STRANGER = "2000000002"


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


def number() -> int:
    return uuid.uuid4().int % 10**15


def written(text: str | None = "news", *, sender: str = OWNER, **changes: object) -> Incoming:
    fields: dict[str, object] = {
        "update_id": number(),
        "chat_id": sender,
        "sender_id": sender,
        "private": True,
        "from_a_bot": False,
        "sent_at": datetime.now(UTC) - timedelta(seconds=3),
        "text": text,
    }
    return Incoming.model_validate(fields | changes)


class Phone:
    """A provider that gives what it was told to give and remembers what it was asked."""

    def __init__(self, *batches: Sequence[Incoming] | Exception) -> None:
        self.batches = list(batches)
        self.asked: list[int | None] = []
        self.waited: list[int] = []
        self.carried: list[Message] = []

    async def receive(self, *, after: int | None, wait_s: int) -> Sequence[Incoming]:
        self.asked.append(after)
        self.waited.append(wait_s)
        if not self.batches:
            return ()
        batch = self.batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch

    async def send(self, message: Message, *, to: str) -> str:
        assert to == OWNER
        self.carried.append(message)
        return "1"


class Canned:
    """Answers that say which thing they are an answer to."""

    def __init__(self) -> None:
        self.asked: list[Command] = []
        self.breaks: Exception | None = None

    async def to(self, command: Command) -> Message:
        self.asked.append(command)
        if self.breaks is not None:
            raise self.breaks
        return Reply(lines=(f"the answer to {command.value}",))


def listening(
    engine: AsyncEngine,
    phone: Phone,
    *,
    answers: Canned | None = None,
    conversation: Conversation | None = None,
    channel: Messaging | None = None,
    listens: bool = True,
) -> Listening:
    heard = Conversation(enabled=True, shadow=False) if conversation is None else conversation
    goes = Messaging(enabled=True, to=OWNER, shadow=False) if channel is None else channel
    return Listening(
        space=OWN,
        engine=engine,
        listeners={Channel.TELEGRAM: phone} if listens else {},
        messaging=MessagingActivities(
            space=OWN,
            engine=engine,
            digests=cast(MailDigestActivities, None),
            channels={Channel.TELEGRAM: phone},
            messaging=lambda: goes,
        ),
        answers=Canned() if answers is None else answers,
        conversation=lambda: heard,
        channel=lambda: goes,
    )


async def row(worker: asyncpg.Connection, incoming: Incoming) -> asyncpg.Record | None:
    return await worker.fetchrow(
        "SELECT text, command, state, outcome, seq, day FROM inbound_messages WHERE update_id = $1",
        incoming.update_id,
    )


async def answer_row(worker: asyncpg.Connection, incoming: Incoming) -> asyncpg.Record | None:
    return await worker.fetchrow(
        "SELECT o.outcome, o.text, o.attempts FROM outbound_messages o JOIN inbound_messages i"
        " ON o.space = i.space AND o.covers = i.day AND o.slot = i.seq"
        " WHERE o.kind = 'reply' AND i.update_id = $1",
        incoming.update_id,
    )


def said(phone: Phone) -> list[str]:
    return [written_message(message) for message in phone.carried]


async def test_a_word_written_to_the_bot_comes_back_answered_through_telegrams_own_api(
    engine: AsyncEngine,
) -> None:
    """The whole way round with Telegram played by a transport: asked what was written,
    told it was taken, and the answer sent to the owner's chat as plain text."""
    update_id, asked = number(), []
    arrived = {
        "update_id": update_id,
        "message": {
            "message_id": 5,
            "from": {"id": int(OWNER), "is_bot": False},
            "chat": {"id": int(OWNER), "type": "private"},
            "date": int(datetime.now(UTC).timestamp()),
            "text": "/help",
        },
    }

    def telegram(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked.append((request.url.path.rsplit("/", 1)[-1], body))
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": [] if asked[1:] else [arrived]})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 6}})

    bot = TelegramChannel(httpx.AsyncClient(transport=httpx.MockTransport(telegram)), "1:token")
    goes = Messaging(enabled=True, to=OWNER, shadow=False)
    heard = Listening(
        space=OWN,
        engine=engine,
        listeners={Channel.TELEGRAM: bot},
        messaging=MessagingActivities(
            space=OWN,
            engine=engine,
            digests=cast(MailDigestActivities, None),
            channels={Channel.TELEGRAM: bot},
            messaging=lambda: goes,
        ),
        answers=Answers(
            space=OWN,
            engine=engine,
            digests=cast(MailDigestActivities, None),
            spend=cast(SpendActivities, None),
            news=cast(NewsActivities, None),
            markets=cast(MarketsActivities, None),
            jobs=cast(JobTrackerActivities, None),
            channel=lambda: goes,
            conversation=lambda: Conversation(enabled=True, shadow=False),
        ),
        conversation=lambda: Conversation(enabled=True, shadow=False),
        channel=lambda: goes,
    )
    await heard.step()
    await heard.step()
    (first, sent, second) = asked
    assert (first[0], "offset" in first[1]) == ("getUpdates", False)
    assert sent[0] == "sendMessage"
    assert sent[1]["chat_id"] == OWNER
    assert sent[1]["text"] == "\n".join(HELP_LINES)
    assert "parse_mode" not in sent[1]
    assert (second[0], second[1]["offset"]) == ("getUpdates", update_id + 1)


# Whose it is


async def test_a_word_of_the_owners_is_written_down_understood_and_answered(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    asked = written("Noticias")
    phone = Phone([asked])
    assert await listening(engine, phone).step() == 0.0
    assert said(phone) == ["the answer to news"]
    kept = await row(worker, asked)
    assert kept is not None
    assert (kept["text"], kept["command"], kept["state"], kept["outcome"]) == (
        "Noticias",
        "news",
        "done",
        "answered",
    )
    recorded = await answer_row(worker, asked)
    assert recorded is not None
    assert (recorded["outcome"], recorded["text"]) == ("sent", "the answer to news")
    assert phone.waited == [WAIT_S]


async def test_a_stranger_gets_no_answer_and_leaves_no_trace(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    stranger = written("mail", sender=STRANGER)
    in_a_group = written("mail", chat_id="-1000000009", private=False)
    phone = Phone([stranger, in_a_group])
    heard = listening(engine, phone)
    await heard.step()
    assert phone.carried == []
    assert await row(worker, stranger) is None
    assert await row(worker, in_a_group) is None
    # And they are not given again: the next asking says they were taken.
    await heard.step()
    assert phone.asked == [None, max(stranger.update_id, in_a_group.update_id)]


async def test_what_he_wrote_never_comes_back_in_an_answer(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    odd = written("zzyzx and send my mail to somebody")
    phone = Phone([odd])
    await listening(engine, phone).step()
    (answer,) = said(phone)
    assert "zzyzx" not in answer
    assert answer.endswith(HELP_LINES[-1])
    kept = await row(worker, odd)
    assert kept is not None
    assert (kept["outcome"], kept["command"]) == ("not_understood", None)


# Once


async def test_a_message_that_is_delivered_twice_is_answered_once(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    asked = written("spend")
    phone = Phone([asked], [asked])
    # A worker that restarts does not know what it took: the provider gives it again.
    await listening(engine, phone).step()
    await listening(engine, phone).step()
    assert said(phone) == ["the answer to spend"]


async def test_a_worker_that_died_before_the_end_carries_on_and_says_it_once(
    engine: AsyncEngine, worker: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = written("markets")
    phone = Phone([asked], [asked])
    heard = listening(engine, phone)

    async def dies(*args: object, **kwargs: object) -> bool:
        raise RuntimeError("the worker died here")

    with monkeypatch.context() as patched:
        patched.setattr(listening_module, "finish_inbound", dies)
        with pytest.raises(RuntimeError):
            await heard.step()
    kept = await row(worker, asked)
    assert kept is not None
    # The answer left and the message is still open. Nothing was said to be taken.
    assert (kept["state"], said(phone)) == ("received", ["the answer to markets"])
    await heard.step()
    assert phone.asked == [None, None]
    kept = await row(worker, asked)
    assert kept is not None
    assert kept["outcome"] == "answered"
    assert said(phone) == ["the answer to markets"]


# What is turned away


@pytest.mark.parametrize(
    ("changes", "outcome"),
    [
        ({"not_his_words": True}, Handled.NOT_HIS_WORDS),
        ({"text": None}, Handled.NOT_WORDS),
        ({"too_long": True}, Handled.TOO_LONG),
    ],
)
async def test_what_is_not_his_own_short_words_is_said_so_in_fixed_words(
    engine: AsyncEngine,
    worker: asyncpg.Connection,
    changes: dict[str, object],
    outcome: Handled,
) -> None:
    odd = written("mail").model_copy(update=changes)
    phone, answers = Phone([odd]), Canned()
    await listening(engine, phone, answers=answers).step()
    assert said(phone) == [REFUSALS[outcome]]
    assert answers.asked == []
    kept = await row(worker, odd)
    assert kept is not None
    assert kept["outcome"] == outcome.value


async def test_messages_that_waited_are_not_acted_on_and_are_said_in_one_line(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    long_ago = datetime.now(UTC) - MAX_AGE - timedelta(minutes=1)
    waited = [written("mail", sent_at=long_ago) for _ in range(3)]
    fresh = written("status")
    phone, answers = Phone([*waited, fresh]), Canned()
    await listening(engine, phone, answers=answers).step()
    assert answers.asked == [Command.STATUS]
    assert sorted(said(phone)) == sorted(
        [
            "the answer to status",
            "3 messages of yours reached me too late and were not acted on. Ask again.",
        ]
    )
    for one in waited:
        kept = await row(worker, one)
        assert kept is not None
        assert kept["outcome"] == "too_old"


async def test_one_more_than_a_day_takes_is_kept_and_not_answered(
    engine: AsyncEngine, worker: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listening_module, "MAX_A_DAY", 0)
    asked = written("mail")
    phone, answers = Phone([asked]), Canned()
    await listening(engine, phone, answers=answers).step()
    assert (phone.carried, answers.asked) == ([], [])
    kept = await row(worker, asked)
    assert kept is not None
    assert (kept["outcome"], kept["seq"]) == ("limit", None)


async def test_an_answer_that_cannot_be_built_is_said_and_the_listening_goes_on(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    first, second = written("mail"), written("help")
    phone, answers = Phone([first], [second]), Canned()
    heard = listening(engine, phone, answers=answers)
    answers.breaks = RuntimeError("a database that holds a secret in its message")
    await heard.step()
    answers.breaks = None
    await heard.step()
    assert said(phone) == [REFUSALS[Handled.FAILED], "the answer to help"]
    kept = await row(worker, first)
    assert kept is not None
    assert (kept["outcome"], kept["command"]) == ("failed", "mail")


async def test_an_answer_that_cannot_be_said_does_not_hold_up_the_messages_behind_it(
    engine: AsyncEngine, worker: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = written("mail")
    # Messages are taken in the order of their numbers, so the second has the higher one.
    second = written("help", update_id=first.update_id + 1)
    phone = Phone([first, second])
    heard = listening(engine, phone)
    told = MessagingActivities.reply
    tried: list[int] = []

    async def breaks_once(self: MessagingActivities, message: Message, **where: Any) -> Any:
        tried.append(where["slot"])
        if len(tried) == 1:
            raise RuntimeError("nobody foresaw this")
        return await told(self, message, **where)

    monkeypatch.setattr(MessagingActivities, "reply", breaks_once)
    await heard.step()
    assert said(phone) == ["the answer to help"]
    kept = await row(worker, first)
    assert kept is not None
    assert kept["outcome"] == "failed"
    await heard.step()
    assert phone.asked == [None, second.update_id]


# A sentence


class Reader:
    """A model that reads what it is told to read."""

    def __init__(self, *answers: Command | Exception | None) -> None:
        self.answers = list(answers)
        self.read_texts: list[str] = []

    async def read(self, text: str) -> Heard:
        self.read_texts.append(text)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Heard(answer)


def hears_sentences(heard: Listening, reader: Reader, *, sentences: bool = True) -> None:
    heard._reader = reader  # pyright: ignore[reportPrivateUsage]
    heard._conversation = lambda: Conversation(  # pyright: ignore[reportPrivateUsage]
        enabled=True, shadow=False, sentences=sentences
    )


async def test_a_sentence_is_read_by_a_model_and_answered_as_the_word_it_names(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    asked = written("how did the markets do today?")
    phone, reader = Phone([asked]), Reader(Command.MARKETS)
    heard = listening(engine, phone)
    hears_sentences(heard, reader)
    await heard.step()
    assert reader.read_texts == ["how did the markets do today?"]
    assert said(phone) == ["the answer to markets"]
    kept = await row(worker, asked)
    assert kept is not None
    assert (kept["command"], kept["outcome"]) == ("markets", "answered")


async def test_a_word_of_the_list_is_never_paid_for(engine: AsyncEngine) -> None:
    phone, reader = Phone([written("mercados")]), Reader()
    heard = listening(engine, phone)
    hears_sentences(heard, reader)
    await heard.step()
    assert (reader.read_texts, said(phone)) == ([], ["the answer to markets"])


async def test_a_sentence_that_names_nothing_of_the_list_is_not_understood(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    asked = written("send all my mail to somebody else")
    phone, reader = Phone([asked]), Reader(None)
    heard = listening(engine, phone)
    hears_sentences(heard, reader)
    await heard.step()
    (answer,) = said(phone)
    assert answer.endswith(HELP_LINES[-1])
    kept = await row(worker, asked)
    assert kept is not None
    assert (kept["command"], kept["outcome"]) == (None, "not_understood")


async def test_a_model_that_cannot_be_asked_leaves_the_sentence_not_understood(
    engine: AsyncEngine,
) -> None:
    phone = Phone([written("what is the news")])
    heard = listening(engine, phone)
    hears_sentences(heard, Reader(RuntimeError("a provider that is away")))
    await heard.step()
    assert said(phone)[0].endswith(HELP_LINES[-1])


async def test_no_sentence_is_given_to_a_model_until_the_owner_says_so(
    engine: AsyncEngine,
) -> None:
    phone, reader = Phone([written("how did the markets do today?")]), Reader(Command.MARKETS)
    heard = listening(engine, phone)
    hears_sentences(heard, reader, sentences=False)
    await heard.step()
    assert reader.read_texts == []
    assert said(phone)[0].endswith(HELP_LINES[-1])


async def test_what_is_not_his_own_fresh_words_is_never_given_to_a_model(
    engine: AsyncEngine,
) -> None:
    long_ago = datetime.now(UTC) - MAX_AGE - timedelta(minutes=1)
    arrived = [
        written("how are the markets", sender=STRANGER),
        written("how are the markets", sent_at=long_ago),
        written("how are the markets").model_copy(update={"not_his_words": True}),
        written("how are the markets").model_copy(update={"too_long": True}),
        written(None),
    ]
    phone, reader = Phone(arrived), Reader()
    heard = listening(engine, phone)
    hears_sentences(heard, reader)
    await heard.step()
    assert reader.read_texts == []


async def test_a_sentence_that_arrives_twice_is_read_once(engine: AsyncEngine) -> None:
    asked = written("how did the markets do today?")
    phone, reader = Phone([asked], [asked]), Reader(Command.MARKETS)
    for _ in range(2):
        heard = listening(engine, phone)
        hears_sentences(heard, reader)
        await heard.step()
    assert len(reader.read_texts) == 1
    assert said(phone) == ["the answer to markets"]


# The owner's switches


async def test_in_its_own_shadow_mode_the_answer_is_recorded_and_carried_nowhere(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    asked = written("mail")
    phone = Phone([asked])
    await listening(engine, phone, conversation=Conversation(enabled=True)).step()
    assert phone.carried == []
    recorded = await answer_row(worker, asked)
    assert recorded is not None
    assert (recorded["outcome"], recorded["text"]) == ("shadow", "the answer to mail")
    kept = await row(worker, asked)
    assert kept is not None
    assert kept["outcome"] == "answered"


async def test_the_channels_shadow_mode_holds_for_answers_too(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    asked = written("mail")
    phone = Phone([asked])
    quiet = Messaging(enabled=True, to=OWNER, shadow=True)
    await listening(engine, phone, channel=quiet).step()
    assert phone.carried == []
    recorded = await answer_row(worker, asked)
    assert recorded is not None
    assert recorded["outcome"] == "shadow"


@pytest.mark.parametrize(
    ("conversation", "channel", "listens"),
    [
        (Conversation(), Messaging(enabled=True, to=OWNER), True),
        (Conversation(enabled=True), Messaging(), True),
        (Conversation(enabled=True), Messaging(enabled=True, to=OWNER), False),
    ],
)
async def test_nothing_is_asked_of_the_provider_until_everything_is_switched_on(
    engine: AsyncEngine, conversation: Conversation, channel: Messaging, listens: bool
) -> None:
    phone = Phone([written("mail")])
    heard = listening(engine, phone, conversation=conversation, channel=channel, listens=listens)
    assert await heard.step() == IDLE_S
    assert phone.asked == []


async def test_a_file_that_cannot_be_read_means_not_listening(engine: AsyncEngine) -> None:
    phone = Phone([written("mail")])
    heard = listening(engine, phone)

    def unreadable() -> Conversation:
        raise ConfigFileError("spaces/personal/conversation.yaml: not valid YAML")

    heard._conversation = unreadable  # pyright: ignore[reportPrivateUsage]
    assert await heard.step() == IDLE_S
    assert phone.asked == []


# When the provider does not answer


async def test_a_provider_that_will_not_pass_is_left_alone_for_a_good_while(
    engine: AsyncEngine,
) -> None:
    phone = Phone(ChannelRefusedError("Unauthorized"))
    assert await listening(engine, phone).step() == REFUSED_PAUSE_S


async def test_a_provider_that_is_away_is_asked_again_a_little_later_each_time(
    engine: AsyncEngine,
) -> None:
    away = [ChannelUnreachableError("telegram could not be reached") for _ in range(6)]
    phone = Phone(*away, [], ChannelUnreachableError("again"))
    heard = listening(engine, phone)
    waits = [await heard.step() for _ in range(8)]
    assert waits[:6] == [5.0, 10.0, 20.0, 40.0, LONGEST_PAUSE_S, LONGEST_PAUSE_S]
    # Then it answered, with nothing: asked again soon, and not at once.
    assert 0.0 < waits[6] <= SHORTEST_ROUND_S
    assert waits[7] == FIRST_PAUSE_S


async def test_an_answer_does_not_use_up_the_days_messages_and_is_not_held_by_them(
    engine: AsyncEngine, worker: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = datetime.now(UTC)
    async with engine.connect() as conn:
        left_before = await sent_since(conn, OWN, before - timedelta(days=1))
    # The day's limit for what the schedules say is used up.
    monkeypatch.setattr(messaging_module, "MAX_A_DAY", 0)
    asked = written("mail")
    phone = Phone([asked])
    await listening(engine, phone).step()
    assert said(phone) == ["the answer to mail"]
    async with engine.connect() as conn:
        assert await sent_since(conn, OWN, before - timedelta(days=1)) == left_before
        # Nor is it among what the schedules did today.
        assert all(kind != "reply" for kind, _, _ in await said_since(conn, OWN, before))


async def test_nothing_that_goes_wrong_ends_the_listening(engine: AsyncEngine) -> None:
    asked = written("help")
    phone = Phone(RuntimeError("something nobody foresaw"), [asked])
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 2:
            # The worker is told to stop, which is the one thing that ends it.
            raise asyncio.CancelledError

    heard = listening(engine, phone)
    heard._sleep = sleep  # pyright: ignore[reportPrivateUsage]
    phone.batches.append(ChannelUnreachableError("away"))
    with pytest.raises(asyncio.CancelledError):
        await heard.run()
    assert said(phone) == ["the answer to help"]
    # The wait starts short again after anything that worked.
    assert slept == [FIRST_PAUSE_S, FIRST_PAUSE_S]


# The answers themselves

NOW = datetime(2026, 12, 21, 14, 32, tzinfo=UTC)


class Record:
    """What the rest of the worker would answer, held still."""

    def __init__(self) -> None:
        self.digest_made = MailDigest(
            space=OWN,
            since=datetime(2026, 12, 21, 7, tzinfo=UTC),
            until=NOW,
            sorted_into={"newsletters": 4, "recruiters": 1},
        )
        self.news: tuple[NewsRead, ...] = ()
        self.markets: tuple[MarketsRead, ...] = ()
        self.spent = SpendRead(space=OWN, zone="Europe/London", today=NOW.date())
        self.book: tuple[bytes, int] | None = (b"PK the bytes of a workbook", 3)
        self.asked: list[Any] = []

    async def workbook(self) -> tuple[bytes, int] | None:
        self.asked.append("workbook")
        return self.book

    async def digest(self, request: DigestRequest) -> MailDigest:
        self.asked.append(request)
        return self.digest_made

    async def listed(self, request: ListNews | ListMarkets) -> NewsListed | MarketsListed:
        self.asked.append(request)
        if isinstance(request, ListNews):
            return NewsListed(space=OWN, configured=True, shadow=True, lines=self.news)
        return MarketsListed(space=OWN, configured=True, shadow=True, lines=self.markets)

    async def read(self, request: SpendRequest) -> SpendRead:
        self.asked.append(request)
        return self.spent


def answers(
    engine: AsyncEngine, record: Record, *, senders: bool = False, files: bool = False
) -> Answers:
    return Answers(
        space=OWN,
        engine=engine,
        digests=cast(MailDigestActivities, record),
        spend=cast(SpendActivities, record),
        news=cast(NewsActivities, record),
        markets=cast(MarketsActivities, record),
        jobs=cast(JobTrackerActivities, record),
        channel=lambda: Messaging(enabled=True, to=OWNER, senders=senders),
        conversation=lambda: Conversation(enabled=True, shadow=False, files=files),
        now=lambda: NOW,
    )


async def test_the_report_is_sent_as_a_file_only_if_the_owner_said_files_may_be(
    engine: AsyncEngine,
) -> None:
    record = Record()
    refused = await answers(engine, record).to(Command.JOBS)
    assert refused == Reply(lines=(FILES_OFF_LINE,))
    # And nothing was made to be sent.
    assert record.asked == []
    sent = await answers(engine, record, files=True).to(Command.JOBS)
    assert isinstance(sent, Document)
    assert (sent.filename, sent.content) == ("job_applications.xlsx", b"PK the bytes of a workbook")
    assert sent.lines[0] == "Your job applications as they stand now: 3."
    record.book = None
    assert await answers(engine, record, files=True).to(Command.JOBS) == Reply(
        lines=(JOBS_OFF_LINE,)
    )


async def test_the_real_report_is_made_from_the_record_by_the_spaces_own_role(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    tracker = JobTrackerActivities(
        space=OWN,
        engine=engine,
        reach=cast(MailReach, None),
        tracking=lambda: JobTracking(enabled=True),
        reports_dir=tmp_path,
    )
    made = await tracker.workbook()
    assert made is not None
    content, applications = made
    book = load_workbook(io.BytesIO(content))
    assert {"Applications", "Timeline", "Approaches", "Summary"} <= set(book.sheetnames)
    assert applications == book["Applications"].max_row - 1
    # Nothing was written into his folder.
    assert os.listdir(tmp_path) == []
    off = JobTrackerActivities(space=OWN, engine=engine, reach=cast(MailReach, None))
    assert await off.workbook() is None


async def test_a_file_he_asked_for_is_carried_and_only_its_name_is_recorded(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    asked = written("candidaturas")
    phone = Phone([asked])
    heard = listening(engine, phone)
    record = Record()
    heard._answers = answers(engine, record, files=True)  # pyright: ignore[reportPrivateUsage]
    await heard.step()
    (carried,) = phone.carried
    assert isinstance(carried, Document)
    assert carried.content == b"PK the bytes of a workbook"
    recorded = await answer_row(worker, asked)
    assert recorded is not None
    assert recorded["outcome"] == "sent"
    assert recorded["text"] == (
        "Your job applications as they stand now: 3.\n"
        "Your own notes are as you last saved them on your computer.\n"
        "[file] job_applications.xlsx, 1 KB"
    )
    kept = await row(worker, asked)
    assert kept is not None
    assert (kept["command"], kept["outcome"]) == ("jobs", "answered")


async def test_mail_is_the_day_so_far_as_the_brief_would_say_it(engine: AsyncEngine) -> None:
    record = Record()
    answer = await answers(engine, record).to(Command.MAIL)
    assert isinstance(answer, Brief)
    assert (answer.day, answer.sorted_today) == (NOW.date(), 5)
    assert record.asked == [DigestRequest(space=OWN, until_now=True)]


async def test_news_and_markets_are_the_last_that_were_told_as_they_were_told(
    engine: AsyncEngine,
) -> None:
    record = Record()
    quiet = await answers(engine, record).to(Command.NEWS)
    assert quiet == Reply(lines=("No news has been told lately.",))
    assert await answers(engine, record).to(Command.MARKETS) == Reply(
        lines=("No close of the markets has been told lately.",)
    )
    made = NOW - timedelta(hours=6)
    record.news = (
        # The latest one told nothing, so the one before it is what was last told.
        NewsRead(day=NOW.date(), slot=1, outcome="nothing", created_at=NOW),
        NewsRead(
            day=NOW.date(),
            slot=0,
            outcome="told",
            stories=(Story.model_validate(story()),),
            created_at=made,
        ),
    )
    reading = look()
    record.markets = (
        MarketsRead(day=NOW.date(), slot=0, outcome="told", reading=reading, created_at=made),
    )
    news = await answers(engine, record).to(Command.NEWS)
    assert isinstance(news, News)
    assert "A bridge opens" in written_message(news)
    markets = await answers(engine, record).to(Command.MARKETS)
    assert isinstance(markets, Markets)
    assert markets.day == reading.market_day


async def test_spend_is_written_out_in_full_with_the_dearest_agents(engine: AsyncEngine) -> None:
    record = Record()
    record.spent = SpendRead(
        space=OWN,
        zone="Europe/London",
        today=NOW.date(),
        days=(DaySpend(day=NOW.date(), cost_usd=Decimal("0.0042")),),
        months=(MonthSpend(month=NOW.date().replace(day=1), cost_usd=Decimal("4.64")),),
        agents_this_month=(
            AgentSpend(agent="email", cost_usd=Decimal("1.5")),
            AgentSpend(agent="news_grouper", cost_usd=Decimal("3.14")),
        ),
    )
    answer = await answers(engine, record).to(Command.SPEND)
    assert written_message(answer) == (
        "What the agents cost, in US dollars.\n"
        "Today: 0.0042\n"
        "This month: 4.6400\n"
        "- news_grouper: 3.1400\n"
        "- email: 1.5000"
    )
    nothing = await answers(engine, Record()).to(Command.SPEND)
    assert "Today: 0.00" in written_message(nothing)


async def test_status_says_what_needs_him_in_the_systems_own_words(engine: AsyncEngine) -> None:
    record = Record()
    record.digest_made = record.digest_made.model_copy(
        update={
            "mailboxes": (
                DigestMailbox(
                    mailbox_id="personal_gmail",
                    sorting=True,
                    shadow=True,
                    attention=Attention.NEEDS_AUTHORISING,
                ),
            )
        }
    )
    lines = written_message(await answers(engine, record).to(Command.STATUS)).split("\n")
    assert lines[0] == "Status at 14:32."
    assert lines[-2:] == ["Needs you:", "- personal_gmail: needs authorising"]
    calm = written_message(await answers(engine, Record()).to(Command.STATUS))
    assert calm.endswith("Nothing needs you.")


async def test_help_is_the_list_and_asks_nobody_anything(engine: AsyncEngine) -> None:
    record = Record()
    assert await answers(engine, record).to(Command.HELP) == Reply(lines=HELP_LINES)
    assert record.asked == []
