"""`scripts/collation.sh` run for real against a Postgres server (docs/RUNBOOK.md).

Postgres records which version of the library that puts text in order each database was
built with. A new image can bring a new one, and until the indexes built under the old
one are rebuilt, Postgres copies no template, so no database can be made, which is what
a restore drill needs. The script names the databases that do not agree and rebuilds
them.

Here the disagreement is written into the catalogue by hand, on a database of its own.
The real move from one library to another is in tests/db/test_pgvector_upgrade.py, which
opens a database built under the image this project began with.
"""

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest

from tests.db.conftest import Database, Server
from tests.db.script_bench import bench

# A version string no library reports, so the database it is written on cannot agree.
FOREIGN = "0.0-not-this-library"
# A database of this cluster is built with the ICU provider, whose collations carry a
# version whatever locales the machine has. One built in the C locale carries none, and
# a version cannot be taken away from a database once it has one.
MADE_WITH_ICU = (
    "CREATE DATABASE {name} TEMPLATE template0"
    " LOCALE_PROVIDER icu ICU_LOCALE 'en-US' LOCALE 'C.UTF-8' ENCODING 'UTF8'"
)


async def recorded(conn: asyncpg.Connection, name: str) -> str | None:
    return await conn.fetchval("SELECT datcollversion FROM pg_database WHERE datname = $1", name)


async def built_elsewhere(conn: asyncpg.Connection, name: str) -> str:
    """A database that says it was built under a library this machine does not have."""
    try:
        await conn.execute(MADE_WITH_ICU.format(name=f'"{name}"'))
    except asyncpg.PostgresError as error:  # pragma: no cover - only where ICU is absent
        pytest.skip(f"no database with a collation version can be made here: {error}")
    await conn.execute(
        "UPDATE pg_database SET datcollversion = $1 WHERE datname = $2", FOREIGN, name
    )
    return name


@pytest.fixture
async def odd_one(superuser: asyncpg.Connection) -> AsyncIterator[str]:
    name = f"af_odd_{uuid.uuid4().hex[:8]}"
    try:
        yield await built_elsewhere(superuser, name)
    finally:
        # Whatever the test did, no other test meets this database.
        await superuser.execute(f'DROP DATABASE IF EXISTS "{name}"')


async def test_check_says_so_while_every_database_agrees(
    tmp_path: Path, server: Server, database: Database
) -> None:
    done = bench(tmp_path, server, database).script("collation.sh", "check")
    assert done.returncode == 0, done.stderr
    assert "every database sorts text the way it was built to" in done.stdout


async def test_a_database_built_under_another_library_is_named_then_rebuilt(
    tmp_path: Path,
    server: Server,
    database: Database,
    odd_one: str,
    superuser: asyncpg.Connection,
) -> None:
    made = bench(tmp_path, server, database)

    looked = made.script("collation.sh", "check")
    # Not agreeing is an error for whatever runs the command, and it says which database.
    assert looked.returncode == 1
    assert odd_one in looked.stdout
    assert "make collation-fix" in looked.stdout
    # It only looked.
    assert await recorded(superuser, odd_one) == FOREIGN

    fixed = made.script("collation.sh", "fix")
    assert fixed.returncode == 0, fixed.stderr
    assert f"{odd_one} rebuilt" in fixed.stdout
    # The database now records what the library really provides.
    assert await recorded(superuser, odd_one) not in (FOREIGN, None)
    # Rebuilt, and the new version recorded in the same breath, never on its own: a
    # database that records the version of a library its indexes were not built under is
    # exactly the state this puts right.
    refreshes = [call for call in made.docker_calls() if "REFRESH COLLATION VERSION" in call]
    assert refreshes
    assert all("REINDEX DATABASE" in call for call in refreshes)
    assert any(odd_one in call for call in refreshes)
    # The app was stopped while the indexes were rebuilt, and started again after.
    calls = [call for call in made.docker_calls() if call.startswith("compose st")]
    assert calls[0].startswith("compose stop gateway worker-personal worker-synaption retention")
    assert calls[-1].startswith("compose start gateway worker-personal worker-synaption retention")

    again = made.script("collation.sh", "check")
    assert again.returncode == 0, again.stderr
    done = made.script("collation.sh", "fix")
    assert done.returncode == 0, done.stderr
    assert "collation: nothing to do" in done.stdout
    # A second fix stopped nothing: there was nothing to rebuild.
    stopped = [call for call in made.docker_calls() if call.startswith("compose st")]
    assert len(stopped) == len(calls)


async def test_the_drill_refuses_while_a_database_cannot_be_copied(
    tmp_path: Path, server: Server, database: Database, odd_one: str
) -> None:
    """What the owner met: the drill's scratch database is made from a template, and a
    template that does not agree cannot be copied. The drill says what to run."""
    made = bench(tmp_path, server, database)
    assert made.run("run").returncode == 0

    refused = made.run("drill")
    assert refused.returncode != 0
    assert odd_one in refused.stdout
    assert "make collation-fix" in refused.stderr
    # It stopped before making the database it drills into.
    assert "createdb" not in " ".join(made.docker_calls())

    assert made.script("collation.sh", "fix").returncode == 0
    passed = made.run("drill")
    assert passed.returncode == 0, passed.stderr
    assert "drill passed" in passed.stdout


async def test_a_name_out_of_the_catalogue_is_not_run_as_a_command(
    tmp_path: Path, server: Server, database: Database, superuser: asyncpg.Connection
) -> None:
    """Database names reach a shell command. A name holding what a shell acts on has to
    come back as one word: if it were split, `psql` would be handed a database that does
    not exist and the run would fail, and the name would never be put right."""
    name = f"af_odd_{uuid.uuid4().hex[:6]} x; touch no-such-file"
    await built_elsewhere(superuser, name)
    try:
        made = bench(tmp_path, server, database)
        looked = made.script("collation.sh", "check")
        assert looked.returncode == 1
        assert name in looked.stdout
        fixed = made.script("collation.sh", "fix")
        assert fixed.returncode == 0, fixed.stderr
        assert await recorded(superuser, name) not in (FOREIGN, None)
        assert not (tmp_path / "no-such-file").exists()
    finally:
        await superuser.execute(f'DROP DATABASE IF EXISTS "{name}"')
