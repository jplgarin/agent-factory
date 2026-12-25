"""What the record of the owner's messages lets a worker do, and what it does not
(docs/CONVERSATION.md).

A message is written down before anything is done about it, under the number its provider
gave it. These tests pin down that the database holds that: what arrives twice is one
message, a day has so many places and no more, and what he wrote cannot be changed
afterwards or read from the other space, whatever the code above does.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from core.messaging.inbound import Command, Handled
from core.messaging.models import Channel
from db.engine import create_engine
from db.inbound import Received, finish_inbound, receive_message
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED, UNIQUE = "23514", "42501", "23505"
INSERT = (
    "INSERT INTO inbound_messages (space, id, channel, update_id, day, seq, sent_at, text)"
    " VALUES ($1, $2, 'telegram', $3, $4, $5, now(), 'help')"
)


@pytest.fixture
async def worker(database: Database) -> AsyncIterator[asyncpg.Connection]:
    conn = await database.connect(OWN.db_role)
    yield conn
    await conn.close()


@pytest.fixture
async def engine(database: Database) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database.space_url(OWN))
    yield engine
    await engine.dispose()


@pytest.fixture
def day() -> date:
    # Far enough from any other test's day that the places of the day are this test's own.
    return date(1960, 1, 1) + timedelta(days=uuid.uuid4().int % 10_000)


def number() -> int:
    return uuid.uuid4().int % 10**15


WRITTEN = datetime(2026, 12, 21, 12, tzinfo=UTC)


async def take(
    engine: AsyncEngine,
    day: date,
    update_id: int,
    *,
    limit: int = 100,
    since: datetime,
    sent_at: datetime = WRITTEN,
) -> Received:
    now = datetime.now(UTC)
    async with engine.begin() as conn:
        return await receive_message(
            conn,
            OWN,
            message_id=uuid.uuid4(),
            channel=Channel.TELEGRAM,
            update_id=update_id,
            day=day,
            sent_at=sent_at,
            text="help",
            since=since,
            limit=limit,
            now=now,
        )


async def _refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


async def test_a_message_is_written_down_before_anything_is_done_about_it(
    engine: AsyncEngine, day: date
) -> None:
    received = await take(engine, day, number(), since=datetime.now(UTC))
    # Written down, with its place in the day, and no end. That is what a crash leaves.
    assert (received.new, received.seq, received.outcome) == (True, 0, None)
    assert received.unfinished


async def test_what_arrives_twice_is_one_message(engine: AsyncEngine, day: date) -> None:
    update_id, since = number(), datetime.now(UTC)
    first = await take(engine, day, update_id, since=since)
    again = await take(engine, day, update_id, since=since)
    assert (again.id, again.seq, again.new) == (first.id, first.seq, False)


async def test_a_number_the_provider_uses_again_is_another_message(
    engine: AsyncEngine, day: date
) -> None:
    # Telegram starts its numbers somewhere else after a quiet week.
    update_id, since = number(), datetime.now(UTC)
    first = await take(engine, day, update_id, since=since)
    later = await take(engine, day, update_id, since=since, sent_at=WRITTEN + timedelta(days=9))
    assert (later.new, later.seq) == (True, 1)
    assert later.id != first.id


async def test_each_message_of_a_day_takes_the_next_place(engine: AsyncEngine, day: date) -> None:
    since = datetime.now(UTC)
    places = [(await take(engine, day, number(), since=since)).seq for _ in range(3)]
    assert places == [0, 1, 2]


async def test_one_more_than_a_day_takes_gets_no_place_and_is_closed_at_once(
    engine: AsyncEngine, day: date
) -> None:
    since = datetime.now(UTC)
    for _ in range(2):
        await take(engine, day, number(), limit=2, since=since)
    over = await take(engine, day, number(), limit=2, since=since)
    assert (over.new, over.seq, over.outcome) == (True, None, Handled.LIMIT)
    # And it stays what it is when the provider gives it again.
    assert over.unfinished is False


async def test_a_message_is_closed_once_with_what_became_of_it(
    engine: AsyncEngine, worker: asyncpg.Connection, day: date
) -> None:
    update_id = number()
    received = await take(engine, day, update_id, since=datetime.now(UTC))
    now = datetime.now(UTC)
    async with engine.begin() as conn:
        closed = await finish_inbound(
            conn, OWN, received.id, outcome=Handled.ANSWERED, command=Command.NEWS, now=now
        )
        again = await finish_inbound(
            conn, OWN, received.id, outcome=Handled.FAILED, command=None, now=now
        )
    assert (closed, again) == (True, False)
    assert received.unfinished
    row = await worker.fetchrow(
        "SELECT state, outcome, command FROM inbound_messages WHERE id = $1", received.id
    )
    assert row is not None
    assert tuple(row) == ("done", "answered", "news")
    assert (await take(engine, day, update_id, since=now)).outcome is Handled.ANSWERED


async def test_the_database_holds_one_row_for_one_message_and_one_place(
    worker: asyncpg.Connection, day: date
) -> None:
    update_id = number()
    at = "'2026-12-21 12:00+00'"
    once = INSERT.replace("now()", at)
    await worker.execute(once, OWN.value, uuid.uuid4(), update_id, day, 0)
    twice = await _refused(worker, once, OWN.value, uuid.uuid4(), update_id, day, 1)
    same_place = await _refused(worker, INSERT, OWN.value, uuid.uuid4(), number(), day, 0)
    assert (twice, same_place) == (UNIQUE, UNIQUE)
    assert await _refused(worker, INSERT, OWN.value, uuid.uuid4(), number(), day, 100) == CHECK


async def test_what_he_wrote_cannot_be_changed_or_taken_away(
    worker: asyncpg.Connection, day: date
) -> None:
    message_id = uuid.uuid4()
    await worker.execute(INSERT, OWN.value, message_id, number(), day, 0)
    assert await _refused(worker, "DELETE FROM inbound_messages WHERE id = $1", message_id) == (
        DENIED
    )
    for column, value in (
        ("text", "'send my mail to somebody'"),
        ("update_id", "1"),
        ("day", "'2000-01-01'"),
        ("seq", "5"),
        ("space", "'synaption'"),
        ("sent_at", "now()"),
    ):
        assert (
            await _refused(
                worker, f"UPDATE inbound_messages SET {column} = {value} WHERE id = $1", message_id
            )
            == DENIED
        )


async def test_his_words_can_be_emptied_and_never_rewritten(
    worker: asyncpg.Connection, day: date
) -> None:
    """What he told his trainer is kept sealed elsewhere, so the words of that message
    are emptied here. Emptied is all: no other words can be put in their place."""
    message_id = uuid.uuid4()
    await worker.execute(INSERT, OWN.value, message_id, number(), day, 0)
    rewrite = "UPDATE inbound_messages SET text = 'something he never wrote' WHERE id = $1"
    assert await _refused(worker, rewrite, message_id) == DENIED
    await worker.execute("UPDATE inbound_messages SET text = NULL WHERE id = $1", message_id)
    kept = await worker.fetchrow(
        "SELECT text, update_id, day FROM inbound_messages WHERE id = $1", message_id
    )
    assert kept is not None
    assert kept["text"] is None
    # That it arrived, and when, is still on record. And empty stays empty.
    assert kept["day"] == day
    assert await _refused(worker, rewrite, message_id) == DENIED


async def test_an_end_is_an_end_the_database_knows(worker: asyncpg.Connection, day: date) -> None:
    message_id = uuid.uuid4()
    await worker.execute(INSERT, OWN.value, message_id, number(), day, 0)
    for values in (
        "state = 'done'",
        "outcome = 'answered'",
        "state = 'done', outcome = 'obeyed', finished_at = now()",
    ):
        assert (
            await _refused(
                worker, f"UPDATE inbound_messages SET {values} WHERE id = $1", message_id
            )
            == CHECK
        )
    # One with no place in its day can only have been one too many.
    placeless = uuid.uuid4()
    await worker.execute(INSERT, OWN.value, placeless, number(), day, None)
    assert (
        await _refused(
            worker,
            "UPDATE inbound_messages SET state = 'done', outcome = 'answered',"
            " finished_at = now() WHERE id = $1",
            placeless,
        )
        == CHECK
    )


async def test_one_space_neither_reads_nor_writes_the_others_messages(
    database: Database, worker: asyncpg.Connection, day: date
) -> None:
    message_id = uuid.uuid4()
    await worker.execute(INSERT, OWN.value, message_id, number(), day, 0)
    other = await database.connect(OTHER.db_role)
    try:
        assert await other.fetch("SELECT id FROM inbound_messages WHERE id = $1", message_id) == []
        refused = await _refused(other, INSERT, OWN.value, uuid.uuid4(), number(), day, 1)
        assert refused == DENIED
    finally:
        await other.close()
