"""What the record of the news lets a worker do, and what the database holds it to
(docs/NEWS.md)."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from core.messaging.models import Channel
from core.news.models import MAX_GROUP, MAX_STORIES, FeedState, Item, Story
from db.engine import create_engine
from db.messaging import NEWS, intend_message
from db.news import begin_news, extras_of, finish_news, recent_news, told_since
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED = "23514", "42501"
NOW = datetime(2026, 12, 23, 8, 15, tzinfo=UTC)
FEEDS = (
    FeedState(outlet="Alpha", section="world", url="https://alpha.example/rss", fresh=3),
    FeedState(outlet="Beta", section="world", url="https://beta.example/rss", problem="stale"),
)


def story(mark: str) -> Story:
    """A story of two outlets. `mark` keeps its items apart from every other test's."""
    items = tuple(
        Item(
            outlet=outlet,
            section="world",
            title=f"A bridge opens {mark}",
            url=f"https://{outlet.lower()}.example/{mark}",
            published=NOW,
        )
        for outlet in ("Alpha", "Beta")
    )
    return Story(
        section="world",
        headline=items[0].title,
        outlets=("Alpha", "Beta"),
        newest=NOW,
        items=items,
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
    return date(1950, 1, 1) + timedelta(days=uuid.uuid4().int % 10_000)


async def begun(engine: AsyncEngine, day: date, slot: int = 0) -> uuid.UUID:
    brief_id = uuid.uuid4()
    async with engine.begin() as conn:
        assert await begin_news(conn, OWN, brief_id=brief_id, day=day, slot=slot)
    return brief_id


async def refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


async def test_a_time_of_a_day_is_taken_once(engine: AsyncEngine, day: date) -> None:
    await begun(engine, day)
    async with engine.begin() as conn:
        assert await begin_news(conn, OWN, brief_id=uuid.uuid4(), day=day, slot=0) is False
    await begun(engine, day, slot=1)
    await begun(engine, day + timedelta(days=20_000))


async def test_what_was_told_is_kept_with_every_item_and_none_is_told_again(
    engine: AsyncEngine, day: date
) -> None:
    brief_id = await begun(engine, day)
    told = story(uuid.uuid4().hex)
    async with engine.begin() as conn:
        closed = await finish_news(
            conn, OWN, brief_id, stories=[told], reason=None, feeds=FEEDS, grouped=True, now=NOW
        )
        assert closed is True
        # Closed is closed: nothing that comes later changes what was told.
        again = await finish_news(
            conn, OWN, brief_id, stories=[], reason="no_news", feeds=(), grouped=False, now=NOW
        )
        assert again is False
        (kept,) = [one for one in await recent_news(conn, OWN, 10) if one.id == brief_id]
        keys = await told_since(conn, OWN, datetime.now(UTC) - timedelta(hours=1))
        later = await told_since(conn, OWN, datetime.now(UTC) + timedelta(hours=1))
    assert (kept.outcome, kept.stories, kept.feeds, kept.grouped) == ("told", (told,), FEEDS, True)
    # The item whose words were shown and the one that was only grouped with it.
    assert {item.key for item in told.items} <= keys
    assert later == frozenset()


async def test_the_most_a_brief_can_hold_fits_in_the_row(engine: AsyncEngine, day: date) -> None:
    """A row the database refuses is a brief that is never closed."""
    brief_id = await begun(engine, day)
    item = Item(
        outlet="o" * 40,
        section="s" * 30,
        title="\u00e9\u6f22" * 100,
        summary="\u00e9\u6f22" * 120,
        url="https://alpha.example/" + "a" * 470,
        published=NOW,
    )
    full = Story(
        section=item.section,
        headline=item.title,
        summary=item.summary,
        outlets=tuple(f"{n}" + "o" * 38 for n in range(MAX_GROUP)),
        newest=NOW,
        items=(item,) * MAX_GROUP,
    )
    feeds = tuple(
        FeedState(
            outlet="o" * 40, section="s" * 30, url="https://a.example/" + "u" * 280, problem="stale"
        )
        for _ in range(40)
    )
    async with engine.begin() as conn:
        assert await finish_news(
            conn,
            OWN,
            brief_id,
            stories=[full] * MAX_STORIES,
            reason=None,
            feeds=feeds,
            grouped=True,
            now=NOW,
        )


async def test_the_briefs_asked_for_by_hand_are_counted_apart(
    engine: AsyncEngine, day: date
) -> None:
    await begun(engine, day, slot=0)
    await begun(engine, day, slot=50)
    await begun(engine, day, slot=51)
    async with engine.connect() as conn:
        assert await extras_of(conn, OWN, day) == 2


@pytest.mark.parametrize(
    "values",
    [
        # Told and nothing in it, and nothing told with no reason or with a story.
        "outcome = 'told'",
        "outcome = 'told', reason = 'x', stories = '[1]'",
        "outcome = 'nothing'",
        "outcome = 'nothing', reason = 'x', stories = '[1]'",
        "outcome = 'sent', reason = 'x'",
    ],
)
async def test_the_database_refuses_a_brief_that_says_two_things(
    engine: AsyncEngine, worker: asyncpg.Connection, day: date, values: str
) -> None:
    brief_id = await begun(engine, day)
    sql = f"UPDATE news_briefs SET state = 'done', finished_at = now(), {values} WHERE id = $1"
    assert await refused(worker, sql, brief_id) == CHECK


async def test_a_worker_cannot_rewrite_or_remove_a_brief(
    engine: AsyncEngine, worker: asyncpg.Connection, day: date
) -> None:
    brief_id = await begun(engine, day)
    for sql in (
        "UPDATE news_briefs SET day = '2000-01-01' WHERE id = $1",
        "UPDATE news_briefs SET created_at = now() WHERE id = $1",
        "DELETE FROM news_briefs WHERE id = $1",
    ):
        assert await refused(worker, sql, brief_id) == DENIED


async def test_a_space_sees_no_news_of_the_other(
    engine: AsyncEngine, database: Database, day: date
) -> None:
    brief_id = await begun(engine, day)
    other = await database.connect(OTHER.db_role)
    try:
        assert await other.fetch("SELECT id FROM news_briefs WHERE id = $1", brief_id) == []
        insert = "INSERT INTO news_briefs (space, id, day, slot) VALUES ($1, $2, $3, 0)"
        assert await refused(other, insert, OWN.value, uuid.uuid4(), day) == DENIED
    finally:
        await other.close()


async def test_the_news_of_a_time_of_a_day_is_one_message(
    engine: AsyncEngine, worker: asyncpg.Connection, day: date
) -> None:
    async def intend(slot: int) -> uuid.UUID:
        async with engine.begin() as conn:
            attempt = await intend_message(
                conn,
                OWN,
                message_id=uuid.uuid4(),
                channel=Channel.TELEGRAM,
                kind=NEWS,
                covers=day,
                slot=slot,
                text="x",
            )
        return attempt.id

    assert await intend(0) == await intend(0) != await intend(50)
    sql = (
        "INSERT INTO outbound_messages (space, id, channel, kind, covers, slot, text)"
        " VALUES ($1, $2, 'telegram', 'gossip', $3, 0, 'x')"
    )
    assert await refused(worker, sql, OWN.value, uuid.uuid4(), day) == CHECK
