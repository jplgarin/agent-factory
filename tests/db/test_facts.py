"""What the record of the facts lets a worker do, and what the database holds it to
(docs/FACTS.md): one fact for each time of a day, and no checked fact without its claim
and three sources, whatever the code above says."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from core.facts.models import MAX_CANDIDATES, MAX_PASSAGES, MAX_STATEMENTS, Judged, Source
from core.messaging.models import Channel
from db.engine import create_engine
from db.facts import Rejected, begin_fact, extras_of, finish_fact, past_claims, recent_facts
from db.messaging import BRIEF, FACT, intend_message
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED = "23514", "42501"
NOW = datetime(2026, 12, 23, 10, 30, tzinfo=UTC)
CLAIM = "The first speeding fine in Britain was given in 1896."
SOURCES = tuple(
    Source(site=f"{name}.example", url=f"https://{name}.example/", quotes=("In 1896.",))
    for name in "abc"
)
STATED = (
    Judged(text=CLAIM, stated_by=tuple(source.site for source in SOURCES)),
    Judged(text="A detail.", why="too_few_sources", stated_by=("a.example",)),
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
    fact_id = uuid.uuid4()
    async with engine.begin() as conn:
        assert await begin_fact(conn, OWN, fact_id=fact_id, day=day, slot=slot, topic="motoring")
    return fact_id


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
        again = await begin_fact(
            conn, OWN, fact_id=uuid.uuid4(), day=day, slot=0, topic="another subject"
        )
        assert again is False
    # The next of the day is another one, and so is the same one a day later.
    await begun(engine, day, slot=1)
    await begun(engine, day + timedelta(days=20_000))


async def test_a_checked_fact_keeps_its_sources_and_what_was_dropped(
    engine: AsyncEngine, day: date
) -> None:
    fact_id = await begun(engine, day)
    dropped = [
        Rejected(
            claim="Another claim.",
            why="contradicted",
            found=SOURCES,
            stated_by=(SOURCES[0].site,),
            against=(SOURCES[1].site,),
        )
    ]
    async with engine.begin() as conn:
        closed = await finish_fact(
            conn,
            OWN,
            fact_id,
            claim=CLAIM,
            reason=None,
            statements=STATED,
            sources=SOURCES,
            rejected=dropped,
            now=NOW,
        )
        assert closed is True
        # Closed is closed: nothing that comes later changes what was told.
        again = await finish_fact(
            conn,
            OWN,
            fact_id,
            claim=None,
            reason="none_checked",
            statements=(),
            sources=(),
            rejected=(),
            now=NOW,
        )
        assert again is False
        (told,) = [one for one in await recent_facts(conn, OWN, 30) if one.id == fact_id]
        past = await past_claims(conn, OWN, 40)
    assert (told.outcome, told.claim, told.sources) == ("checked", CLAIM, SOURCES)
    assert told.statements == STATED
    assert told.rejected == tuple(dropped)
    # Neither what was told nor what was dropped is to be proposed again.
    assert past[:2] == [CLAIM, "Another claim."]


async def test_the_most_a_search_can_bring_fits_in_the_row(engine: AsyncEngine, day: date) -> None:
    """A row the database refuses is a fact that is never closed."""
    fact_id = await begun(engine, day)
    # Two lines of each site, and not all of them in our alphabet.
    lines = tuple(f"{n} " + "\u00e9\u6f22" * 74 for n in range(2))
    found = tuple(
        Source(site=f"s{n}.example", url=f"https://s{n}.example/" + "a" * 470, quotes=lines)
        for n in range(MAX_PASSAGES // 2)
    )
    dropped = [
        Rejected(claim=f"{n} " + "c" * 300, why="too_few_sources", found=found)
        for n in range(MAX_CANDIDATES)
    ]
    sites = tuple(one.site for one in found)
    judged = [Judged(text="d" * 300, stated_by=sites) for _ in range(MAX_STATEMENTS)]
    async with engine.begin() as conn:
        assert await finish_fact(
            conn,
            OWN,
            fact_id,
            claim=CLAIM,
            reason=None,
            statements=judged,
            sources=found,
            rejected=dropped,
            now=NOW,
        )


async def test_a_claim_dropped_before_its_evidence_was_kept_can_still_be_read(
    engine: AsyncEngine, worker: asyncpg.Connection, day: date
) -> None:
    fact_id = await begun(engine, day)
    await worker.execute(
        "UPDATE facts SET state = 'done', finished_at = now(), outcome = 'nothing',"
        " reason = 'none_checked', rejected = $2 WHERE id = $1",
        fact_id,
        '[{"claim": "An old one.", "why": "too_few_sources"}]',
    )
    async with engine.connect() as conn:
        (old,) = [one for one in await recent_facts(conn, OWN, 30) if one.id == fact_id]
    assert old.rejected == (Rejected(claim="An old one.", why="too_few_sources"),)


async def test_the_facts_asked_for_by_hand_are_counted_apart(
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
        # Told without anybody stating it, or with two.
        "outcome = 'checked', claim = 'A claim.'",
        "outcome = 'checked', claim = 'A claim.', sources = '[1, 2]'",
        # Checked and with no claim, and a claim that was not checked.
        "outcome = 'checked', sources = '[1, 2, 3]'",
        "outcome = 'nothing', reason = 'x', claim = 'A claim.', sources = '[1, 2, 3]'",
        "outcome = 'nothing'",
        "outcome = 'told', reason = 'x'",
        # A sentence that was told with two sites, or with none named.
        "outcome = 'checked', claim = 'A claim.', sources = '[1, 2, 3]',"
        ' statements = \'[{"why": null, "stated_by": ["a", "b"]}]\'',
        "outcome = 'checked', claim = 'A claim.', sources = '[1, 2, 3]',"
        " statements = '[{\"why\": null}]'",
    ],
)
async def test_the_database_refuses_a_fact_nobody_states(
    engine: AsyncEngine, worker: asyncpg.Connection, day: date, values: str
) -> None:
    fact_id = await begun(engine, day)
    sql = f"UPDATE facts SET state = 'done', finished_at = now(), {values} WHERE id = $1"
    assert await refused(worker, sql, fact_id) == CHECK


async def test_a_worker_cannot_rewrite_or_remove_what_a_fact_was_about(
    engine: AsyncEngine, worker: asyncpg.Connection, day: date
) -> None:
    fact_id = await begun(engine, day)
    for sql in (
        "UPDATE facts SET topic = 'x' WHERE id = $1",
        "UPDATE facts SET created_at = now() WHERE id = $1",
        "DELETE FROM facts WHERE id = $1",
    ):
        assert await refused(worker, sql, fact_id) == DENIED


async def test_a_space_sees_no_facts_of_the_other(
    engine: AsyncEngine, database: Database, day: date
) -> None:
    fact_id = await begun(engine, day)
    other = await database.connect(OTHER.db_role)
    try:
        assert await other.fetch("SELECT id FROM facts WHERE id = $1", fact_id) == []
        insert = "INSERT INTO facts (space, id, day, slot, topic) VALUES ($1, $2, $3, 0, 'x')"
        assert await refused(other, insert, OWN.value, uuid.uuid4(), day) == DENIED
    finally:
        await other.close()


async def test_a_day_has_one_brief_and_several_facts(
    engine: AsyncEngine, worker: asyncpg.Connection, day: date
) -> None:
    async def intend(kind: str, slot: int) -> uuid.UUID:
        async with engine.begin() as conn:
            attempt = await intend_message(
                conn,
                OWN,
                message_id=uuid.uuid4(),
                channel=Channel.TELEGRAM,
                kind=kind,
                covers=day,
                slot=slot,
                text="x",
            )
        return attempt.id

    assert await intend(BRIEF, 0) == await intend(BRIEF, 0)
    first, second = await intend(FACT, 0), await intend(FACT, 1)
    assert len({first, second, await intend(BRIEF, 0)}) == 3
    assert await intend(FACT, 1) == second
    # A morning has one brief, and no slot makes room for a second.
    sql = (
        "INSERT INTO outbound_messages (space, id, channel, kind, covers, slot, text)"
        " VALUES ($1, $2, 'telegram', 'brief', $3, 1, 'x')"
    )
    assert await refused(worker, sql, OWN.value, uuid.uuid4(), day) == CHECK
