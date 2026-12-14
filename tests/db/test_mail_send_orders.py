"""The owner's order to send a draft (SPEC 5.1, docs/MAIL_SENDING.md): what the database
itself guarantees about it, with the real roles.

A worker sends when a workflow tells it to, and anything that reaches Temporal can start
a workflow. So what a worker goes by is a row only its space's gateway role can write.
These tests are the attacker with a worker's own login: it must not be able to write an
order, renew one, or use one twice.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from db.engine import create_engine
from db.mail import order_send, send_ordered, use_order
from tests.db import seeds
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED, USED_ONCE = "23514", "42501", "55000"
OPEN_FOR = timedelta(minutes=5)
ORDER_SQL = (
    "INSERT INTO mail_send_orders (id, space, draft_key, seal, asked_by)"
    " VALUES (gen_random_uuid(), $1::space, $2, $3, 'owner')"
)


def word() -> str:
    """A draft's key or a seal: sixty-four characters of hexadecimal."""
    return uuid.uuid4().hex + uuid.uuid4().hex


@pytest.fixture
async def worker(database: Database) -> AsyncIterator[asyncpg.Connection]:
    conn = await database.connect(OWN.db_role)
    yield conn
    await conn.close()


@pytest.fixture
async def gateway(database: Database) -> AsyncIterator[asyncpg.Connection]:
    conn = await database.connect(OWN.gateway_db_role)
    yield conn
    await conn.close()


@pytest.fixture
async def worker_engine(database: Database) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database.space_url(OWN))
    yield engine
    await engine.dispose()


@pytest.fixture
async def gateway_engine(database: Database) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database.gateway_url(OWN))
    yield engine
    await engine.dispose()


async def refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    with pytest.raises(asyncpg.PostgresError) as error:
        async with conn.transaction():
            await conn.execute(sql, *args)
    return sqlstate(error.value)


async def test_the_gateway_orders_and_the_worker_uses_the_order_once(
    gateway_engine: AsyncEngine, worker_engine: AsyncEngine
) -> None:
    key, seal = word(), word()
    async with worker_engine.connect() as conn:
        assert await send_ordered(conn, OWN, key, seal=seal, open_for=OPEN_FOR) is False
    async with gateway_engine.begin() as conn:
        await order_send(conn, OWN, key, seal=seal, asked_by="owner")
    async with worker_engine.connect() as conn:
        assert await send_ordered(conn, OWN, key, seal=seal, open_for=OPEN_FOR) is True
        # An order is for one draft under one seal, and for nothing else.
        assert await send_ordered(conn, OWN, word(), seal=seal, open_for=OPEN_FOR) is False
        assert await send_ordered(conn, OWN, key, seal=word(), open_for=OPEN_FOR) is False
    async with worker_engine.begin() as conn:
        assert await use_order(conn, OWN, key, seal=seal, open_for=OPEN_FOR) == "owner"
    async with worker_engine.begin() as conn:
        assert await use_order(conn, OWN, key, seal=seal, open_for=OPEN_FOR) is None
        assert await send_ordered(conn, OWN, key, seal=seal, open_for=OPEN_FOR) is False


async def test_of_many_workers_at_once_one_gets_the_order(
    gateway_engine: AsyncEngine, worker_engine: AsyncEngine
) -> None:
    key, seal = word(), word()
    async with gateway_engine.begin() as conn:
        await order_send(conn, OWN, key, seal=seal, asked_by="owner")

    async def take() -> str | None:
        async with worker_engine.begin() as conn:
            return await use_order(conn, OWN, key, seal=seal, open_for=OPEN_FOR)

    got = await asyncio.gather(*(take() for _ in range(8)))
    assert (got.count("owner"), got.count(None)) == (1, 7)


async def test_an_order_goes_stale(
    worker_engine: AsyncEngine, superuser: asyncpg.Connection
) -> None:
    """An order stands for a few minutes. One left lying is not a licence for later."""
    key, seal = word(), word()
    await superuser.execute(
        "INSERT INTO mail_send_orders (id, space, draft_key, seal, asked_by, asked_at)"
        " VALUES (gen_random_uuid(), 'personal', $1, $2, 'owner', now() - interval '6 minutes')",
        key,
        seal,
    )
    async with worker_engine.begin() as conn:
        assert await send_ordered(conn, OWN, key, seal=seal, open_for=OPEN_FOR) is False
        assert await use_order(conn, OWN, key, seal=seal, open_for=OPEN_FOR) is None
        # It is there, and old: a longer patience would find it.
        long = timedelta(minutes=10)
        assert await send_ordered(conn, OWN, key, seal=seal, open_for=long) is True


async def test_a_worker_cannot_write_itself_an_order(worker: asyncpg.Connection) -> None:
    """The attack this table is there for: whoever holds a worker's login, or talks a
    worker into it, must not be able to say that the owner ordered a send."""
    assert await refused(worker, ORDER_SQL, OWN.value, word(), word()) == DENIED
    assert await refused(worker, ORDER_SQL, OTHER.value, word(), word()) == DENIED


async def test_a_worker_cannot_renew_change_or_remove_an_order(
    worker: asyncpg.Connection, gateway: asyncpg.Connection, superuser: asyncpg.Connection
) -> None:
    order_id = await seeds.mail_send_order(gateway, OWN)
    own = "WHERE id = $1"
    for change in (
        "asked_at = now()",
        "seal = repeat('a', 64)",
        "draft_key = repeat('b', 64)",
        "asked_by = 'somebody'",
        "space = 'synaption'",
        "id = gen_random_uuid()",
    ):
        got = await refused(worker, f"UPDATE mail_send_orders SET {change} {own}", order_id)
        assert got == DENIED, change
    assert await refused(worker, f"DELETE FROM mail_send_orders {own}", order_id) == DENIED
    assert await refused(worker, "TRUNCATE mail_send_orders") == DENIED
    # Using it is the one thing it can do, and when that was is the database's to say.
    await worker.execute(
        f"UPDATE mail_send_orders SET used_at = now() - interval '1 hour' {own}", order_id
    )
    row = await superuser.fetchrow(
        "SELECT used_at >= asked_at AS after, now() - used_at < interval '1 minute' AS now"
        " FROM mail_send_orders WHERE id = $1",
        order_id,
    )
    assert row is not None
    assert (row["after"], row["now"]) == (True, True)
    # Used is used: it cannot be made new again, and not used a second time.
    for again in ("used_at = NULL", "used_at = now()"):
        got = await refused(worker, f"UPDATE mail_send_orders SET {again} {own}", order_id)
        assert got == USED_ONCE, again


async def test_the_gateway_writes_orders_for_its_own_space_and_reads_none(
    gateway: asyncpg.Connection, superuser: asyncpg.Connection
) -> None:
    order_id = await seeds.mail_send_order(gateway, OWN)
    assert await refused(gateway, ORDER_SQL, OTHER.value, word(), word()) == DENIED
    assert await refused(gateway, "SELECT 1 FROM mail_send_orders") == DENIED
    assert await refused(gateway, "DELETE FROM mail_send_orders") == DENIED
    assert await refused(gateway, "UPDATE mail_send_orders SET used_at = now()") == DENIED
    # When it was given and that it is unused are not the gateway's to choose.
    for extra, value in (("asked_at", "now() - interval '1 day'"), ("used_at", "now()")):
        sql = (
            f"INSERT INTO mail_send_orders (id, space, draft_key, seal, asked_by, {extra})"
            f" VALUES (gen_random_uuid(), 'personal', $1, $2, 'owner', {value})"
        )
        assert await refused(gateway, sql, word(), word()) == DENIED, extra
    stored = await superuser.fetchrow(
        "SELECT used_at, now() - asked_at < interval '1 minute' AS now FROM mail_send_orders"
        " WHERE id = $1",
        order_id,
    )
    assert stored is not None
    assert (stored["used_at"], stored["now"]) == (None, True)


@pytest.mark.parametrize(
    ("key", "seal", "asked_by"),
    [
        ("not a key", "5e" * 32, "owner"),
        ("5E" * 32, "5e" * 32, "owner"),
        ("5e" * 32, "5e" * 31, "owner"),
        ("5e" * 32, "5e" * 32, ""),
        ("5e" * 32, "5e" * 32, "o" * 101),
    ],
)
async def test_an_order_that_makes_no_sense_does_not_fit_the_table(
    gateway: asyncpg.Connection, key: str, seal: str, asked_by: str
) -> None:
    sql = (
        "INSERT INTO mail_send_orders (id, space, draft_key, seal, asked_by)"
        " VALUES (gen_random_uuid(), 'personal', $1, $2, $3)"
    )
    assert await refused(gateway, sql, key, seal, asked_by) == CHECK


async def test_the_other_space_sees_and_uses_nothing_of_it(
    database: Database, gateway: asyncpg.Connection, superuser: asyncpg.Connection
) -> None:
    order_id = await seeds.mail_send_order(gateway, OWN)
    other = await database.connect(OTHER.db_role)
    try:
        assert await other.fetch("SELECT 1 FROM mail_send_orders WHERE id = $1", order_id) == []
        used = await other.execute(
            "UPDATE mail_send_orders SET used_at = now() WHERE id = $1", order_id
        )
        assert used == "UPDATE 0"
    finally:
        await other.close()
    assert (
        await superuser.fetchval("SELECT used_at FROM mail_send_orders WHERE id = $1", order_id)
    ) is None
