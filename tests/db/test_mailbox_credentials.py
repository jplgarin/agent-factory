"""Stored mailbox credentials (ADR 0005, ADR 0007): what the database itself guarantees.

Only a space's worker reaches its rows, the gateway reaches none, a row holds a secret only
in the encrypted shape, and an authorisation under way is used once and lives for minutes.
"""

import os
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from db.brain import ENTRIES_TABLE as BRAIN_TABLE
from db.engine import create_engine
from db.mailbox_credentials import (
    AUTH_FLOWS_TABLE,
    CREDENTIALS_TABLE,
    GOOGLE_REFRESH_TOKEN,
    consume_auth_flow,
    get_credential,
    open_auth_flow,
    rewrap_credentials,
    state_hash,
    store_credential,
)
from db.trainer import (
    AEROBIC_TABLE,
    MEASUREMENTS_TABLE,
    PENDING_TABLE,
    PROFILES_TABLE,
    SETS_TABLE,
)
from integrations.crypto.envelope import KeyRing
from tests.db import seeds
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

TABLES = (CREDENTIALS_TABLE, AUTH_FLOWS_TABLE)
# What the trainer keeps of a person is sealed the same way (docs/TRAINER.md).
TRAINER_TABLES = (PROFILES_TABLE, MEASUREMENTS_TABLE, PENDING_TABLE, SETS_TABLE, AEROBIC_TABLE)
OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
TOKEN = b"1//synthetic-refresh-token-0001"
SCOPES = frozenset({"https://www.googleapis.com/auth/gmail.modify"})
CHECK, DENIED = "23514", "42501"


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


def _keys(space: Space = OWN, versions: int = 1) -> KeyRing:
    return KeyRing(space, {n: os.urandom(32) for n in range(1, versions + 1)})


def _box() -> str:
    return f"box_{uuid.uuid4().hex[:12]}"


async def _refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    """The SQLSTATE with which Postgres refuses `sql`, or None if it ran."""
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


# Who reaches the rows


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("space", list(Space))
async def test_the_gateway_reaches_no_stored_secret(
    database: Database, table: str, space: Space
) -> None:
    """The gateway serves the owner's requests. It has no use for a stored token or a
    verifier, so its roles have no right on these tables at all."""
    gateway = await database.connect(space.gateway_db_role)
    try:
        for sql in (
            f"SELECT 1 FROM {table}",
            f"SELECT count(*) FROM {table}",
            f"UPDATE {table} SET key_version = 2",
            f"DELETE FROM {table}",
            f"INSERT INTO {table} (space) VALUES ('{space.value}')",
        ):
            assert await _refused(gateway, sql) == DENIED, sql
    finally:
        await gateway.close()


@pytest.mark.parametrize("table", TABLES)
async def test_a_worker_reaches_only_its_own_spaces_secrets(
    database: Database, worker: asyncpg.Connection, table: str
) -> None:
    other = await database.connect(OTHER.db_role)
    try:
        await seeds.SEEDS[table](other, OTHER)
        assert await other.fetchval(f"SELECT count(*) FROM {table}") != 0
    finally:
        await other.close()
    assert await worker.fetchval(f"SELECT count(*) FROM {table} WHERE space = 'synaption'") == 0
    assert await _refused(worker, f"DELETE FROM {table}") == DENIED
    assert await _refused(worker, f"UPDATE {table} SET mailbox_id = 'x'") == DENIED
    assert await _refused(worker, f"UPDATE {table} SET created_at = now()") == DENIED


# The shape of a stored secret


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("wrapped_key", os.urandom(59)),
        ("wrapped_key", os.urandom(61)),
        ("wrapped_key", b""),
        ("nonce", os.urandom(11)),
        ("nonce", os.urandom(13)),
        ("ciphertext", os.urandom(16)),
        ("ciphertext", b""),
        ("ciphertext", os.urandom(8193)),
        ("key_version", 0),
    ],
)
@pytest.mark.parametrize("table", TABLES)
async def test_a_row_holds_a_secret_only_in_the_encrypted_shape(
    worker: asyncpg.Connection, table: str, column: str, value: object
) -> None:
    """A token written as it is, shorter than the smallest ciphertext or without its key
    and nonce, does not fit the table."""
    version, wrapped, nonce, ciphertext = seeds.envelope_values()
    envelope = {
        "key_version": version,
        "wrapped_key": wrapped,
        "nonce": nonce,
        "ciphertext": ciphertext,
    }
    envelope[column] = value
    if table == CREDENTIALS_TABLE:
        sql = (
            "INSERT INTO mailbox_credentials (space, mailbox_id, kind, scopes, key_version,"
            " wrapped_key, nonce, ciphertext) VALUES ('personal', $1, 'google_refresh_token',"
            " 's', $2, $3, $4, $5)"
        )
        args: tuple[object, ...] = (_box(), *envelope.values())
    else:
        sql = (
            "INSERT INTO mailbox_auth_flows (space, id, mailbox_id, state_hash, redirect_uri,"
            " key_version, wrapped_key, nonce, ciphertext, expires_at) VALUES ('personal', $1,"
            " 'personal_gmail', $2, 'http://127.0.0.1:1', $3, $4, $5, $6,"
            " now() + interval '5 minutes')"
        )
        args = (uuid.uuid4(), os.urandom(32), *envelope.values())
    assert await _refused(worker, sql, *args) == CHECK


async def test_no_column_of_the_schema_is_named_for_a_plain_secret(
    superuser: asyncpg.Connection,
) -> None:
    """ADR 0005: no column stores a token outside the envelope. Every table with a
    `ciphertext` has the whole envelope, and nothing is called a token, password, verifier
    or secret."""
    rows = await superuser.fetch(
        "SELECT table_name, column_name, data_type FROM information_schema.columns"
        " WHERE table_schema = 'public'"
    )
    columns: dict[str, dict[str, str]] = {}
    for row in rows:
        columns.setdefault(row["table_name"], {})[row["column_name"]] = row["data_type"]
    for table, found in columns.items():
        for name, kind in found.items():
            # A count of tokens is a number. Anything else with such a name would be a secret.
            words = ("token", "password", "verifier", "secret", "api_key", "private_key")
            if any(word in name for word in words):
                assert kind in ("integer", "bigint"), (table, name, kind)
        if "ciphertext" in found:
            assert {name: found[name] for name in ("wrapped_key", "nonce", "ciphertext")} == {
                "wrapped_key": "bytea",
                "nonce": "bytea",
                "ciphertext": "bytea",
            }, table
            assert found["key_version"] == "integer", table
    sealed = {table for table, found in columns.items() if "ciphertext" in found}
    assert sealed == {*TABLES, *TRAINER_TABLES, BRAIN_TABLE}


@pytest.mark.parametrize(
    ("column", "value"),
    [("mailbox_id", "Personal_Gmail"), ("mailbox_id", ""), ("kind", "password"), ("scopes", "")],
)
async def test_a_credential_names_a_mailbox_and_a_known_kind(
    worker: asyncpg.Connection, column: str, value: str
) -> None:
    row = {"mailbox_id": _box(), "kind": "google_refresh_token", "scopes": "s"} | {column: value}
    sql = (
        "INSERT INTO mailbox_credentials (space, mailbox_id, kind, scopes,"
        f" {seeds.ENVELOPE_COLUMNS}) VALUES ('personal', $1, $2, $3, $4, $5, $6, $7)"
    )
    assert await _refused(worker, sql, *row.values(), *seeds.envelope_values()) == CHECK


# Credentials


async def test_a_credential_is_stored_encrypted_and_read_back_by_its_own_space(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    keys, mailbox_id = _keys(), _box()
    envelope = keys.seal(TOKEN, table=CREDENTIALS_TABLE, record_id=mailbox_id)
    async with engine.begin() as conn:
        assert await get_credential(conn, OWN, mailbox_id) is None
        await store_credential(
            conn,
            space=OWN,
            mailbox_id=mailbox_id,
            kind=GOOGLE_REFRESH_TOKEN,
            scopes=SCOPES,
            envelope=envelope,
        )
    async with engine.connect() as conn:
        stored = await get_credential(conn, OWN, mailbox_id)
        assert await get_credential(conn, OTHER, mailbox_id) is None
    assert stored is not None
    assert (stored.kind, stored.scopes, stored.refused_at) == (GOOGLE_REFRESH_TOKEN, SCOPES, None)
    assert keys.open(stored.envelope, table=CREDENTIALS_TABLE, record_id=mailbox_id) == TOKEN
    # Nothing in the row is the token.
    row = await worker.fetchrow(
        "SELECT * FROM mailbox_credentials WHERE mailbox_id = $1", mailbox_id
    )
    assert row is not None
    assert all(TOKEN not in bytes(v) for v in row.values() if isinstance(v, bytes | bytearray))
    assert TOKEN.decode() not in str(dict(row))


async def test_a_new_authorisation_replaces_the_credential_and_makes_the_mailbox_usable_again(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    keys, mailbox_id = _keys(), _box()

    async def keep(token: bytes) -> None:
        async with engine.begin() as conn:
            await store_credential(
                conn,
                space=OWN,
                mailbox_id=mailbox_id,
                kind=GOOGLE_REFRESH_TOKEN,
                scopes=SCOPES,
                envelope=keys.seal(token, table=CREDENTIALS_TABLE, record_id=mailbox_id),
            )

    await keep(b"1//the-first-token-0000000")
    await worker.execute(
        "UPDATE mailbox_credentials SET refused_at = now() WHERE mailbox_id = $1", mailbox_id
    )
    await keep(TOKEN)
    async with engine.connect() as conn:
        stored = await get_credential(conn, OWN, mailbox_id)
    assert stored is not None
    assert stored.refused_at is None
    assert keys.open(stored.envelope, table=CREDENTIALS_TABLE, record_id=mailbox_id) == TOKEN
    assert (
        await worker.fetchval(
            "SELECT count(*) FROM mailbox_credentials WHERE mailbox_id = $1", mailbox_id
        )
        == 1
    )


async def test_a_credential_moved_to_another_mailbox_does_not_open(engine: AsyncEngine) -> None:
    """The row is bound to its mailbox. Copied under another mailbox's ID, even by someone
    who can write the table, it is useless."""
    keys, mailbox_id, other_box = _keys(), _box(), _box()
    envelope = keys.seal(TOKEN, table=CREDENTIALS_TABLE, record_id=mailbox_id)
    async with engine.begin() as conn:
        await store_credential(
            conn,
            space=OWN,
            mailbox_id=other_box,
            kind=GOOGLE_REFRESH_TOKEN,
            scopes=SCOPES,
            envelope=envelope,
        )
        stored = await get_credential(conn, OWN, other_box)
    assert stored is not None
    with pytest.raises(Exception, match="does not decrypt"):
        keys.open(stored.envelope, table=CREDENTIALS_TABLE, record_id=other_box)


async def test_rotating_the_key_rewraps_every_credential_of_the_space_once(
    engine: AsyncEngine, database: Database
) -> None:
    old_key, new_key = os.urandom(32), os.urandom(32)
    old = KeyRing(OWN, {1: old_key})
    boxes = [_box(), _box()]
    async with engine.begin() as conn:
        for mailbox_id in boxes:
            await store_credential(
                conn,
                space=OWN,
                mailbox_id=mailbox_id,
                kind=GOOGLE_REFRESH_TOKEN,
                scopes=SCOPES,
                envelope=old.seal(TOKEN, table=CREDENTIALS_TABLE, record_id=mailbox_id),
            )
    both = KeyRing(OWN, {1: old_key, 2: new_key})
    owner = await database.connect("af_owner")
    try:
        # Rows of other tests hold random bytes no key opens. Leave only this test's.
        await owner.execute("ALTER TABLE mailbox_credentials DISABLE ROW LEVEL SECURITY")
        await owner.execute(
            "DELETE FROM mailbox_credentials WHERE space = 'personal' AND mailbox_id <> ALL($1)",
            boxes,
        )
    finally:
        await owner.execute("ALTER TABLE mailbox_credentials ENABLE ROW LEVEL SECURITY")
        await owner.close()
    async with engine.begin() as conn:
        assert await rewrap_credentials(conn, both) == 2
    async with engine.begin() as conn:
        assert await rewrap_credentials(conn, both) == 0
        only_new = KeyRing(OWN, {2: new_key})
        for mailbox_id in boxes:
            stored = await get_credential(conn, OWN, mailbox_id)
            assert stored is not None
            assert stored.envelope.key_version == 2
            opened = only_new.open(stored.envelope, table=CREDENTIALS_TABLE, record_id=mailbox_id)
            assert opened == TOKEN


# Authorisations under way


async def _open(
    engine: AsyncEngine, state: str, lifetime: timedelta = timedelta(minutes=10)
) -> uuid.UUID:
    flow_id = uuid.uuid4()
    async with engine.begin() as conn:
        await open_auth_flow(
            conn,
            space=OWN,
            flow_id=flow_id,
            mailbox_id="personal_gmail",
            state=state,
            redirect_uri="http://127.0.0.1:53682",
            envelope=_keys().seal(b"verifier", table=AUTH_FLOWS_TABLE, record_id=str(flow_id)),
            lifetime=lifetime,
        )
    return flow_id


async def test_an_authorisation_is_found_by_its_state_and_used_once(
    engine: AsyncEngine, worker: asyncpg.Connection, database: Database
) -> None:
    state = f"state-{uuid.uuid4()}"
    flow_id = await _open(engine, state)
    # The table holds a hash of the state, not the state.
    row = await worker.fetchrow("SELECT * FROM mailbox_auth_flows WHERE id = $1", flow_id)
    assert row is not None
    assert bytes(row["state_hash"]) == state_hash(state)
    assert state not in str(dict(row))
    other = create_engine(database.space_url(OTHER))
    try:
        async with other.begin() as conn:
            # Another space's worker cannot use it, with the right state or not.
            assert await consume_auth_flow(conn, OTHER, state) is None
            assert await consume_auth_flow(conn, OWN, state) is None
    finally:
        await other.dispose()
    async with engine.begin() as conn:
        assert await consume_auth_flow(conn, OWN, f"{state}-wrong") is None
        flow = await consume_auth_flow(conn, OWN, state)
    assert flow is not None
    assert (flow.id, flow.mailbox_id, flow.redirect_uri, flow.live) == (
        flow_id,
        "personal_gmail",
        "http://127.0.0.1:53682",
        True,
    )
    async with engine.begin() as conn:
        assert await consume_auth_flow(conn, OWN, state) is None


async def test_the_database_lets_an_authorisation_be_used_only_once(
    worker: asyncpg.Connection,
) -> None:
    """Whatever the code does, a used authorisation cannot be made unused or used again."""
    flow_id, _ = await seeds.mailbox_auth_flow(worker, OWN)
    use = "UPDATE mailbox_auth_flows SET consumed_at = now() WHERE id = $1"
    assert await _refused(worker, use, flow_id) is None
    assert await _refused(worker, use, flow_id) == CHECK
    unuse = "UPDATE mailbox_auth_flows SET consumed_at = NULL WHERE id = $1"
    assert await _refused(worker, unuse, flow_id) == CHECK
    fresh, _ = await seeds.mailbox_auth_flow(worker, OWN)
    assert await _refused(worker, unuse, fresh) == CHECK
    for column in ("expires_at", "state_hash", "redirect_uri", "ciphertext", "mailbox_id"):
        sql = f"UPDATE mailbox_auth_flows SET {column} = {column} WHERE id = $1"
        assert await _refused(worker, sql, fresh) == DENIED, column


async def test_an_authorisation_lives_for_minutes_whatever_is_asked_for(
    engine: AsyncEngine, worker: asyncpg.Connection
) -> None:
    for lifetime in (timedelta(minutes=16), timedelta(days=1), timedelta(0), timedelta(minutes=-1)):
        with pytest.raises(Exception, match="short_lived"):
            await _open(engine, f"state-{uuid.uuid4()}", lifetime)
    assert (
        await _refused(
            worker,
            "INSERT INTO mailbox_auth_flows (space, id, mailbox_id, state_hash, redirect_uri,"
            f" {seeds.ENVELOPE_COLUMNS}, expires_at, created_at) VALUES ('personal', $1, 'box', $2,"
            " 'http://127.0.0.1:1', $3, $4, $5, $6, now() + interval '1 day',"
            " now() + interval '1 day')",
            uuid.uuid4(),
            os.urandom(32),
            *seeds.envelope_values(),
        )
        == DENIED
    )


async def test_an_authorisation_past_its_time_is_used_up_and_reported_as_dead(
    engine: AsyncEngine, database: Database
) -> None:
    state = f"state-{uuid.uuid4()}"
    flow_id = await _open(engine, state)
    owner = await database.connect("af_owner")
    try:
        # Only a test moves time. The owner role owns the table and belongs to no space.
        await owner.execute("ALTER TABLE mailbox_auth_flows DISABLE ROW LEVEL SECURITY")
        await owner.execute(
            "UPDATE mailbox_auth_flows SET created_at = now() - interval '11 minutes',"
            " expires_at = now() - interval '1 minute' WHERE id = $1",
            flow_id,
        )
    finally:
        await owner.execute("ALTER TABLE mailbox_auth_flows ENABLE ROW LEVEL SECURITY")
        await owner.close()
    async with engine.begin() as conn:
        flow = await consume_auth_flow(conn, OWN, state)
    assert flow is not None
    assert flow.live is False
    async with engine.begin() as conn:
        assert await consume_auth_flow(conn, OWN, state) is None


@pytest.mark.parametrize(
    "redirect",
    [
        "https://127.0.0.1:53682",
        "http://evil.example:53682",
        "http://127.0.0.1.evil.example:53682",
        "http://127.0.0.1:53682/path",
        "http://localhost:53682",
        "http://127.0.0.1",
    ],
)
async def test_the_database_keeps_only_a_redirect_to_the_owners_machine(
    worker: asyncpg.Connection, redirect: str
) -> None:
    sql = (
        "INSERT INTO mailbox_auth_flows (space, id, mailbox_id, state_hash, redirect_uri,"
        f" {seeds.ENVELOPE_COLUMNS}, expires_at) VALUES ('personal', $1, 'box', $2, $3, $4, $5,"
        " $6, $7, now() + interval '5 minutes')"
    )
    args = (uuid.uuid4(), os.urandom(32), redirect, *seeds.envelope_values())
    assert await _refused(worker, sql, *args) == CHECK
