"""What the record of things said to the owner lets a worker do, and what it does not
(docs/MESSAGING.md).

The point of the table is an order: an attempt is written before a provider is called and
closed after it answered. These tests pin down that the database holds that order, and
the space boundary, whatever the code above does.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from core.messaging.models import Channel, Outcome
from db.engine import create_engine
from db.messaging import (
    BRIEF,
    finish_message,
    intend_message,
    recent_messages,
    sent_since,
    start_attempt,
)
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED, UNIQUE = "23514", "42501", "23505"
NOW = datetime(2026, 12, 21, 8, tzinfo=UTC)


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
    # Far enough from any other test's day that the unique key is this test's own.
    return date(1990, 1, 1) + timedelta(days=uuid.uuid4().int % 10_000)


async def _refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


async def test_an_attempt_is_written_before_anybody_is_called(
    engine: AsyncEngine, day: date
) -> None:
    async with engine.begin() as conn:
        attempt = await intend_message(
            conn,
            OWN,
            message_id=uuid.uuid4(),
            channel=Channel.TELEGRAM,
            kind=BRIEF,
            covers=day,
            text="Mail of a quiet day.",
        )
    # Written down, nothing tried, no end. That is what a crash leaves behind.
    assert (attempt.outcome, attempt.attempts, attempt.unfinished) == (None, 0, True)
    assert (attempt.covers, attempt.text) == (day, "Mail of a quiet day.")


async def test_a_day_can_only_be_said_once(engine: AsyncEngine, day: date) -> None:
    first, second = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as conn:
        kept = await intend_message(
            conn,
            OWN,
            message_id=first,
            channel=Channel.TELEGRAM,
            kind=BRIEF,
            covers=day,
            text="the first",
        )
        # The second start of a schedule finds the first one's row and makes none.
        again = await intend_message(
            conn,
            OWN,
            message_id=second,
            channel=Channel.TELEGRAM,
            kind=BRIEF,
            covers=day,
            text="the second",
        )
    assert again.id == kept.id == first
    assert again.text == "the first"


async def test_the_database_holds_one_a_day_and_not_only_the_code(
    worker: asyncpg.Connection, day: date
) -> None:
    insert = (
        "INSERT INTO outbound_messages (space, id, channel, kind, covers, text)"
        " VALUES ('personal', $1, 'telegram', 'brief', $2, 'x')"
    )
    await worker.execute(insert, uuid.uuid4(), day)
    assert await _refused(worker, insert, uuid.uuid4(), day) == UNIQUE


async def test_an_attempt_is_closed_with_how_it_ended(engine: AsyncEngine, day: date) -> None:
    message_id = uuid.uuid4()
    async with engine.begin() as conn:
        await intend_message(
            conn,
            OWN,
            message_id=message_id,
            channel=Channel.TELEGRAM,
            kind=BRIEF,
            covers=day,
            text="x",
        )
        assert await start_attempt(conn, OWN, message_id) == 1
        assert await finish_message(
            conn, OWN, message_id, outcome=Outcome.SENT, detail=None, now=NOW
        )
        # Closing it twice changes nothing: the first answer stands.
        assert not await finish_message(
            conn, OWN, message_id, outcome=Outcome.REFUSED, detail="no", now=NOW
        )
    async with engine.connect() as conn:
        (said,) = [one for one in await recent_messages(conn, OWN, 50) if one.id == message_id]
    assert (said.outcome, said.attempts, said.finished_at) == (Outcome.SENT, 1, NOW)


async def test_only_what_left_counts_against_the_day(engine: AsyncEngine, day: date) -> None:
    async def close(covers: date, outcome: Outcome) -> None:
        message_id = uuid.uuid4()
        async with engine.begin() as conn:
            await intend_message(
                conn,
                OWN,
                message_id=message_id,
                channel=Channel.TELEGRAM,
                kind=BRIEF,
                covers=covers,
                text="x",
            )
            await finish_message(conn, OWN, message_id, outcome=outcome, detail=None, now=NOW)

    async with engine.connect() as conn:
        before = await sent_since(conn, OWN, NOW - timedelta(days=1))
    await close(day, Outcome.SENT)
    await close(day + timedelta(days=1), Outcome.SHADOW)
    await close(day + timedelta(days=2), Outcome.REFUSED)
    async with engine.connect() as conn:
        after = await sent_since(conn, OWN, NOW - timedelta(days=1))
        # A day the owner was not told about on an older clock does not count either.
        later = await sent_since(conn, OWN, NOW + timedelta(seconds=1))
    # Shadow mode carried nothing and a refusal arrived nowhere: neither is a send.
    assert after - before == 1
    assert later == 0


async def test_a_worker_writes_what_it_says_and_cannot_rewrite_the_record(
    worker: asyncpg.Connection, day: date
) -> None:
    message_id = uuid.uuid4()
    await worker.execute(
        "INSERT INTO outbound_messages (space, id, channel, kind, covers, text)"
        " VALUES ('personal', $1, 'telegram', 'brief', $2, 'x')",
        message_id,
        day,
    )
    # It says how an attempt went.
    await worker.execute(
        "UPDATE outbound_messages SET state = 'done', outcome = 'sent', finished_at = now()"
        " WHERE id = $1",
        message_id,
    )
    # It cannot take an attempt off the record.
    assert await _refused(worker, "DELETE FROM outbound_messages WHERE id = $1", message_id) == (
        DENIED
    )
    # Nor change what a message was about, nor move it to the other space.
    for column, value in (("covers", "'1999-01-01'"), ("space", "'synaption'"), ("text", "'y'")):
        refused = await _refused(
            worker,
            f"UPDATE outbound_messages SET {column} = {value} WHERE id = $1",
            message_id,
        )
        assert refused == DENIED, column


async def test_an_attempt_is_over_when_it_has_an_outcome_and_not_before(
    worker: asyncpg.Connection, day: date
) -> None:
    message_id = uuid.uuid4()
    await worker.execute(
        "INSERT INTO outbound_messages (space, id, channel, kind, covers, text)"
        " VALUES ('personal', $1, 'telegram', 'brief', $2, 'x')",
        message_id,
        day,
    )
    for values in (
        "state = 'done'",
        "state = 'done', finished_at = now()",
        "outcome = 'sent'",
        "state = 'done', outcome = 'nonsense', finished_at = now()",
    ):
        refused = await _refused(
            worker, f"UPDATE outbound_messages SET {values} WHERE id = $1", message_id
        )
        assert refused == CHECK, values


async def test_a_worker_sees_only_its_own_spaces_record(
    database: Database, worker: asyncpg.Connection, day: date
) -> None:
    other = await database.connect(OTHER.db_role)
    try:
        await other.execute(
            "INSERT INTO outbound_messages (space, id, channel, kind, covers, text)"
            " VALUES ('synaption', $1, 'telegram', 'brief', $2, 'theirs')",
            uuid.uuid4(),
            day,
        )
        # The same day, in each space, and neither sees the other's.
        await worker.execute(
            "INSERT INTO outbound_messages (space, id, channel, kind, covers, text)"
            " VALUES ('personal', $1, 'telegram', 'brief', $2, 'mine')",
            uuid.uuid4(),
            day,
        )
        mine = await worker.fetch("SELECT text FROM outbound_messages WHERE covers = $1", day)
        assert [row["text"] for row in mine] == ["mine"]
        # And it cannot write into the other space either.
        refused = await _refused(
            worker,
            "INSERT INTO outbound_messages (space, id, channel, kind, covers, text)"
            " VALUES ('synaption', $1, 'telegram', 'brief', $2, 'not mine')",
            uuid.uuid4(),
            day + timedelta(days=1),
        )
        assert refused == DENIED
    finally:
        await other.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [("channel", "'signal'"), ("kind", "'poem'"), ("text", "repeat('x', 4001)")],
)
async def test_the_record_takes_no_channel_or_kind_it_does_not_know(
    worker: asyncpg.Connection, day: date, column: str, value: str
) -> None:
    columns = {"channel": "'telegram'", "kind": "'brief'", "text": "'x'"} | {column: value}
    refused = await _refused(
        worker,
        "INSERT INTO outbound_messages (space, id, channel, kind, covers, text)"
        f" VALUES ('personal', $1, {columns['channel']}, {columns['kind']}, $2,"
        f" {columns['text']})",
        uuid.uuid4(),
        day,
    )
    assert refused == CHECK


async def _an_attempt_that_went_out(engine: AsyncEngine, day: date) -> uuid.UUID:
    async with engine.begin() as conn:
        attempt = await intend_message(
            conn,
            OWN,
            message_id=uuid.uuid4(),
            channel=Channel.TELEGRAM,
            kind=BRIEF,
            covers=day,
            text="Mail of a day that was asked for twice.",
        )
        await start_attempt(conn, OWN, attempt.id)
    return attempt.id


async def _outcome_of(engine: AsyncEngine, message_id: uuid.UUID) -> Outcome | None:
    async with engine.connect() as conn:
        return next(
            one.outcome for one in await recent_messages(conn, OWN, 30) if one.id == message_id
        )


async def test_the_attempt_that_went_out_has_the_last_word_on_how_it_ended(
    engine: AsyncEngine, day: date
) -> None:
    """While an attempt is out, somebody else finds it open and writes it off as not
    known. When the attempt comes back with what really happened, that is what stays."""
    message_id = await _an_attempt_that_went_out(engine, day)
    async with engine.begin() as conn:
        await finish_message(
            conn, OWN, message_id, outcome=Outcome.OUTCOME_UNKNOWN, detail="written off", now=NOW
        )
    async with engine.begin() as conn:
        settled = await finish_message(
            conn, OWN, message_id, outcome=Outcome.SENT, detail=None, now=NOW, came_back=True
        )
    assert settled is True
    assert await _outcome_of(engine, message_id) is Outcome.SENT


async def test_nobody_else_may_change_an_attempt_that_was_written_off(
    engine: AsyncEngine, day: date
) -> None:
    # Only the attempt that went out knows more than "not known". Anybody else who
    # closes it again is guessing, and the record keeps what it has.
    message_id = await _an_attempt_that_went_out(engine, day)
    async with engine.begin() as conn:
        await finish_message(
            conn, OWN, message_id, outcome=Outcome.OUTCOME_UNKNOWN, detail=None, now=NOW
        )
        again = await finish_message(
            conn, OWN, message_id, outcome=Outcome.SENT, detail=None, now=NOW
        )
    assert again is False
    assert await _outcome_of(engine, message_id) is Outcome.OUTCOME_UNKNOWN


@pytest.mark.parametrize("ended", [Outcome.SENT, Outcome.REFUSED, Outcome.UNREACHABLE])
async def test_coming_back_replaces_a_write_off_and_no_other_ending(
    engine: AsyncEngine, day: date, ended: Outcome
) -> None:
    message_id = await _an_attempt_that_went_out(engine, day)
    async with engine.begin() as conn:
        await finish_message(conn, OWN, message_id, outcome=ended, detail=None, now=NOW)
        replaced = await finish_message(
            conn,
            OWN,
            message_id,
            outcome=Outcome.DAY_LIMIT_REACHED,
            detail=None,
            now=NOW,
            came_back=True,
        )
    assert replaced is False
    assert await _outcome_of(engine, message_id) is ended
