"""A database made under the pgvector image this project began with opens under the image
the stack runs now, with its memory intact (PLAN M7, docs/DATABASE.md).

An image with a newer pgvector brings a newer library. The extension inside a database
that already exists stays at the version it was created with until `ALTER EXTENSION
vector UPDATE`, which infra/postgres/roles.sql runs at every start. This test does what
an upgrade on the owner's machine does: the same data directory, first under the old
image and then under the new one, set up both times the way the stack sets it up.
"""

import asyncio
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass

import asyncpg
import pytest

from core.memory.embedding import EMBEDDING_DIM
from tests.db.conftest import SUPERUSER, Database, Server, _postgres_image, new_passwords, running

# The image of the first deployments, and so of the owner's database.
FIRST_IMAGE = (
    "pgvector/pgvector:0.8.7-pg16"
    "@sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f"
)
ROWS = 40
CLOSE = 1e-5
ITEM = (
    "INSERT INTO memory_items (id, space, kind, content, content_hash, source_kind, source_ref,"
    " created_by_agent, confidence, trust, embedding, embedding_model, embedding_dim)"
    " VALUES (gen_random_uuid(), 'personal', 'fact', $1, sha256(convert_to($1, 'UTF8')),"
    " 'owner', 'ref', 'email.personal', 0.5, 'trusted', $2::vector, 'raw', $3)"
)
QUESTION = "[" + ",".join(f"{((i * 7) % 13 + 1) / 13:.6f}" for i in range(EMBEDDING_DIM)) + "]"
STORED = (
    "SELECT content, (embedding <=> $1::vector)::float8 AS distance,"
    " vector_dims(embedding) AS dims, vector_norm(embedding)::float8 AS norm,"
    " embedding::text AS written FROM memory_items ORDER BY content"
)
VERSIONS = (
    "SELECT e.extversion AS installed, a.default_version AS offered FROM pg_extension e"
    " JOIN pg_available_extensions a ON a.name = e.extname WHERE e.extname = 'vector'"
)


def _no_docker() -> bool:
    """No Docker to ask. On CI there must be one, and the test runs whatever this finds."""
    if os.environ.get("CI"):
        return False
    if shutil.which("docker") is None:
        return True
    asked = subprocess.run(["docker", "info"], check=False, capture_output=True, timeout=60)  # noqa: S607
    return asked.returncode != 0


pytestmark = pytest.mark.skipif(
    _no_docker(), reason="needs Docker, to run two images on one data directory"
)


def vector(row: int) -> str:
    """A vector that is different for each row and the same at every run."""
    return (
        "["
        + ",".join(f"{((row * 31 + i * 17) % 97 + 1) / 97:.6f}" for i in range(EMBEDDING_DIM))
        + "]"
    )


# The databases whose recorded version of the sorting library is not the one it now
# provides. The same question scripts/collation.sh asks.
MISMATCHED = (
    "SELECT datname FROM pg_database WHERE datcollversion IS NOT NULL"
    " AND datcollversion IS DISTINCT FROM pg_database_collation_actual_version(oid)"
    " ORDER BY datname"
)
SCRATCH = "af_made_after_the_upgrade"


async def rebuild(server: Server, database: Database, name: str) -> None:
    """What `make collation-fix` does to one database."""
    conn = await asyncpg.connect(
        f"postgresql://{SUPERUSER}:{server.passwords[SUPERUSER]}"
        f"@{database.host}:{database.port}/{name}"
    )
    try:
        await conn.execute(f'REINDEX DATABASE "{name}"')
        await conn.execute(f'ALTER DATABASE "{name}" REFRESH COLLATION VERSION')
    finally:
        await conn.close()


async def superuser(server: Server, database: Database) -> asyncpg.Connection:
    return await asyncpg.connect(
        f"postgresql://{SUPERUSER}:{server.passwords[SUPERUSER]}"
        f"@{database.host}:{database.port}/{database.name}"
    )


@dataclass(frozen=True)
class Stored:
    content: str
    distance: float
    dims: int
    norm: float
    written: str

    def same_as(self, other: "Stored") -> bool:
        """The same vector, character for character, at the same distance from the
        question. The arithmetic may differ in its last digits from one build of the
        library to the next, and in nothing more."""
        return (
            (self.content, self.dims, self.written) == (other.content, other.dims, other.written)
            and abs(self.distance - other.distance) < CLOSE
            and abs(self.norm - other.norm) < CLOSE
        )


async def read(conn: asyncpg.Connection) -> list[Stored]:
    return [Stored(**dict(row)) for row in await conn.fetch(STORED, QUESTION)]


def same(left: list[Stored], right: list[Stored]) -> bool:
    return len(left) == len(right) and all(
        one.same_as(other) for one, other in zip(left, right, strict=True)
    )


def docker(*arguments: str) -> None:
    subprocess.run(["docker", *arguments], check=True, capture_output=True, timeout=120)  # noqa: S603, S607


async def test_memory_written_under_the_first_image_reads_the_same_under_this_one() -> None:
    now = _postgres_image()
    passwords = new_passwords()
    volume = f"af-test-pgvector-{uuid.uuid4().hex[:12]}"
    docker("volume", "create", volume)
    try:
        with running(passwords, image=FIRST_IMAGE, volume=volume) as old:
            database = await asyncio.to_thread(old.bootstrap, "agent_factory")
            conn = await superuser(old, database)
            try:
                for row in range(ROWS):
                    await conn.execute(ITEM, f"Note {row:02d}", vector(row), EMBEDDING_DIM)
                before = await read(conn)
                first = await conn.fetchrow(VERSIONS)
            finally:
                await conn.close()
            # Stopped the way `make down` stops it, so the data directory is closed cleanly.
            old.container.get_wrapped_container().stop(timeout=60)
        assert first is not None
        assert len(before) == ROWS
        # Distances that differ from row to row, or the comparison below would say little.
        assert len({round(row.distance, 4) for row in before}) > ROWS // 2

        with running(passwords, image=now, volume=volume) as new:
            # The same steps as a start of the stack: roles.sql, then the migrations.
            database = await asyncio.to_thread(new.bootstrap, "agent_factory")
            conn = await superuser(new, database)
            try:
                versions = await conn.fetchrow(VERSIONS)
                assert versions is not None
                # The extension has followed the library.
                assert versions["installed"] == versions["offered"]
                if now != FIRST_IMAGE:
                    assert versions["installed"] != first["installed"]
                # Every stored vector, its size, and its distance to the same question.
                assert same(await read(conn), before)
                # The table's own checks still work, and it still takes new rows.
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(
                        ITEM, "Nothing", "[" + ",".join(["0"] * EMBEDDING_DIM) + "]", EMBEDDING_DIM
                    )
                await conn.execute(ITEM, "Note after", vector(ROWS), EMBEDDING_DIM)
                after = await read(conn)
                assert len(after) == ROWS + 1
                assert same([row for row in after if row.content != "Note after"], before)

                # The image may also bring another version of the library that puts text
                # in order. Until the indexes built under the old one are rebuilt,
                # Postgres copies no template, so no database can be made: that is what
                # the restore drill needs (scripts/collation.sh, docs/RUNBOOK.md).
                odd = [row["datname"] for row in await conn.fetch(MISMATCHED)]
                if odd:
                    with pytest.raises(asyncpg.PostgresError):
                        await conn.execute(f"CREATE DATABASE {SCRATCH}")
                    for name in odd:
                        await rebuild(new, database, name)
                    assert await conn.fetch(MISMATCHED) == []
                    # Rebuilt, and every vector still reads as it did.
                    kept = [row for row in await read(conn) if row.content != "Note after"]
                    assert same(kept, before)
                await conn.execute(f"CREATE DATABASE {SCRATCH}")
                await conn.execute(f"DROP DATABASE {SCRATCH}")
            finally:
                await conn.close()
            # A space's own role reads it through row-level security as before.
            space = await database.connect("af_personal")
            try:
                assert await space.fetchval("SELECT count(*) FROM memory_items") == ROWS + 1
            finally:
                await space.close()
            other = await database.connect("af_synaption")
            try:
                assert await other.fetchval("SELECT count(*) FROM memory_items") == 0
            finally:
                await other.close()
    finally:
        docker("volume", "rm", "-f", volume)
