"""`scripts/backup.sh` run for real against a Postgres server (docs/BACKUP.md): a dump is
sealed, a drill restores it into a scratch database and checks it, and a restore puts it
back in place.

The script talks to Docker. Here a stand-in called `docker` runs the same commands on
this machine: the sealing command with this Python, and what the script runs "inside the
Postgres container" inside the test database's own container, or, where that database
is not a container, with the Postgres tools of this machine. The same script is run
against the built stack by tests/integration/test_stack.py.
"""

import io
import stat
import tarfile
from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncpg

from core.audit.chain import verify_chain
from core.domain.space import Space
from db.audit import load_chain
from db.engine import create_engine
from integrations.crypto.sealed_stream import MAGIC, unseal
from tests.db import seeds
from tests.db.conftest import SUPERUSER, Database, Server
from tests.db.script_bench import PASSPHRASE, bench


def opened(path: Path) -> bytes:
    target = io.BytesIO()
    with path.open("rb") as source:
        unseal(source, target, PASSPHRASE)
    return target.getvalue()


async def databases(superuser: asyncpg.Connection) -> set[str]:
    return {row["datname"] for row in await superuser.fetch("SELECT datname FROM pg_database")}


async def test_a_backup_is_two_sealed_files_and_a_drill_restores_and_checks_the_dump(
    tmp_path: Path, server: Server, database: Database, superuser: asyncpg.Connection
) -> None:
    made = bench(tmp_path, server, database)
    for space in Space:
        owner = await database.connect(space.db_role)
        try:
            await seeds.audit_event(owner, space)
        finally:
            await owner.close()

    done = made.run("run")
    assert done.returncode == 0, done.stderr
    config, dump = made.files()
    assert dump.endswith("-db.afbk")
    assert config.endswith("-config.afbk")
    assert dump[: -len("-db.afbk")] == config[: -len("-config.afbk")]
    assert f"backup written: {dump} and {config}" in done.stdout
    for name in (dump, config):
        path = made.backups / name
        data = path.read_bytes()
        # Sealed, readable by the owner alone, and nothing of what it holds shows.
        assert data.startswith(MAGIC)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert b"PGDMP" not in data
        assert b"the-key-that-opens-the-tokens" not in data
    # Opened, the one is a dump of the database and the other the keys and the
    # configuration, without the configuration's own history.
    assert opened(made.backups / dump).startswith(b"PGDMP")
    with tarfile.open(fileobj=io.BytesIO(opened(made.backups / config))) as archive:
        names = set(archive.getnames())
        env_file = archive.extractfile(".env")
        assert env_file is not None
        assert b"AF_KEK_PERSONAL=1:the-key-that-opens-the-tokens" in env_file.read()
    assert {".env", "config/spaces/personal/mailboxes.yaml"} <= names
    assert not any(".git" in name for name in names)
    # The sealing ran with no network and nothing writable, and the passphrase was in
    # no command line.
    sealing = [call for call in made.docker_calls() if call.startswith("run ")]
    assert sealing
    for call in sealing:
        assert "--network none" in call
        assert "--read-only" in call
        assert "--cap-drop ALL" in call
    assert PASSPHRASE not in "\n".join(made.docker_calls())

    assert (made.run("list").stdout.splitlines()[0]).startswith(config)

    drilled = made.run("drill")
    assert drilled.returncode == 0, drilled.stderr
    said = drilled.stdout
    assert f"drill: {dump}" in said
    for space in Space:
        assert f"drill: audit log of {space.value} matches up to entry" in said
    assert "  audit_events " in said
    assert "  mail_messages " in said
    assert said.rstrip().endswith("drill passed")
    # The scratch database is gone, and the system's own was only read.
    assert "af_restore_drill" not in await databases(superuser)


async def test_a_backup_that_cannot_be_made_or_opened_leaves_nothing_that_looks_like_one(
    tmp_path: Path, server: Server, database: Database, superuser: asyncpg.Connection
) -> None:
    made = bench(tmp_path, server, database)
    # The database cannot be dumped: no file is kept, finished or not.
    failed = made.run("run", AF_BACKUP_DATABASE="no_such_database")
    assert failed.returncode != 0
    assert made.files() == []
    # The sealing says it went well and wrote something that does not open: the file is
    # read back before it gets its name, so that is no backup either.
    broken = made.run("run", AF_TEST_BROKEN_SEAL="yes")
    assert broken.returncode != 0
    assert "refused: not a sealed file" in broken.stderr
    assert made.files() == []
    # A passphrase that is too short seals nothing.
    assert made.run("run", AF_BACKUP_PASSWORD="short").returncode != 0
    assert made.files() == []

    assert made.run("run").returncode == 0
    dump = made.backups / made.files()[1]
    # With another passphrase the drill stops before it touches the database.
    wrong = made.run("drill", AF_BACKUP_PASSWORD="another passphrase, long enough")
    assert wrong.returncode == 1
    assert "refused: wrong passphrase, or the file was changed" in wrong.stderr
    assert "af_restore_drill" not in await databases(superuser)
    assert not any("pg_restore" in call or "createdb" in call for call in made.docker_calls())
    # The same for a dump somebody changed, however little.
    data = bytearray(dump.read_bytes())
    data[len(data) // 2] ^= 0x01
    dump.write_bytes(bytes(data))
    changed = made.run("drill")
    assert changed.returncode == 1
    assert "af_restore_drill" not in await databases(superuser)
    assert not any("pg_restore" in call for call in made.docker_calls())


def test_the_script_says_what_is_missing(
    tmp_path: Path, server: Server, database: Database
) -> None:
    made = bench(tmp_path, server, database)
    env = made.root / ".env"
    text = env.read_text()

    def says(change: Callable[[str], str], *arguments: str) -> str:
        env.write_text(change(text))
        done = made.run(*arguments)
        assert done.returncode == 1
        assert made.files() == []
        return done.stderr

    assert "AF_BACKUP_PASSWORD is empty" in says(lambda t: t.replace(PASSPHRASE, ""), "run")
    assert "AF_BACKUP_DIR_HOST is empty" in says(lambda t: t.replace(str(made.backups), ""), "run")
    assert "the backup folder does not exist" in says(
        lambda t: t.replace(str(made.backups), str(made.backups) + "-gone"), "run"
    )
    assert "usage: scripts/backup.sh run | list | drill" in says(lambda t: t, "delete")
    assert "there is no dump in" in says(lambda t: t, "drill")
    env.unlink()
    assert "there is no .env here" in made.run("run").stderr


async def test_a_restore_puts_the_dump_back_and_only_when_told_twice(
    tmp_path: Path,
    server: Server,
    fresh_database: Callable[[], Awaitable[Database]],
) -> None:
    database = await fresh_database()
    made = bench(tmp_path, server, database)
    owner = await database.connect(Space.PERSONAL.db_role)
    try:
        await seeds.audit_event(owner, Space.PERSONAL)
        assert made.run("run").returncode == 0
        dump = str(made.backups / made.files()[1])
        # What happens after the backup is what a restore takes back.
        await seeds.audit_event(owner, Space.PERSONAL)
        await seeds.message_content(owner, Space.PERSONAL)
    finally:
        await owner.close()

    # A dump of this database is not a dump of another one, and the drill can tell: the
    # audit log it restores is not a beginning of the other's.
    other = await fresh_database()
    stranger = await other.connect(Space.PERSONAL.db_role)
    try:
        await seeds.audit_event(stranger, Space.PERSONAL)
    finally:
        await stranger.close()
    assert made.run("drill").returncode == 0
    mismatch = made.run("drill", AF_BACKUP_DATABASE=other.name)
    assert mismatch.returncode == 1
    assert "drill failed: the audit log of personal does not match" in mismatch.stderr
    # And it leaves no scratch database behind when it fails.
    watching = await asyncpg.connect(
        f"postgresql://{SUPERUSER}:{server.passwords[SUPERUSER]}"
        f"@{database.host}:{database.port}/postgres"
    )
    try:
        assert "af_restore_drill" not in await databases(watching)
    finally:
        await watching.close()

    for arguments in (("restore",), ("restore", dump), ("restore", dump, "--yes")):
        refused = made.run(*arguments)
        assert refused.returncode == 1
        assert "usage: scripts/backup.sh restore FILE --replace-the-database" in refused.stderr
    assert not any(call.startswith("compose stop") for call in made.docker_calls())
    missing = made.run("restore", dump + ".gone", "--replace-the-database")
    assert (missing.returncode, "no such file" in missing.stderr) == (1, True)

    before = len(made.docker_calls())
    restored = made.run("restore", dump, "--replace-the-database")
    assert restored.returncode == 0, restored.stderr
    assert "restore done. Start the system again with: make up" in restored.stdout
    # The app was stopped before the database was replaced.
    calls = made.docker_calls()[before:]
    stop = calls.index("compose stop gateway worker-personal worker-synaption retention")
    assert all("pg_restore" not in call for call in calls[:stop])
    assert any("pg_restore" in call and "--single-transaction" in call for call in calls[stop:])

    checking = await asyncpg.connect(
        f"postgresql://{SUPERUSER}:{server.passwords[SUPERUSER]}"
        f"@{database.host}:{database.port}/{database.name}"
    )
    try:
        # As it was when the backup was made: one audit entry, no drafted text.
        assert (
            await checking.fetchval("SELECT count(*) FROM audit_events WHERE space = 'personal'")
            == 1
        )
        assert (
            await checking.fetchval("SELECT seq FROM audit_chain_heads WHERE space = 'personal'")
            == 1
        )
        assert await checking.fetchval("SELECT count(*) FROM message_content") == 0
        # With its safeguards: the roles' rights, row-level security, the triggers.
        assert (
            await checking.fetchval(
                "SELECT count(*) FROM pg_class WHERE relname = 'tasks' AND relrowsecurity"
                " AND relforcerowsecurity"
            )
            == 1
        )
        assert await checking.fetchval(
            "SELECT has_function_privilege('af_retention', 'retention_sweep()', 'EXECUTE')"
        )
        assert not await checking.fetchval(
            "SELECT has_table_privilege('af_retention', 'tasks', 'SELECT')"
        )
    finally:
        await checking.close()
    # And the space's role can write to it again.
    owner = await database.connect(Space.PERSONAL.db_role)
    try:
        await seeds.audit_event(owner, Space.PERSONAL)
    finally:
        await owner.close()


REWRITE = """
DO $$
DECLARE
    entry record;
    before bytea;
    made bytea;
BEGIN
    UPDATE audit_events SET payload = '{"forged": true}'
    WHERE space = 'personal' AND seq = 2;
    FOR entry IN SELECT * FROM audit_events WHERE space = 'personal' AND seq >= 2 ORDER BY seq
    LOOP
        SELECT hash INTO before FROM audit_events
        WHERE space = 'personal' AND seq = entry.seq - 1;
        made := audit_event_hash(before, entry.space, entry.seq, entry.occurred_at,
            entry.event_type, entry.actor, entry.task_id, entry.run_id, entry.payload::text);
        UPDATE audit_events SET prev_hash = before, hash = made
        WHERE space = 'personal' AND seq = entry.seq;
        UPDATE audit_chain_heads SET seq = entry.seq, hash = made WHERE space = 'personal';
    END LOOP;
END
$$
"""


async def test_an_audit_log_rewritten_from_end_to_end_is_caught_by_what_was_written_down_outside(
    tmp_path: Path,
    server: Server,
    fresh_database: Callable[[], Awaitable[Database]],
) -> None:
    """PLAN G3. Somebody with the owner's rights over the database changes an old entry
    and recomputes every hash after it, and the end of the log with them. The log is a
    perfect chain again, and no check inside the database can tell. The ends that each
    backup wrote into its folder can."""
    database = await fresh_database()
    made = bench(tmp_path, server, database)
    assert "no anchor was written yet" in made.run("anchors").stderr
    owner = await database.connect(Space.PERSONAL.db_role)
    try:
        for _ in range(3):
            await seeds.audit_event(owner, Space.PERSONAL)
        assert made.run("run").returncode == 0
        await seeds.audit_event(owner, Space.PERSONAL)
        assert made.run("run").returncode == 0
    finally:
        await owner.close()

    # One line for each space at each backup, added and never changed, readable by the
    # owner alone. A space with no entry yet is written down as that.
    anchors = made.anchors()
    assert [(space, seq) for _, space, seq, _ in anchors] == [
        ("personal", "3"),
        ("synaption", "0"),
        ("personal", "4"),
        ("synaption", "0"),
    ]
    assert all(len(hash_) == 64 for *_, hash_ in anchors)
    assert stat.S_IMODE((made.backups / "audit-anchors.log").stat().st_mode) == 0o600
    checked = made.run("anchors")
    assert checked.returncode == 0, checked.stderr
    assert "anchors: 4 written down, and the audit log still holds every one of them" in (
        checked.stdout
    )

    forger = await asyncpg.connect(
        f"postgresql://{SUPERUSER}:{server.passwords[SUPERUSER]}"
        f"@{database.host}:{database.port}/{database.name}"
    )
    try:
        await forger.execute("ALTER TABLE audit_events DISABLE TRIGGER USER")
        await forger.execute(REWRITE)
        await forger.execute("ALTER TABLE audit_events ENABLE TRIGGER USER")
        # Inside the database everything adds up: recomputed entry by entry, the log is
        # a chain that ends where the database says it ends.
        engine = create_engine(database.url(Space.PERSONAL.db_role))
        try:
            async with engine.connect() as conn:
                await conn.execution_options(isolation_level="REPEATABLE READ")
                events, head = await load_chain(conn, Space.PERSONAL)
        finally:
            await engine.dispose()
        assert verify_chain(Space.PERSONAL, events, head).valid is True
        assert events[1].payload == '{"forged": true}'

        caught = made.run("anchors")
        assert caught.returncode == 1
        assert "THE AUDIT LOG WAS CHANGED: entry 3 of personal is not what was written down" in (
            caught.stderr
        )

        # Cutting the end off the log is caught the same way.
        await forger.execute("ALTER TABLE audit_events DISABLE TRIGGER USER")
        await forger.execute("DELETE FROM audit_events WHERE space = 'personal' AND seq >= 2")
        await forger.execute(
            "UPDATE audit_chain_heads SET seq = 1, hash = (SELECT hash FROM audit_events"
            " WHERE space = 'personal' AND seq = 1) WHERE space = 'personal'"
        )
        await forger.execute("ALTER TABLE audit_events ENABLE TRIGGER USER")
        assert "THE AUDIT LOG WAS CHANGED: entry 3 of personal" in made.run("anchors").stderr
    finally:
        await forger.close()

    # A line that is no anchor means somebody was at the file, and it is not run as SQL.
    file = made.backups / "audit-anchors.log"
    file.write_text("20261211T000000Z personal 1;DROP x\n")
    refused = made.run("anchors")
    assert refused.returncode == 1
    assert "the anchor file has a line that is not an anchor" in refused.stderr
