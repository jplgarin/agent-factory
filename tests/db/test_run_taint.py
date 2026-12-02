"""PLAN G7 in the database: a run's tainted flag is permanent, and the episode of a tainted
run is untrusted whatever the writer claims."""

import asyncio
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
from sqlalchemy.exc import IntegrityError

from core.domain.space import Space
from core.memory.embedding import FakeEmbeddingProvider
from core.memory.models import EpisodeDraft, Trust
from core.memory.service import MemoryWriter
from db.engine import create_engine
from db.memory import EpisodicMemoryStore, SemanticMemoryStore
from tests.db import seeds
from tests.db.conftest import Database

EPISODE = (
    "INSERT INTO memory_episodes (id, space, run_id, summary, trust)"
    " VALUES ($1, $2, $3, 'synthetic summary', $4)"
)
TAINT = "UPDATE runs SET tainted = true WHERE id = $1"


@pytest.fixture
async def conn(database: Database) -> AsyncIterator[asyncpg.Connection]:
    connection = await database.connect(Space.PERSONAL.db_role)
    yield connection
    await connection.close()


async def _tainted(conn: asyncpg.Connection, run_id: uuid.UUID) -> bool:
    return bool(await conn.fetchval("SELECT tainted FROM runs WHERE id = $1", run_id))


async def _episode(conn: asyncpg.Connection, run_id: uuid.UUID, trust: str) -> str:
    return await conn.execute(EPISODE, uuid.uuid4(), "personal", run_id, trust)


async def test_a_run_starts_untainted_and_taint_cannot_be_cleared(conn: asyncpg.Connection) -> None:
    run_id = await seeds.run(conn, Space.PERSONAL)
    assert await _tainted(conn, run_id) is False
    assert await conn.execute(TAINT, run_id) == "UPDATE 1"
    with pytest.raises(asyncpg.CheckViolationError, match="cannot become untainted"):
        await conn.execute("UPDATE runs SET tainted = false WHERE id = $1", run_id)
    with pytest.raises(asyncpg.CheckViolationError, match="cannot become untainted"):
        await conn.execute(
            "UPDATE runs SET tainted = false, status = 'done', finished_at = now() WHERE id = $1",
            run_id,
        )
    # Everything else about a tainted run can still change, and tainting twice is harmless.
    await conn.execute(TAINT, run_id)
    await conn.execute("UPDATE runs SET status = 'done', finished_at = now() WHERE id = $1", run_id)
    assert await _tainted(conn, run_id) is True


async def test_the_other_space_cannot_taint_a_run(
    database: Database, conn: asyncpg.Connection
) -> None:
    run_id = await seeds.run(conn, Space.PERSONAL)
    other = await database.connect(Space.SYNAPTION.db_role)
    try:
        assert await other.execute(TAINT, run_id) == "UPDATE 0"
    finally:
        await other.close()
    assert await _tainted(conn, run_id) is False


async def test_the_episode_of_a_tainted_run_must_be_untrusted(conn: asyncpg.Connection) -> None:
    run_id = await seeds.run(conn, Space.PERSONAL)
    await conn.execute(TAINT, run_id)
    with pytest.raises(asyncpg.CheckViolationError, match="must be untrusted"):
        await _episode(conn, run_id, "trusted")
    assert await _episode(conn, run_id, "untrusted") == "INSERT 0 1"


async def test_an_untainted_run_may_have_a_trusted_episode_and_be_tainted_later(
    conn: asyncpg.Connection,
) -> None:
    """The episode was written before the run read untrusted text, so it stays trusted. What
    matters is that recording the taint is never refused."""
    run_id = await seeds.run(conn, Space.PERSONAL)
    assert await _episode(conn, run_id, "trusted") == "INSERT 0 1"
    assert await conn.execute(TAINT, run_id) == "UPDATE 1"
    assert await _tainted(conn, run_id) is True


async def _write_episode(database: Database, run_id: uuid.UUID, trust: Trust) -> Trust:
    """Write an episode through `MemoryWriter`, claiming the run is not tainted."""
    engine = create_engine(database.space_url(Space.PERSONAL))
    try:
        async with engine.begin() as sa_conn:
            writer = MemoryWriter(
                Space.PERSONAL,
                items=SemanticMemoryStore(sa_conn),
                episodes=EpisodicMemoryStore(sa_conn),
                embedder=FakeEmbeddingProvider(),
            )
            draft = EpisodeDraft(
                space=Space.PERSONAL, run_id=run_id, summary="Filed the invoice.", trust=trust
            )
            return (await writer.write_episode(draft, tainted=False)).trust
    finally:
        await engine.dispose()


async def test_a_writer_that_hides_the_taint_is_caught_by_the_database(
    database: Database, conn: asyncpg.Connection
) -> None:
    """`MemoryWriter` takes the caller's word for `tainted`. The database reads the run."""
    run_id = await seeds.run(conn, Space.PERSONAL)
    await conn.execute(TAINT, run_id)
    with pytest.raises(IntegrityError, match="must be untrusted"):
        await _write_episode(database, run_id, Trust.TRUSTED)
    assert await _write_episode(database, run_id, Trust.UNTRUSTED) is Trust.UNTRUSTED


async def test_a_trusted_episode_waits_for_a_taint_in_progress_and_then_fails(
    database: Database, conn: asyncpg.Connection
) -> None:
    """The taint is being written in one transaction while another inserts a trusted episode.
    The insert must not slip through before the taint is committed."""
    run_id = await seeds.run(conn, Space.PERSONAL)
    writer = await database.connect(Space.PERSONAL.db_role)
    try:
        taint = conn.transaction()
        await taint.start()
        await conn.execute(TAINT, run_id)
        insert = asyncio.create_task(_episode(writer, run_id, "trusted"))
        await asyncio.sleep(0.3)
        assert not insert.done()
        await taint.commit()
        with pytest.raises(asyncpg.CheckViolationError, match="must be untrusted"):
            await insert
    finally:
        await writer.close()


async def test_a_taint_waits_for_an_episode_in_progress_and_is_then_recorded(
    database: Database, conn: asyncpg.Connection
) -> None:
    run_id = await seeds.run(conn, Space.PERSONAL)
    tainter = await database.connect(Space.PERSONAL.db_role)
    try:
        episode = conn.transaction()
        await episode.start()
        await _episode(conn, run_id, "trusted")
        update = asyncio.create_task(tainter.execute(TAINT, run_id))
        await asyncio.sleep(0.3)
        assert not update.done()
        await episode.commit()
        assert await update == "UPDATE 1"
    finally:
        await tainter.close()
    assert await _tainted(conn, run_id) is True
