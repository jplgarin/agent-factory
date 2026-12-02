"""Session defaults on the space roles (infra/postgres/roles.sql, docs/DATABASE.md)."""

import time

import asyncpg
import pytest

from core.domain.space import Space
from tests.db import seeds
from tests.db.catalog import space_tables
from tests.db.conftest import Database

DEFAULTS = {
    "lock_timeout": "5s",
    "statement_timeout": "30s",
    "idle_in_transaction_session_timeout": "1min",
}


@pytest.mark.parametrize("role", [r for s in Space for r in (s.db_role, s.gateway_db_role)])
async def test_app_role_sessions_get_the_timeouts(database: Database, role: str) -> None:
    conn = await database.connect(role)
    try:
        for setting, value in DEFAULTS.items():
            assert await conn.fetchval(f"SHOW {setting}") == value
    finally:
        await conn.close()


ROLES = [role for space in Space for role in (space.db_role, space.gateway_db_role)]
# Every lock mode that would make another session's reads or writes wait.
BLOCKING_MODES = ("SHARE", "SHARE ROW EXCLUSIVE", "EXCLUSIVE", "ACCESS EXCLUSIVE")


@pytest.mark.parametrize("role", ROLES)
async def test_no_app_role_can_take_a_lock_that_stalls_the_other_space(
    database: Database, superuser: asyncpg.Connection, role: str
) -> None:
    """Row-level security does not cover table locks. A lock beyond ROW EXCLUSIVE needs a
    table-level UPDATE, DELETE or TRUNCATE grant, and no app role holds one on any table,
    so one space cannot make the other wait."""
    conn = await database.connect(role)
    try:
        for table in await space_tables(superuser):
            for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                assert not await superuser.fetchval(
                    "SELECT has_table_privilege($1, $2, $3)", role, table, privilege
                ), (role, table, privilege)
            for mode in BLOCKING_MODES:
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with conn.transaction():
                        await conn.execute(f"LOCK TABLE {table} IN {mode} MODE")
    finally:
        await conn.close()


async def test_a_reader_of_one_space_does_not_wait_for_a_writer_of_the_other(
    database: Database,
) -> None:
    """The strongest lock a space role can take, with its open transaction still running."""
    holder = await database.connect(Space.SYNAPTION.db_role)
    reader = await database.connect(Space.PERSONAL.db_role)
    try:
        async with holder.transaction():
            await holder.execute("LOCK TABLE runs IN ROW EXCLUSIVE MODE")
            await seeds.run(holder, Space.SYNAPTION)
            start = time.monotonic()
            await reader.fetch("SELECT 1 FROM runs LIMIT 1")
            await seeds.run(reader, Space.PERSONAL)
            assert time.monotonic() - start < 2
    finally:
        await holder.close()
        await reader.close()
