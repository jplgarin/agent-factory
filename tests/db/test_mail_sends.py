"""The record of the drafts the owner asked to have sent (SPEC 5.1, PLAN M5a-4d-3): what
the database itself guarantees about it, with the worker's real role.

The point of the table is that a message does not go out twice. A send is written down as
begun before the mailbox is asked. Only one caller gets to write that, a send that is over
as `sent` stays so, and a send nobody knows the end of is never begun again."""

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from db.engine import create_engine
from db.mail import (
    ASKED,
    NOT_SENT,
    SENDS_TABLE,
    SENT,
    claim_send,
    draft_text,
    drafts_called,
    drafts_made,
    note_draft_made,
    note_send,
    record_draft,
)
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED, WRONG_STEP = "23514", "42501", "55000"
SEAL, OTHER_SEAL = "5e" * 32, "0f" * 32
TEXT = "Friday works for me."
SEND_SQL = (
    "INSERT INTO mail_sends (space, mailbox_id, draft_key, seal, asked_by)"
    " VALUES ('personal', $1, $2, $3, $4)"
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
def box() -> str:
    """A mailbox no other test has touched: the tests share one database."""
    return f"box_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def key() -> str:
    """A draft no other test has: a real key holds its mailbox, and so names one draft."""
    return uuid.uuid4().hex + uuid.uuid4().hex


async def _refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    """The SQLSTATE with which Postgres refuses `sql`, or None if it ran."""
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


async def _claim(engine: AsyncEngine, box: str, key: str, seal: str = SEAL) -> bool:
    async with engine.begin() as conn:
        return await claim_send(conn, OWN, box, key, seal=seal, asked_by="owner")


async def _end(
    engine: AsyncEngine, box: str, key: str, *, sent: bool, named: str | None = None
) -> None:
    async with engine.begin() as conn:
        await note_send(conn, OWN, box, key, sent=sent, provider_message_id=named)


async def _send(worker: asyncpg.Connection, box: str, key: str) -> Any:
    return await worker.fetchrow(
        "SELECT seal, asked_by, state, asked_at, done_at, provider_message_id"
        " FROM mail_sends WHERE mailbox_id = $1 AND draft_key = $2",
        box,
        key,
    )


async def _made(
    engine: AsyncEngine, box: str, key: str, *, body: str = TEXT, draft_id: str | None = "r1"
) -> None:
    """A draft on record as put into the mailbox, or as begun and never confirmed."""
    async with engine.begin() as conn:
        await record_draft(conn, OWN, box, reply_to="m1", key=key, body=body, shadow=False)
        if draft_id is not None:
            await note_draft_made(conn, OWN, box, key, draft_id)


# Beginning a send, once


async def test_a_send_is_begun_once_and_written_down_as_asked(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str
) -> None:
    assert await _claim(engine, box, key)
    row = await _send(worker, box, key)
    assert (row["seal"], row["asked_by"], row["state"]) == (SEAL, "owner", ASKED)
    assert (row["done_at"], row["provider_message_id"]) == (None, None)
    # A second caller is told no, whatever seal it brings, and the note stays as it is.
    assert not await _claim(engine, box, key)
    assert not await _claim(engine, box, key, OTHER_SEAL)
    assert await _send(worker, box, key) == row


async def test_of_many_callers_at_once_one_begins_the_send(
    engine: AsyncEngine, box: str, key: str
) -> None:
    claims = await asyncio.gather(*(_claim(engine, box, key) for _ in range(8)))
    assert sorted(claims) == [False] * 7 + [True]


async def test_a_send_that_went_out_is_never_begun_again(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str
) -> None:
    assert await _claim(engine, box, key)
    await _end(engine, box, key, sent=True, named="sent1")
    row = await _send(worker, box, key)
    assert (row["state"], row["provider_message_id"]) == (SENT, "sent1")
    assert row["done_at"] >= row["asked_at"]
    assert not await _claim(engine, box, key)
    # Saying again how it ended changes nothing, and neither does saying otherwise.
    await _end(engine, box, key, sent=False)
    await _end(engine, box, key, sent=True, named="sent2")
    assert await _send(worker, box, key) == row


async def test_a_send_the_provider_refused_can_be_asked_for_again(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str
) -> None:
    assert await _claim(engine, box, key)
    await _end(engine, box, key, sent=False, named="not kept: nothing was sent")
    first = await _send(worker, box, key)
    assert (first["state"], first["provider_message_id"]) == (NOT_SENT, None)
    assert first["done_at"] is not None
    # The owner asks again, perhaps under another seal. It is one send again, begun now.
    assert await _claim(engine, box, key, OTHER_SEAL)
    again = await _send(worker, box, key)
    assert (again["state"], again["seal"], again["done_at"]) == (ASKED, OTHER_SEAL, None)
    assert again["asked_at"] > first["asked_at"]
    assert not await _claim(engine, box, key)


async def test_a_send_without_an_end_stays_so_until_somebody_writes_one(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str
) -> None:
    """What a send that was cut off leaves behind. Nothing here turns it into a send that
    may be tried again: only an end that is known does."""
    assert await _claim(engine, box, key)
    for _ in range(3):
        assert not await _claim(engine, box, key)
    assert (await _send(worker, box, key))["state"] == ASKED


async def test_an_end_is_written_only_for_a_send_that_was_begun(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str
) -> None:
    await _end(engine, box, key, sent=True, named="sent1")
    assert await _send(worker, box, key) is None


async def test_each_mailbox_and_each_draft_has_its_own_send(
    engine: AsyncEngine, box: str, key: str
) -> None:
    other_key = uuid.uuid4().hex + uuid.uuid4().hex
    assert await _claim(engine, box, key)
    assert await _claim(engine, box, other_key)
    assert await _claim(engine, f"{box}_b", key)


# What the database keeps, whatever the code does


@pytest.mark.parametrize(
    ("before", "change"),
    [
        (ASKED, "state = 'asked'"),
        (SENT, "state = 'asked', done_at = NULL, provider_message_id = NULL"),
        (SENT, "state = 'not_sent', provider_message_id = NULL"),
        (SENT, "state = 'sent'"),
        (SENT, "seal = repeat('0f', 32)"),
        (NOT_SENT, "state = 'sent'"),
        (NOT_SENT, "state = 'not_sent'"),
        (NOT_SENT, "asked_by = 'somebody else'"),
    ],
)
async def test_a_send_takes_no_step_but_the_three_it_may(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str, before: str, change: str
) -> None:
    assert await _claim(engine, box, key)
    if before != ASKED:
        await _end(engine, box, key, sent=before == SENT)
    row = await _send(worker, box, key)
    update = f"UPDATE mail_sends SET {change} WHERE mailbox_id = $1 AND draft_key = $2"
    assert await _refused(worker, update, box, key) == WRONG_STEP
    assert await _send(worker, box, key) == row


async def test_a_worker_cannot_rewrite_or_remove_a_send(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str
) -> None:
    assert await _claim(engine, box, key)
    own = f"WHERE mailbox_id = '{box}'"
    for change in (
        f"draft_key = '{'0' * 64}'",
        "mailbox_id = 'another_box'",
        "space = 'synaption'",
    ):
        assert await _refused(worker, f"UPDATE mail_sends SET {change} {own}") == DENIED, change
    assert await _refused(worker, f"DELETE FROM mail_sends {own}") == DENIED
    assert await _refused(worker, "TRUNCATE mail_sends") == DENIED
    # A send begins as asked, now. A worker cannot write one down as sent, or as older.
    for column, value in (
        ("state", "'sent'"),
        ("asked_at", "now() - interval '1 year'"),
        ("done_at", "now()"),
        ("provider_message_id", "'sent1'"),
    ):
        claimed = SEND_SQL.replace("asked_by)", f"asked_by, {column})").replace(
            "$4)", f"$4, {value})"
        )
        assert await _refused(worker, claimed, box, "0" * 64, SEAL, "owner") == DENIED, column


@pytest.mark.parametrize(
    ("mailbox", "draft", "seal", "asked_by"),
    [
        ("Not-An-ID", "a1" * 32, SEAL, "owner"),
        ("box_a", "a1" * 31, SEAL, "owner"),
        ("box_a", "A1" * 32, SEAL, "owner"),
        ("box_a", "g1" * 32, SEAL, "owner"),
        ("box_a", "a1" * 32, SEAL[:-1], "owner"),
        ("box_a", "a1" * 32, SEAL.upper(), "owner"),
        ("box_a", "a1" * 32, "", "owner"),
        ("box_a", "a1" * 32, SEAL, ""),
        ("box_a", "a1" * 32, SEAL, "o" * 101),
    ],
)
async def test_a_send_that_makes_no_sense_does_not_fit_the_table(
    worker: asyncpg.Connection, mailbox: str, draft: str, seal: str, asked_by: str
) -> None:
    assert await _refused(worker, SEND_SQL, mailbox, draft, seal, asked_by) == CHECK


@pytest.mark.parametrize(
    "end",
    [
        # Over without saying when, or not over and saying when.
        "state = 'sent'",
        "state = 'not_sent'",
        # A message that was sent by a send that was not.
        "state = 'not_sent', done_at = now(), provider_message_id = 'sent1'",
        "state = 'sent', done_at = now(), provider_message_id = ''",
        f"state = 'sent', done_at = now(), provider_message_id = '{'s' * 201}'",
        "state = 'lost', done_at = now()",
    ],
)
async def test_an_end_that_makes_no_sense_does_not_fit_the_table(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str, end: str
) -> None:
    assert await _claim(engine, box, key)
    update = f"UPDATE mail_sends SET {end} WHERE mailbox_id = $1 AND draft_key = $2"
    assert await _refused(worker, update, box, key) in (CHECK, WRONG_STEP)
    assert (await _send(worker, box, key))["state"] == ASKED


async def test_the_other_space_sees_and_changes_nothing_of_it(
    database: Database, engine: AsyncEngine, worker: asyncpg.Connection, box: str, key: str
) -> None:
    assert await _claim(engine, box, key)
    other = await database.connect(OTHER.db_role)
    try:
        assert await other.fetch("SELECT 1 FROM mail_sends WHERE mailbox_id = $1", box) == []
        done = "UPDATE mail_sends SET state = 'sent', done_at = now() WHERE mailbox_id = $1"
        assert await other.execute(done, box) == "UPDATE 0"
        assert await _refused(other, SEND_SQL, box, key, SEAL, "owner") == DENIED
    finally:
        await other.close()
    assert (await _send(worker, box, key))["state"] == ASKED
    assert SENDS_TABLE == "mail_sends"


# The drafts a mailbox was given, for the owner to look at


async def test_only_a_draft_the_mailbox_took_is_listed(
    engine: AsyncEngine, box: str, key: str
) -> None:
    recorded, begun = (uuid.uuid4().hex + uuid.uuid4().hex for _ in range(2))
    await _made(engine, box, key, draft_id="r1")
    # One that was only recorded in shadow mode, and one the mailbox never said it took.
    async with engine.begin() as conn:
        await record_draft(conn, OWN, box, reply_to="m2", key=recorded, body=TEXT, shadow=True)
    await _made(engine, box, begun, draft_id=None)
    async with engine.connect() as conn:
        listed = [d for d in await drafts_made(conn, OWN, limit=1000) if d.mailbox_id == box]
        assert await drafts_called(conn, OWN, recorded, limit=5) == []
        assert await drafts_called(conn, OWN, begun, limit=5) == []
    (draft,) = listed
    assert (draft.key, draft.reply_to, draft.provider_draft_id) == (key, "m1", "r1")
    assert draft.body_hash == hashlib.sha256(TEXT.encode()).digest()
    assert draft.send_state is None
    assert draft.made_at is not None


async def test_a_draft_says_how_far_its_send_got(engine: AsyncEngine, box: str, key: str) -> None:
    await _made(engine, box, key)

    async def state() -> str | None:
        async with engine.connect() as conn:
            (draft,) = await drafts_called(conn, OWN, key, limit=5)
        return draft.send_state

    assert await state() is None
    assert await _claim(engine, box, key)
    assert await state() == ASKED
    await _end(engine, box, key, sent=False)
    assert await state() == NOT_SENT
    assert await _claim(engine, box, key)
    await _end(engine, box, key, sent=True, named="sent1")
    assert await state() == SENT


async def test_drafts_are_listed_newest_first_and_no_more_than_asked_for(
    engine: AsyncEngine, box: str
) -> None:
    keys = [uuid.uuid4().hex + uuid.uuid4().hex for _ in range(3)]
    for key in keys:
        # Each in a transaction of its own: a row is as old as the one that wrote it.
        await _made(engine, box, key)
    async with engine.connect() as conn:
        everything = await drafts_made(conn, OWN, limit=1000)
        newest = await drafts_made(conn, OWN, limit=2)
    mine = [draft.key for draft in everything if draft.mailbox_id == box]
    assert mine == keys[::-1]
    assert [draft.key for draft in newest] == [draft.key for draft in everything[:2]]
    assert [d.made_at for d in everything] == sorted((d.made_at for d in everything), reverse=True)


async def test_a_draft_is_named_by_the_beginning_of_its_key(engine: AsyncEngine, box: str) -> None:
    start = uuid.uuid4().hex[:20]
    first, second = start + "a" * 44, start + "b" * 44
    await _made(engine, box, first)
    await _made(engine, box, second)
    async with engine.connect() as conn:
        assert [d.key for d in await drafts_called(conn, OWN, first, limit=5)] == [first]
        assert [d.key for d in await drafts_called(conn, OWN, start + "a", limit=5)] == [first]
        both = await drafts_called(conn, OWN, start, limit=5)
        assert sorted(d.key for d in both) == [first, second]
        assert len(await drafts_called(conn, OWN, start, limit=1)) == 1
        assert await drafts_called(conn, OWN, start + "c", limit=5) == []
        # Only a beginning names a draft: the end of a key, or its middle, names none.
        assert await drafts_called(conn, OWN, "a" * 44, limit=5) == []


async def test_the_other_space_is_shown_none_of_these_drafts(
    database: Database, engine: AsyncEngine, box: str, key: str
) -> None:
    await _made(engine, box, key)
    other = create_engine(database.space_url(OTHER))
    try:
        async with other.connect() as conn:
            assert await drafts_called(conn, OTHER, key, limit=5) == []
            assert await drafts_called(conn, OWN, key, limit=5) == []
            assert all(d.mailbox_id != box for d in await drafts_made(conn, OTHER, limit=1000))
            digest = hashlib.sha256(TEXT.encode()).digest()
            assert await draft_text(conn, OWN, digest) is None
    finally:
        await other.dispose()


async def test_the_text_of_a_draft_is_read_back_until_retention_deletes_it(
    superuser: asyncpg.Connection, engine: AsyncEngine, box: str, key: str
) -> None:
    body = f"A text of its own, {uuid.uuid4().hex}.\nWith a second line."
    await _made(engine, box, key, body=body)
    digest = hashlib.sha256(body.encode()).digest()
    async with engine.connect() as conn:
        assert await draft_text(conn, OWN, digest) == body
        assert await draft_text(conn, OWN, hashlib.sha256(b"never written").digest()) is None
    await superuser.execute("DELETE FROM message_content WHERE content_hash = $1", digest)
    async with engine.connect() as conn:
        assert await draft_text(conn, OWN, digest) is None
