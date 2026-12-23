"""What the record of the markets lets a worker do, and what the database holds it to
(docs/MARKETS.md)."""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from core.messaging.models import Channel
from db.engine import create_engine
from db.markets import FIRST_EXTRA, begin_markets, extras_of, finish_markets, recent_markets
from db.messaging import MARKETS, intend_message
from tests.db.catalog import sqlstate
from tests.db.conftest import Database
from tests.unit.test_markets import look

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED = "23514", "42501"
NOW = datetime(2030, 1, 24, 8, 30, tzinfo=UTC)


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
    return date(1950, 1, 1) + timedelta(days=uuid.uuid4().int % 10_000)


async def begun(engine: AsyncEngine, day: date, slot: int = 0) -> uuid.UUID:
    brief_id = uuid.uuid4()
    async with engine.begin() as conn:
        assert await begin_markets(conn, OWN, brief_id=brief_id, day=day, slot=slot)
    return brief_id


async def refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


async def test_a_time_of_a_day_is_taken_once_and_those_by_hand_are_counted(
    engine: AsyncEngine, day: date
) -> None:
    await begun(engine, day)
    await begun(engine, day, slot=FIRST_EXTRA)
    async with engine.begin() as conn:
        assert await begin_markets(conn, OWN, brief_id=uuid.uuid4(), day=day, slot=0) is False
        assert await extras_of(conn, OWN, day) == 1


async def test_what_was_told_is_kept_as_it_was_and_closed_once(
    engine: AsyncEngine, day: date
) -> None:
    brief_id, reading = await begun(engine, day), look()
    async with engine.begin() as conn:
        assert await finish_markets(conn, OWN, brief_id, reading=reading, reason=None, now=NOW)
        assert not await finish_markets(conn, OWN, brief_id, reading=None, reason="x", now=NOW)
        (kept,) = [one for one in await recent_markets(conn, OWN, 10) if one.id == brief_id]
    assert (kept.outcome, kept.reason, kept.reading) == ("told", None, reading)


async def test_a_look_that_read_nothing_is_closed_with_why(engine: AsyncEngine, day: date) -> None:
    brief_id = await begun(engine, day)
    async with engine.begin() as conn:
        assert await finish_markets(conn, OWN, brief_id, reading=None, reason="not_read", now=NOW)
        (kept,) = [one for one in await recent_markets(conn, OWN, 10) if one.id == brief_id]
    assert (kept.outcome, kept.reason, kept.reading) == ("nothing", "not_read", None)


@pytest.mark.parametrize(
    "change",
    [
        "state = 'done', finished_at = now(), outcome = 'told'",
        "state = 'done', finished_at = now(), outcome = 'told', reading = '{\"figures\": []}'",
        "state = 'done', finished_at = now(), outcome = 'told', reading = '{}'",
        "state = 'done', finished_at = now(), outcome = 'told', reason = 'x',"
        " reading = '{\"figures\": [1]}'",
        "state = 'done', finished_at = now(), outcome = 'nothing'",
        "state = 'done', finished_at = now(), outcome = 'maybe', reason = 'x'",
        "state = 'done', outcome = 'nothing', reason = 'x'",
        "outcome = 'nothing', reason = 'x'",
        "reason = repeat('x', 61)",
        "reading = to_jsonb(repeat('x', 60001))",
    ],
)
async def test_the_database_refuses_a_row_that_says_two_things(
    worker: asyncpg.Connection, engine: AsyncEngine, day: date, change: str
) -> None:
    brief_id = await begun(engine, day)
    sql = f"UPDATE market_briefs SET {change} WHERE id = $1"
    assert await refused(worker, sql, brief_id) == CHECK


async def test_a_worker_reads_and_writes_its_own_space_and_deletes_nothing(
    database: Database, worker: asyncpg.Connection, engine: AsyncEngine, day: date
) -> None:
    brief_id = await begun(engine, day)
    other = await database.connect(OTHER.db_role)
    try:
        seen = await other.fetchval("SELECT count(*) FROM market_briefs WHERE id = $1", brief_id)
        assert seen == 0
    finally:
        await other.close()
    insert = "INSERT INTO market_briefs (space, id, day, slot) VALUES ($1, $2, $3, 0)"
    assert await refused(worker, insert, OTHER.value, uuid.uuid4(), day) == DENIED
    assert await refused(worker, "DELETE FROM market_briefs WHERE id = $1", brief_id) == DENIED
    move = "UPDATE market_briefs SET day = day + 1 WHERE id = $1"
    assert await refused(worker, move, brief_id) == DENIED


async def test_the_most_a_look_can_hold_fits_in_the_row_and_in_a_message(
    engine: AsyncEngine, day: date
) -> None:
    assert len(json.dumps(look().model_dump(mode="json"))) < 20_000
    async with engine.begin() as conn:
        attempt = await intend_message(
            conn,
            OWN,
            message_id=uuid.uuid4(),
            channel=Channel.TELEGRAM,
            kind=MARKETS,
            covers=day,
            slot=0,
            text="Markets.",
        )
    assert attempt.outcome is None
