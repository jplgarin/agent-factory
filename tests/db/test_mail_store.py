"""The stored copy of a mailbox (SPEC 5.2): what the database itself guarantees, and the sync
of `core.mail.sync` running against the real tables with the worker's real role. And the
record of what the mail tools did to a message, or in shadow mode would have done, and of
the replies they drafted.

The sync itself is tested in memory in tests/unit/test_mail_sync.py. Here the same steps
write through `db.mail.MailStore`, to show that the store keeps the promises the sync relies
on: a step that runs twice leaves the same rows, and what is seen is told apart by time.
"""

import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from core.domain.space import Space
from core.mail.models import MailAction, MessageMeta, SenderCheck, SyncPhase, SyncState
from core.mail.provider import MailRateLimitedError
from core.mail.sync import SyncLimits, SyncReport, sync_mailbox
from db.engine import create_engine
from db.mail import (
    ACTIONS_TABLE,
    DRAFTS_TABLE,
    MESSAGES_TABLE,
    SYNC_STATE_TABLE,
    DraftRecord,
    MailStore,
    MessageFilter,
    clear_refusal,
    draft_on_record,
    find_messages,
    get_message,
    is_refused,
    label_given,
    labels_in_use,
    mark_refused,
    message_counts,
    note_draft_made,
    record_action,
    record_draft,
    sender_check_counts,
    sync_summaries,
)
from db.mailbox_credentials import (
    GOOGLE_REFRESH_TOKEN,
    credential_states,
    get_credential,
    refuse_credential,
    store_credential,
)
from integrations.crypto.envelope import Envelope
from tests.db import seeds
from tests.db.catalog import sqlstate
from tests.db.conftest import Database
from tests.unit.mail_fakes import NOW, FakeMailbox, message

TABLES = (MESSAGES_TABLE, SYNC_STATE_TABLE, ACTIONS_TABLE, DRAFTS_TABLE)
OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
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


def _box() -> str:
    return f"box_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def box() -> str:
    """A mailbox no other test has touched: the tests share one database."""
    return _box()


@pytest.fixture
def store(engine: AsyncEngine, box: str) -> MailStore:
    return MailStore(engine, OWN, box)


async def _refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    """The SQLSTATE with which Postgres refuses `sql`, or None if it ran."""
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


async def _rows(worker: asyncpg.Connection, box: str) -> dict[str, asyncpg.Record]:
    rows = await worker.fetch("SELECT * FROM mail_messages WHERE mailbox_id = $1", box)
    return {row["provider_id"]: row for row in rows}


async def _present(worker: asyncpg.Connection, box: str) -> set[str]:
    return {pid for pid, row in (await _rows(worker, box)).items() if row["gone_at"] is None}


async def run(
    mailbox: FakeMailbox,
    store: MailStore,
    *,
    minutes: int = 0,
    max_fetches: int = 100,
    max_pages: int = 20,
) -> SyncReport:
    """One run of the sync from the state stored last, `minutes` after NOW."""
    limits = SyncLimits(max_fetches=max_fetches, max_pages=max_pages)
    state = await store.load_state()
    return await sync_mailbox(
        mailbox, store, state, now=NOW + timedelta(minutes=minutes), limits=limits
    )


# Who reaches the rows


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("space", list(Space))
async def test_the_gateway_reaches_no_mail(database: Database, table: str, space: Space) -> None:
    """The gateway asks the space's worker how a mailbox is doing. Its own roles have no
    right on the copy of the mail or on the state of its sync."""
    gateway = await database.connect(space.gateway_db_role)
    try:
        for sql in (
            f"SELECT 1 FROM {table}",
            f"SELECT count(*) FROM {table}",
            f"UPDATE {table} SET mailbox_id = 'x'",
            f"DELETE FROM {table}",
            f"INSERT INTO {table} (space) VALUES ('{space.value}')",
        ):
            assert await _refused(gateway, sql) == DENIED, sql
    finally:
        await gateway.close()


@pytest.mark.parametrize("table", TABLES)
async def test_a_worker_reaches_only_its_own_spaces_mail(
    database: Database, worker: asyncpg.Connection, table: str
) -> None:
    other = await database.connect(OTHER.db_role)
    try:
        await seeds.SEEDS[table](other, OTHER)
        assert await other.fetchval(f"SELECT count(*) FROM {table}") != 0
    finally:
        await other.close()
    await seeds.SEEDS[table](worker, OWN)
    assert await worker.fetchval(f"SELECT count(*) FROM {table} WHERE space = 'synaption'") == 0
    # What a row is found by never changes, and nothing is deleted: a message that is gone
    # is marked, and the retention job of M7 is what removes rows.
    assert await _refused(worker, f"DELETE FROM {table}") == DENIED
    assert await _refused(worker, f"UPDATE {table} SET mailbox_id = 'x'") == DENIED
    assert await _refused(worker, f"UPDATE {table} SET space = 'synaption'") == DENIED


async def test_a_worker_cannot_rewrite_when_a_message_was_first_seen(
    worker: asyncpg.Connection,
) -> None:
    await seeds.mail_message(worker, OWN)
    assert await _refused(worker, "UPDATE mail_messages SET first_seen_at = now()") == DENIED
    assert await _refused(worker, "UPDATE mail_messages SET provider_id = 'x'") == DENIED
    assert await _refused(worker, "UPDATE mail_sync_state SET created_at = now()") == DENIED
    sql = (
        "INSERT INTO mail_messages (space, mailbox_id, provider_id, sender, recipients,"
        " subject, snippet, received_at, labels, in_inbox, in_sent, unread, size_bytes,"
        " seen_at, first_seen_at) VALUES ('personal', $1, 'm', '', '{}', '', '', now(), '{}',"
        " true, false, false, 0, now(), now() - interval '1 year')"
    )
    assert await _refused(worker, sql, _box()) == DENIED


# What the tools did, or would have done

ACTION_SQL = (
    "INSERT INTO mail_actions (space, mailbox_id, provider_id, action, labels, shadow, last_at)"
    " VALUES ('personal', $1, $2, $3, $4, $5, now())"
)


async def _actions(worker: asyncpg.Connection, box: str) -> list[asyncpg.Record]:
    return await worker.fetch(
        "SELECT provider_id, action, labels, shadow, first_at, last_at FROM mail_actions"
        " WHERE mailbox_id = $1 ORDER BY first_at, action, labels, shadow",
        box,
    )


async def test_the_same_thing_on_the_same_message_is_recorded_once(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str
) -> None:
    for _ in range(2):
        async with engine.begin() as conn:
            await record_action(conn, OWN, box, "m1", MailAction.MARK_READ, shadow=True)
    [row] = await _actions(worker, box)
    assert (row["provider_id"], row["action"], row["labels"], row["shadow"]) == (
        "m1",
        "mark_read",
        [],
        True,
    )
    # When it was first asked for stays. When it was last asked for moves.
    assert row["last_at"] > row["first_at"]
    async with engine.begin() as conn:
        await record_action(conn, OWN, box, "m1", MailAction.MARK_READ, shadow=True)
    [again] = await _actions(worker, box)
    assert again["first_at"] == row["first_at"]
    assert again["last_at"] > row["last_at"]


async def test_what_differs_is_recorded_apart(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str
) -> None:
    async with engine.begin() as conn:
        for action, labels, shadow, message_id in (
            (MailAction.ARCHIVE, (), True, "m1"),
            # The same on another message, and for real where it was only recorded.
            (MailAction.ARCHIVE, (), True, "m2"),
            (MailAction.ARCHIVE, (), False, "m1"),
            (MailAction.MARK_READ, (), True, "m1"),
            (MailAction.APPLY_LABELS, ("AF/travel", "AF/finance"), True, "m1"),
            # The same labels in another order, and one of them twice: the same row.
            (MailAction.APPLY_LABELS, ("AF/finance", "AF/travel", "AF/finance"), True, "m1"),
            # Other labels: another row.
            (MailAction.APPLY_LABELS, ("AF/finance",), True, "m1"),
        ):
            await record_action(conn, OWN, box, message_id, action, labels=labels, shadow=shadow)
    rows = await _actions(worker, box)
    assert [(r["provider_id"], r["action"], r["labels"], r["shadow"]) for r in rows] == [
        ("m1", "apply_labels", ["AF/finance"], True),
        ("m1", "apply_labels", ["AF/finance", "AF/travel"], True),
        ("m1", "archive", [], False),
        ("m1", "archive", [], True),
        ("m2", "archive", [], True),
        ("m1", "mark_read", [], True),
    ]
    # The same message ID in another mailbox is another message.
    other_box = _box()
    async with engine.begin() as conn:
        await record_action(conn, OWN, other_box, "m1", MailAction.ARCHIVE, shadow=True)
    assert len(await _actions(worker, box)) == 6
    assert len(await _actions(worker, other_box)) == 1


async def test_the_label_a_message_was_given_last_is_the_one_it_has(
    engine: AsyncEngine, box: str
) -> None:
    """For a mailbox that has folders and no labels, this record is where a label lives."""

    async def given(message: str = "m1", *, counting_shadow: bool = False) -> str | None:
        async with engine.connect() as conn:
            return await label_given(conn, OWN, box, message, counting_shadow=counting_shadow)

    async def give(*labels: str, shadow: bool = False, message: str = "m1") -> None:
        async with engine.begin() as conn:
            await record_action(
                conn, OWN, box, message, MailAction.APPLY_LABELS, labels=labels, shadow=shadow
            )

    assert await given() is None
    # Something else that was done to it is no label.
    async with engine.begin() as conn:
        await record_action(conn, OWN, box, "m1", MailAction.ARCHIVE, shadow=False)
        await record_action(conn, OWN, box, "m1", MailAction.MARK_READ, shadow=False)
    assert await given() is None
    # A label that was only recorded was not given. In shadow mode it tells where the
    # message would go.
    await give("AF/travel", shadow=True)
    assert await given() is None
    assert await given(counting_shadow=True) == "AF/travel"
    await give("AF/finance")
    assert await given() == "AF/finance"
    assert await given(counting_shadow=True) == "AF/finance"
    await give("AF/admin")
    assert await given() == "AF/admin"
    # Given again, an earlier label is the last one given.
    await give("AF/finance")
    assert await given() == "AF/finance"
    # Of several given in one call, the first by name.
    await give("AF/zebra", "AF/apple", "AF/mango")
    assert await given() == "AF/apple"
    # Recorded in shadow mode later, a label does not replace one that was given.
    await give("AF/travel", shadow=True)
    assert await given() == "AF/apple"
    assert await given(counting_shadow=True) == "AF/travel"
    # Whatever else is done to the message afterwards, its label is its label.
    async with engine.begin() as conn:
        await record_action(conn, OWN, box, "m1", MailAction.MARK_READ, shadow=False)
        await record_action(conn, OWN, box, "m1", MailAction.ARCHIVE, shadow=True)
    assert await given() == "AF/apple"
    assert await given(counting_shadow=True) == "AF/travel"
    # Another message, and the same ID in another mailbox, have their own.
    assert await given("m2") is None
    await give("AF/other", message="m2")
    assert await given() == "AF/apple"
    other_box = _box()
    async with engine.begin() as conn:
        await record_action(
            conn, OWN, other_box, "m1", MailAction.APPLY_LABELS, labels=["AF/x"], shadow=False
        )
    assert await given() == "AF/apple"
    async with engine.connect() as conn:
        # And the other space's worker would not see this one at all.
        assert await label_given(conn, OTHER, box, "m1", counting_shadow=True) is None


async def test_a_worker_records_only_for_its_own_space(
    database: Database, engine: AsyncEngine, worker: asyncpg.Connection, box: str
) -> None:
    with pytest.raises(DBAPIError):
        async with engine.begin() as conn:
            await record_action(conn, OTHER, box, "m1", MailAction.ARCHIVE, shadow=True)
    assert await _actions(worker, box) == []
    async with engine.begin() as conn:
        await record_action(conn, OWN, box, "m1", MailAction.ARCHIVE, shadow=True)
    other = await database.connect(OTHER.db_role)
    try:
        assert await _actions(other, box) == []
        # What the other space's worker asks for again is its own row, not this one.
        sql = ACTION_SQL.replace("'personal'", "'synaption'")
        assert await _refused(other, sql, box, "m1", "archive", [], True) is None
        assert len(await _actions(other, box)) == 1
    finally:
        await other.close()
    [row] = await _actions(worker, box)
    assert row["last_at"] == row["first_at"]


async def test_a_worker_cannot_rewrite_what_was_recorded(
    worker: asyncpg.Connection, box: str
) -> None:
    assert await _refused(worker, ACTION_SQL, box, "m1", "archive", [], True) is None
    own = f"WHERE mailbox_id = '{box}'"
    for change in (
        "provider_id = 'm2'",
        "action = 'mark_read'",
        "labels = '{AF/x}'",
        # Something only recorded cannot be turned into something done, or back.
        "shadow = false",
        "first_at = now() - interval '1 year'",
    ):
        assert await _refused(worker, f"UPDATE mail_actions SET {change} {own}") == DENIED, change
    assert await _refused(worker, f"DELETE FROM mail_actions {own}") == DENIED
    # When it was first asked for is the database's to say.
    backdated = ACTION_SQL.replace("last_at)", "last_at, first_at)").replace(
        "now())", "now(), now() - interval '1 year')"
    )
    assert await _refused(worker, backdated, box, "m3", "archive", [], True) == DENIED
    assert await _refused(worker, f"UPDATE mail_actions SET last_at = now() {own}") is None


@pytest.mark.parametrize(
    ("mailbox", "message", "action", "labels"),
    [
        ("box_a", "m1", "delete", []),
        ("box_a", "m1", "send", []),
        ("box_a", "m1", "trash", []),
        # Labels belong to labelling, and labelling has some.
        ("box_a", "m1", "archive", ["AF/x"]),
        ("box_a", "m1", "mark_read", ["AF/x"]),
        ("box_a", "m1", "apply_labels", []),
        ("box_a", "m1", "apply_labels", [f"AF/l{n}" for n in range(11)]),
        ("box_a", "", "archive", []),
        ("box_a", "m" * 201, "archive", []),
        ("Not-An-ID", "m1", "archive", []),
    ],
)
async def test_an_action_that_makes_no_sense_does_not_fit_the_table(
    worker: asyncpg.Connection, mailbox: str, message: str, action: str, labels: list[str]
) -> None:
    assert await _refused(worker, ACTION_SQL, mailbox, message, action, labels, True) == CHECK


# The replies the tools drafted, or would have drafted

KEY, OTHER_KEY = "a1" * 32, "b2" * 32
TEXT = "Friday works for me."
DRAFT_SQL = (
    "INSERT INTO mail_drafts (space, mailbox_id, draft_key, shadow, reply_to, body_hash, last_at)"
    " VALUES ('personal', $1, $2, $3, $4, $5, now())"
)


def _hash(body: str = TEXT) -> bytes:
    return hashlib.sha256(body.encode()).digest()


async def _drafts(worker: asyncpg.Connection, box: str) -> list[asyncpg.Record]:
    return await worker.fetch(
        "SELECT draft_key, shadow, reply_to, body_hash, provider_draft_id, first_at, last_at"
        " FROM mail_drafts WHERE mailbox_id = $1 ORDER BY draft_key, shadow",
        box,
    )


async def _draft(
    engine: AsyncEngine, box: str, *, shadow: bool, key: str = KEY, body: str = TEXT
) -> None:
    async with engine.begin() as conn:
        await record_draft(conn, OWN, box, reply_to="m1", key=key, body=body, shadow=shadow)


async def _on_record(engine: AsyncEngine, box: str, key: str = KEY) -> DraftRecord | None:
    async with engine.connect() as conn:
        return await draft_on_record(conn, OWN, box, key)


async def test_a_draft_is_recorded_once_and_its_text_is_kept_where_retention_reaches_it(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str
) -> None:
    for _ in range(2):
        await _draft(engine, box, shadow=True)
    [row] = await _drafts(worker, box)
    assert (row["draft_key"], row["shadow"], row["reply_to"], row["provider_draft_id"]) == (
        KEY,
        True,
        "m1",
        None,
    )
    assert row["body_hash"] == _hash()
    assert row["last_at"] > row["first_at"]
    # The row holds no text. The text is in `message_content`, under its hash, once.
    texts = await worker.fetch(
        "SELECT content FROM message_content WHERE content_hash = $1", _hash()
    )
    assert [bytes(found["content"]) for found in texts] == [TEXT.encode()]
    assert TEXT not in str(dict(row))
    # Recorded only: nothing says that a mailbox holds it, or is to hold it.
    assert await _on_record(engine, box) is None


async def test_a_draft_that_is_to_be_made_is_told_from_one_the_mailbox_holds(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str
) -> None:
    assert await _on_record(engine, box) is None
    await _draft(engine, box, shadow=False)
    # Asked for, and not known to be there: a call may have been cut off.
    assert await _on_record(engine, box) == DraftRecord(provider_draft_id=None)
    async with engine.begin() as conn:
        await note_draft_made(conn, OWN, box, KEY, "r1")
    assert await _on_record(engine, box) == DraftRecord(provider_draft_id="r1")
    # Asked for again, it is the same draft in the same place.
    await _draft(engine, box, shadow=False)
    assert await _on_record(engine, box) == DraftRecord(provider_draft_id="r1")
    # Of two calls that each made it, the first to say so is the one on record.
    async with engine.begin() as conn:
        await note_draft_made(conn, OWN, box, KEY, "r2")
    assert await _on_record(engine, box) == DraftRecord(provider_draft_id="r1")
    [row] = await _drafts(worker, box)
    assert row["last_at"] > row["first_at"]


async def test_what_was_only_recorded_and_what_was_made_are_two_rows(
    engine: AsyncEngine, worker: asyncpg.Connection, box: str
) -> None:
    await _draft(engine, box, shadow=True)
    await _draft(engine, box, shadow=False)
    await _draft(engine, box, shadow=False, key=OTHER_KEY, body="Another text.")
    # The same key in another mailbox is another draft.
    other_box = _box()
    assert await _on_record(engine, other_box) is None
    await _draft(engine, other_box, shadow=False)
    async with engine.begin() as conn:
        await note_draft_made(conn, OWN, box, KEY, "r1")
    rows = await _drafts(worker, box)
    assert [(r["draft_key"], r["shadow"], r["provider_draft_id"]) for r in rows] == [
        (KEY, False, "r1"),
        # Saying that the mailbox holds a draft says nothing about the one that was
        # only recorded, or about another draft.
        (KEY, True, None),
        (OTHER_KEY, False, None),
    ]
    # The other mailbox's draft was not marked with this one, and is marked on its own.
    assert await _on_record(engine, other_box) == DraftRecord(provider_draft_id=None)
    async with engine.begin() as conn:
        await note_draft_made(conn, OWN, other_box, KEY, "r9")
    assert await _on_record(engine, other_box) == DraftRecord(provider_draft_id="r9")
    assert await _on_record(engine, box) == DraftRecord(provider_draft_id="r1")
    assert await _on_record(engine, box, OTHER_KEY) == DraftRecord(provider_draft_id=None)


async def test_a_worker_records_drafts_only_for_its_own_space(
    database: Database, engine: AsyncEngine, worker: asyncpg.Connection, box: str
) -> None:
    with pytest.raises(DBAPIError):
        async with engine.begin() as conn:
            await record_draft(
                conn, OTHER, box, reply_to="m1", key=KEY, body="Not for here.", shadow=False
            )
    assert await _drafts(worker, box) == []
    # The text went nowhere either: the whole step is one transaction.
    assert (
        await worker.fetchval(
            "SELECT count(*) FROM message_content WHERE content_hash = $1",
            _hash("Not for here."),
        )
        == 0
    )
    await _draft(engine, box, shadow=False)
    async with engine.begin() as conn:
        # Named by the other space, this draft is not there to be marked or read.
        await note_draft_made(conn, OTHER, box, KEY, "r1")
        assert await draft_on_record(conn, OTHER, box, KEY) is None
    assert await _on_record(engine, box) == DraftRecord(provider_draft_id=None)
    other = await database.connect(OTHER.db_role)
    try:
        assert await _drafts(other, box) == []
    finally:
        await other.close()


async def test_a_worker_cannot_rewrite_a_recorded_draft(
    worker: asyncpg.Connection, box: str
) -> None:
    assert await _refused(worker, DRAFT_SQL, box, KEY, False, "m1", _hash()) is None
    own = f"WHERE mailbox_id = '{box}'"
    for change in (
        f"draft_key = '{OTHER_KEY}'",
        "reply_to = 'm2'",
        "body_hash = sha256('another text')",
        # A draft that was only recorded cannot be turned into one that was made, or back.
        "shadow = true",
        "first_at = now() - interval '1 year'",
    ):
        assert await _refused(worker, f"UPDATE mail_drafts SET {change} {own}") == DENIED, change
    assert await _refused(worker, f"DELETE FROM mail_drafts {own}") == DENIED
    # Where the draft is cannot be claimed when the row is written, and when it was first
    # asked for is the database's to say.
    claimed = DRAFT_SQL.replace("last_at)", "last_at, provider_draft_id)").replace(
        "now())", "now(), 'r1')"
    )
    assert await _refused(worker, claimed, box, OTHER_KEY, False, "m1", _hash()) == DENIED
    backdated = DRAFT_SQL.replace("last_at)", "last_at, first_at)").replace(
        "now())", "now(), now() - interval '1 year')"
    )
    assert await _refused(worker, backdated, box, OTHER_KEY, False, "m1", _hash()) == DENIED
    mark = f"UPDATE mail_drafts SET provider_draft_id = 'r1', last_at = now() {own}"
    assert await _refused(worker, mark) is None


@pytest.mark.parametrize(
    ("mailbox", "key", "reply_to", "body_hash"),
    [
        ("Not-An-ID", KEY, "m1", _hash()),
        ("box_a", KEY[:-1], "m1", _hash()),
        ("box_a", KEY + "a", "m1", _hash()),
        ("box_a", KEY.upper(), "m1", _hash()),
        ("box_a", "g" * 64, "m1", _hash()),
        ("box_a", KEY, "", _hash()),
        ("box_a", KEY, "m" * 201, _hash()),
        ("box_a", KEY, "m1", _hash()[:-1]),
        ("box_a", KEY, "m1", b""),
    ],
)
async def test_a_draft_that_makes_no_sense_does_not_fit_the_table(
    worker: asyncpg.Connection, mailbox: str, key: str, reply_to: str, body_hash: bytes
) -> None:
    assert await _refused(worker, DRAFT_SQL, mailbox, key, False, reply_to, body_hash) == CHECK


@pytest.mark.parametrize(("shadow", "draft_id"), [(True, "r1"), (False, ""), (False, "r" * 201)])
async def test_only_a_draft_that_was_made_has_a_place_in_the_mailbox(
    worker: asyncpg.Connection, box: str, shadow: bool, draft_id: str
) -> None:
    assert await _refused(worker, DRAFT_SQL, box, KEY, shadow, "m1", _hash()) is None
    mark = "UPDATE mail_drafts SET provider_draft_id = $1 WHERE mailbox_id = $2"
    assert await _refused(worker, mark, draft_id, box) == CHECK


# The shape of a row


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("sender", "s" * 1001),
        ("subject", "s" * 1001),
        ("snippet", "s" * 501),
        ("message_id", "m" * 1001),
        ("recipients", ["r@example.com"] * 51),
        ("labels", ["L"] * 101),
        ("size_bytes", -1),
        ("provider_id", ""),
        ("provider_id", "p" * 201),
        ("mailbox_id", "Not-An-ID"),
        ("stamp", "s" * 65),
        # One of three words, or nothing.
        ("sender_check", "trusted"),
        ("sender_check", ""),
    ],
)
async def test_a_message_row_stays_small_whatever_its_sender_wrote(
    worker: asyncpg.Connection, column: str, value: object
) -> None:
    values: dict[str, object] = {
        "space": "personal",
        "mailbox_id": _box(),
        "provider_id": "m1",
        "message_id": "<m1@mail.example>",
        "sender": "Sam Sender <sam@example.com>",
        "recipients": ["alex.example@example.com"],
        "subject": "A synthetic subject",
        "snippet": "A synthetic snippet",
        "received_at": NOW,
        "labels": ["INBOX"],
        "in_inbox": True,
        "in_sent": False,
        "unread": True,
        "size_bytes": 2048,
        "stamp": "s" * 64,
        "sender_check": "failed",
        "seen_at": NOW,
    }
    columns = ", ".join(values)
    marks = ", ".join(f"${n}" for n in range(1, len(values) + 1))
    sql = f"INSERT INTO mail_messages ({columns}) VALUES ({marks})"
    assert await _refused(worker, sql, *values.values()) is None
    values["mailbox_id"] = _box()
    values[column] = value
    assert await _refused(worker, sql, *values.values()) == CHECK


@pytest.mark.parametrize(
    "sql",
    [
        # With a cursor, so that only the rule about the phase can turn it down.
        "INSERT INTO mail_sync_state (space, mailbox_id, phase, cursor)"
        " VALUES ('personal', $1, 'half', '5000')",
        # Following changes needs a cursor to follow them from.
        "INSERT INTO mail_sync_state (space, mailbox_id, phase)"
        " VALUES ('personal', $1, 'incremental')",
        "INSERT INTO mail_sync_state (space, mailbox_id, phase, cursor)"
        " VALUES ('personal', $1, 'full', repeat('c', 201))",
        "INSERT INTO mail_sync_state (space, mailbox_id, phase, page)"
        " VALUES ('personal', $1, 'full', repeat('p', 2001))",
        "INSERT INTO mail_sync_state (space, mailbox_id, phase, last_outcome)"
        " VALUES ('personal', $1, 'full', repeat('o', 101))",
        "INSERT INTO mail_sync_state (space, mailbox_id, phase, last_detail)"
        " VALUES ('personal', $1, 'full', repeat('d', 101))",
        # How far back the copy reaches is a number of days, and a sensible one.
        "INSERT INTO mail_sync_state (space, mailbox_id, phase, window_days)"
        " VALUES ('personal', $1, 'full', 0)",
        "INSERT INTO mail_sync_state (space, mailbox_id, phase, window_days)"
        " VALUES ('personal', $1, 'full', 3651)",
    ],
)
async def test_a_sync_state_that_makes_no_sense_does_not_fit_the_table(
    worker: asyncpg.Connection, sql: str
) -> None:
    assert await _refused(worker, sql, _box()) == CHECK


# The state of a sync


async def test_a_mailbox_never_synced_starts_with_a_full_sync(store: MailStore) -> None:
    assert await store.load_state() == SyncState()


@pytest.mark.parametrize(
    "state",
    [
        SyncState(phase=SyncPhase.FULL, cursor="5000", page="50", full_started_at=NOW),
        SyncState(phase=SyncPhase.INCREMENTAL, cursor="5100"),
        SyncState(phase=SyncPhase.INCREMENTAL, cursor="5100", page="next"),
        SyncState(phase=SyncPhase.INCREMENTAL, cursor="5100", window_days=240),
        SyncState(),
    ],
)
async def test_a_state_is_read_back_as_it_was_stored(store: MailStore, state: SyncState) -> None:
    await store.save_state(SyncState(phase=SyncPhase.FULL, cursor="1", page="old"))
    await store.save_state(state)
    assert await store.load_state() == state


async def test_a_state_stored_before_the_window_was_a_setting_says_thirty_days(
    worker: asyncpg.Connection, engine: AsyncEngine, store: MailStore, box: str
) -> None:
    """Every mailbox copied before this was copied from 30 days back. A row written
    without the column carries that, so raising the window copies it again, once."""
    await worker.execute(
        "INSERT INTO mail_sync_state (space, mailbox_id, phase, cursor)"
        " VALUES ('personal', $1, 'incremental', '5100')",
        box,
    )
    assert await store.load_state() == SyncState(phase=SyncPhase.INCREMENTAL, cursor="5100")
    assert (await store.load_state()).window_days == 30
    await store.save_state(SyncState(phase=SyncPhase.INCREMENTAL, cursor="5100", window_days=240))
    async with engine.connect() as conn:
        assert (await sync_summaries(conn, OWN))[box].window_days == 240


async def test_how_a_run_ended_and_where_the_sync_stands_are_kept_apart(
    engine: AsyncEngine, store: MailStore, box: str
) -> None:
    """Noting a run does not move the sync, and moving the sync does not forget the run."""
    await store.record_run(outcome="not_authorised", ok=False)
    assert await store.load_state() == SyncState()
    async with engine.connect() as conn:
        first = (await sync_summaries(conn, OWN))[box]
    assert (first.phase, first.last_outcome, first.last_ok_at) == (
        SyncPhase.FULL,
        "not_authorised",
        None,
    )
    assert first.last_run_at is not None

    position = SyncState(phase=SyncPhase.INCREMENTAL, cursor="5100")
    await store.save_state(position)
    await store.record_run(outcome="ok", ok=True)
    await store.record_run(outcome="unavailable", ok=False, detail="accessNotConfigured")
    assert await store.load_state() == position
    async with engine.connect() as conn:
        last = (await sync_summaries(conn, OWN))[box]
    assert (last.phase, last.last_outcome, last.last_detail) == (
        SyncPhase.INCREMENTAL,
        "unavailable",
        "accessNotConfigured",
    )
    # The last good run is remembered through the failed one after it.
    assert last.last_ok_at is not None
    assert last.last_run_at is not None
    assert last.last_ok_at <= last.last_run_at
    await store.save_state(SyncState())
    await store.record_run(outcome="ok", ok=True)
    async with engine.connect() as conn:
        assert (await sync_summaries(conn, OWN))[box].last_detail is None


# Messages


async def test_a_message_is_stored_once_and_refreshed_after(
    worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    first = message("m1", labels=("INBOX", "UNREAD"))
    await store.put(first, now=NOW)
    await store.put(first, now=NOW)
    (row,) = (await _rows(worker, box)).values()
    assert (row["sender"], row["subject"], row["snippet"]) == (
        first.sender,
        first.subject,
        first.snippet,
    )
    assert (row["recipients"], row["labels"]) == (list(first.recipients), ["INBOX", "UNREAD"])
    assert (row["thread_id"], row["message_id"]) == (first.thread_id, first.message_id)
    assert (row["in_inbox"], row["in_sent"], row["unread"], row["size_bytes"]) == (
        True,
        False,
        True,
        2048,
    )
    assert (row["received_at"], row["seen_at"], row["gone_at"]) == (first.received_at, NOW, None)
    first_seen = row["first_seen_at"]

    later = NOW + timedelta(minutes=5)
    read = first.model_copy(update={"unread": False, "in_inbox": False, "labels": ("AF/Done",)})
    await store.put(read, now=later)
    (row,) = (await _rows(worker, box)).values()
    assert (row["unread"], row["in_inbox"], row["labels"]) == (False, False, ["AF/Done"])
    assert (row["seen_at"], row["first_seen_at"]) == (later, first_seen)


async def test_the_same_id_in_two_mailboxes_is_two_messages(
    engine: AsyncEngine, worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    other_box = _box()
    other = MailStore(engine, OWN, other_box)
    await store.put(message("m1"), now=NOW)
    await other.put(message("m1", inbox=False, sent=True), now=NOW)
    assert await store.known(["m1", "m2"]) == {"m1"}
    assert await other.mark_gone(["m1"], now=NOW) == 1
    assert await _present(worker, box) == {"m1"}
    assert await _present(worker, other_box) == set()
    async with engine.connect() as conn:
        counts = await message_counts(conn, OWN)
    assert counts[box] == 1
    assert other_box not in counts


async def test_what_was_seen_is_told_apart_by_time(store: MailStore) -> None:
    await store.put(message("old"), now=NOW - timedelta(minutes=1))
    await store.put(message("new"), now=NOW)
    assert await store.seen_since(["old", "new", "never"], NOW) == {"new"}
    assert await store.seen_since([], NOW) == set()
    assert await store.known([]) == set()


async def test_gone_is_marked_once_and_a_message_found_again_is_present(
    worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    await store.put(message("m1"), now=NOW)
    await store.put(message("m2"), now=NOW)
    later = NOW + timedelta(minutes=5)
    assert await store.mark_gone(["m1", "never"], now=later) == 1
    assert await store.mark_gone(["m1"], now=later + timedelta(minutes=5)) == 0
    assert await store.mark_gone([], now=later) == 0
    rows = await _rows(worker, box)
    assert (rows["m1"]["gone_at"], rows["m2"]["gone_at"]) == (later, None)
    await store.put(message("m1"), now=later + timedelta(minutes=10))
    assert await _present(worker, box) == {"m1", "m2"}


async def test_only_what_a_full_sync_did_not_see_inside_its_window_is_marked(
    worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    started = NOW
    await store.put(message("seen", days_old=2), now=started)
    await store.put(message("unseen", days_old=2), now=started - timedelta(days=1))
    await store.put(message("too_old", days_old=40), now=started - timedelta(days=1))
    marked = await store.mark_unseen_gone(
        received_since=started - timedelta(days=30), seen_before=started, now=started
    )
    assert marked == 1
    assert await _present(worker, box) == {"seen", "too_old"}


async def test_without_a_window_everything_a_pass_did_not_see_is_marked(
    worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    """A mailbox without a record of changes: a message outside the window is never looked
    at again, so it leaves the copy with the rest."""
    started = NOW
    await store.put(message("seen", days_old=2), now=started)
    await store.put(message("unseen", days_old=2), now=started - timedelta(days=1))
    await store.put(message("too_old", days_old=40), now=started - timedelta(days=1))
    marked = await store.mark_unseen_gone(received_since=None, seen_before=started, now=started)
    assert marked == 2
    assert await _present(worker, box) == {"seen"}


async def test_what_the_provider_found_out_about_a_sender_is_kept_with_the_message(
    worker: asyncpg.Connection, engine: AsyncEngine, store: MailStore, box: str
) -> None:
    def checked(provider_id: str, check: SenderCheck | None) -> MessageMeta:
        return message(provider_id).model_copy(update={"sender_check": check})

    for provider_id, check in (
        ("passed", SenderCheck.PASSED),
        ("failed", SenderCheck.FAILED),
        ("failed too", SenderCheck.FAILED),
        ("silent", SenderCheck.SILENT),
        ("unread", None),
        ("left", SenderCheck.FAILED),
    ):
        await store.put(checked(provider_id, check), now=NOW)
    await store.mark_gone(["left"], now=NOW)
    elsewhere = _box()
    await MailStore(engine, OWN, elsewhere).put(checked("elsewhere", SenderCheck.FAILED), now=NOW)
    async with engine.connect() as conn:
        read = {
            pid: await get_message(conn, OWN, box, pid)
            for pid in ("passed", "failed", "silent", "unread")
        }
        listed = await find_messages(conn, OWN, box, MessageFilter(), limit=10)
        counts = await sender_check_counts(conn, OWN)
    assert {pid: found and found.sender_check for pid, found in read.items()} == {
        "passed": SenderCheck.PASSED,
        "failed": SenderCheck.FAILED,
        "silent": SenderCheck.SILENT,
        "unread": None,
    }
    assert {found.provider_id: found.sender_check for found in listed} == {
        "passed": SenderCheck.PASSED,
        "failed": SenderCheck.FAILED,
        "failed too": SenderCheck.FAILED,
        "silent": SenderCheck.SILENT,
        "unread": None,
    }
    # Counted for each mailbox: what is kept and not gone, and carries a verdict.
    assert counts[box] == {"passed": 1, "failed": 2, "silent": 1}
    assert counts[elsewhere] == {"failed": 1}
    # A later reading of the message replaces the word, also by none.
    await store.put(checked("failed", None), now=NOW)
    assert (await _rows(worker, box))["failed"]["sender_check"] is None


async def test_an_unchanged_message_is_one_that_is_stored_present_and_in_the_same_state(
    worker: asyncpg.Connection, engine: AsyncEngine, store: MailStore, box: str
) -> None:
    def stamped(provider_id: str, stamp: str | None) -> MessageMeta:
        return message(provider_id).model_copy(update={"stamp": stamp})

    for provider_id, stamp in (("same", "s1"), ("differs", "s1"), ("gone", "s1"), ("none", None)):
        await store.put(stamped(provider_id, stamp), now=NOW)
    await store.mark_gone(["gone"], now=NOW)
    # The same ID in another mailbox is another message.
    other = MailStore(engine, OWN, _box())
    await other.put(stamped("elsewhere", "s1"), now=NOW)

    later = NOW + timedelta(minutes=5)
    asked = {
        "same": "s1",
        "differs": "s2",
        "gone": "s1",
        "none": "",
        "elsewhere": "s1",
        "new": "s1",
    }
    assert await store.unchanged(asked, now=later) == {"same"}
    # It counts as seen by the pass that asked, and nothing else about it was touched.
    rows = await _rows(worker, box)
    assert {pid: row["seen_at"] for pid, row in rows.items()} == {
        "same": later,
        "differs": NOW,
        "gone": NOW,
        "none": NOW,
    }
    assert rows["same"]["stamp"] == "s1"
    assert await store.seen_since(["same", "differs"], later) == {"same"}
    assert await store.unchanged({}, now=later) == set()


async def test_what_the_copy_holds_is_what_is_kept_and_not_gone(
    engine: AsyncEngine, store: MailStore
) -> None:
    for name in ("kept", "also_kept", "left"):
        await store.put(message(name), now=NOW)
    await store.mark_gone(["left"], now=NOW)
    # Another mailbox's messages are not this one's.
    await MailStore(engine, OWN, _box()).put(message("elsewhere"), now=NOW)
    assert sorted(await store.present_ids()) == ["also_kept", "kept"]
    assert await MailStore(engine, OWN, _box()).present_ids() == []


# Finding messages in the copy, for the mail tools


def _letter(name: str, **changes: object) -> MessageMeta:
    return message(name).model_copy(update=changes)


async def _found(engine: AsyncEngine, box: str, limit: int = 10, **wanted: object) -> list[str]:
    async with engine.connect() as conn:
        found = await find_messages(conn, OWN, box, MessageFilter(**wanted), limit=limit)  # pyright: ignore[reportArgumentType]
    return [m.provider_id for m in found]


@pytest.fixture
async def letters(engine: AsyncEngine, store: MailStore, box: str) -> str:
    """A small mailbox to look through. Returns its ID."""
    mail = [
        _letter(
            "invoice",
            subject="Invoice 100% due",
            sender="Billing <billing@shop.example>",
            snippet="Please pay by Friday.",
            received_at=NOW - timedelta(days=1),
            labels=("INBOX", "Label_7"),
        ),
        _letter(
            "lunch",
            subject="Lunch on FRIDAY?",
            snippet="Are you free",
            received_at=NOW - timedelta(days=2),
            unread=False,
        ),
        _letter(
            "reply",
            subject="Re: Lunch",
            sender="Alex Example <alex.example@example.com>",
            recipients=("Sam Sender <sam@example.com>", "kim_lee@example.org"),
            snippet="",
            received_at=NOW - timedelta(days=3),
            in_inbox=False,
            in_sent=True,
            unread=False,
            labels=("SENT",),
        ),
        _letter("left", subject="Invoice that was deleted", received_at=NOW - timedelta(days=4)),
    ]
    for one in mail:
        await store.put(one, now=NOW)
    await store.mark_gone(["left"], now=NOW)
    # Another mailbox of the space holds an invoice too.
    await MailStore(engine, OWN, _box()).put(_letter("elsewhere", subject="Invoice"), now=NOW)
    return box


async def test_the_newest_come_first_and_a_message_that_is_gone_is_not_found(
    engine: AsyncEngine, letters: str
) -> None:
    assert await _found(engine, letters) == ["invoice", "lunch", "reply"]
    assert await _found(engine, letters, limit=2) == ["invoice", "lunch"]
    assert await _found(engine, _box()) == []


async def test_every_word_must_be_found_somewhere_and_case_does_not_count(
    engine: AsyncEngine, letters: str
) -> None:
    assert await _found(engine, letters, words=("friday",)) == ["invoice", "lunch"]
    # One word in the subject, the other in the preview.
    assert await _found(engine, letters, words=("INVOICE", "pay")) == ["invoice"]
    assert await _found(engine, letters, words=("invoice", "lunch")) == []
    # In the sender, and among the recipients.
    assert await _found(engine, letters, words=("billing",)) == ["invoice"]
    assert await _found(engine, letters, words=("kim_lee",)) == ["reply"]
    # Another mailbox's message and a deleted one are not found by their words either.
    assert await _found(engine, letters, words=("deleted",)) == []


async def test_a_word_is_text_to_look_for_and_not_a_pattern(
    engine: AsyncEngine, letters: str
) -> None:
    assert await _found(engine, letters, words=("100%",)) == ["invoice"]
    assert await _found(engine, letters, words=("%",)) == ["invoice"]
    # An underscore stands for itself, not for any character.
    assert await _found(engine, letters, words=("kim_lee",)) == ["reply"]
    assert await _found(engine, letters, words=("kim.lee",)) == []
    assert await _found(engine, letters, words=("l_nch",)) == []
    assert await _found(engine, letters, sender="%") == []
    assert await _found(engine, letters, words=("' OR 1=1 --",)) == []


async def test_messages_are_found_by_what_is_known_about_them(
    engine: AsyncEngine, letters: str
) -> None:
    assert await _found(engine, letters, sender="shop.example") == ["invoice"]
    assert await _found(engine, letters, unread=True) == ["invoice"]
    assert await _found(engine, letters, unread=False) == ["lunch", "reply"]
    assert await _found(engine, letters, in_inbox=True) == ["invoice", "lunch"]
    assert await _found(engine, letters, in_sent=True) == ["reply"]
    assert await _found(engine, letters, label="Label_7") == ["invoice"]
    assert await _found(engine, letters, label="Label") == []
    after = NOW - timedelta(days=2, hours=1)
    assert await _found(engine, letters, received_after=after) == ["invoice", "lunch"]
    assert await _found(engine, letters, received_before=after) == ["reply"]
    # The moments themselves are left out on both sides.
    exactly = NOW - timedelta(days=2)
    assert await _found(engine, letters, received_after=exactly) == ["invoice"]
    assert await _found(engine, letters, received_before=exactly) == ["reply"]
    assert await _found(engine, letters, unread=False, in_inbox=True, words=("free",)) == ["lunch"]


async def test_two_messages_of_the_same_moment_keep_their_order(
    engine: AsyncEngine, store: MailStore, box: str
) -> None:
    for name in ("b", "c", "a"):
        await store.put(message(name), now=NOW)
    assert await _found(engine, box) == ["a", "b", "c"]
    assert await _found(engine, box, limit=2) == ["a", "b"]


async def test_one_message_of_the_copy_is_read_as_it_is_stored(
    engine: AsyncEngine, letters: str
) -> None:
    async with engine.connect() as conn:
        reply = await get_message(conn, OWN, letters, "reply")
        assert reply is not None
        assert (reply.subject, reply.in_sent, reply.unread) == ("Re: Lunch", True, False)
        assert reply.recipients == ("Sam Sender <sam@example.com>", "kim_lee@example.org")
        assert reply.received_at == NOW - timedelta(days=3)
        # Gone, never there, or in another mailbox: none.
        assert await get_message(conn, OWN, letters, "left") is None
        assert await get_message(conn, OWN, letters, "nothing") is None
        assert await get_message(conn, OWN, letters, "elsewhere") is None
        assert await get_message(conn, OWN, _box(), "reply") is None


async def test_the_labels_in_use_are_those_of_the_messages_that_are_there(
    engine: AsyncEngine, store: MailStore, letters: str
) -> None:
    await store.put(_letter("left_too", labels=("Label_9",)), now=NOW)
    await store.mark_gone(["left_too"], now=NOW)
    async with engine.connect() as conn:
        assert await labels_in_use(conn, OWN, letters) == ["INBOX", "Label_7", "SENT"]
        assert await labels_in_use(conn, OWN, _box()) == []


async def test_the_other_spaces_worker_finds_nothing_of_this_copy(
    database: Database, letters: str
) -> None:
    other = create_engine(database.space_url(OTHER))
    try:
        async with other.connect() as conn:
            # Asked for its own space, and for this one: row-level security answers both.
            for space in (OTHER, OWN):
                assert await find_messages(conn, space, letters, MessageFilter(), limit=10) == []
                assert await get_message(conn, space, letters, "invoice") is None
                assert await labels_in_use(conn, space, letters) == []
    finally:
        await other.dispose()


# The sync, writing through the real store


async def test_a_first_sync_and_what_follows_it_are_kept_in_the_database(
    worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    mailbox = FakeMailbox()
    for n in range(5):
        mailbox.deliver(message(f"m{n}", days_old=n + 1))
    mailbox.deliver(message("sent", inbox=False, sent=True))
    mailbox.deliver(message("draft", inbox=False))
    mailbox.deliver(message("ancient", days_old=45))
    report = await run(mailbox, store)
    assert (report.fetched, report.stored, report.more) == (6, 6, False)
    assert await _present(worker, box) == {"m0", "m1", "m2", "m3", "m4", "sent"}
    assert (await store.load_state()).phase is SyncPhase.INCREMENTAL

    mailbox.deliver(message("new", days_old=0))
    mailbox.change("m0", unread=False)
    mailbox.change("m1", in_inbox=False)
    mailbox.delete("m2")
    report = await run(mailbox, store, minutes=5)
    assert (report.fetched, report.gone) == (3, 1)
    rows = await _rows(worker, box)
    assert rows["m0"]["unread"] is False
    # Archived: still on record, with where it is now.
    assert (rows["m1"]["in_inbox"], rows["m1"]["gone_at"]) == (False, None)
    assert rows["m2"]["gone_at"] == NOW + timedelta(minutes=5)
    assert "new" in rows
    assert "draft" not in rows
    assert "ancient" not in rows

    # Nothing new: one request for the changes, and not a row is touched.
    fetched = len(mailbox.fetched)
    before = await _rows(worker, box)
    await run(mailbox, store, minutes=10)
    assert len(mailbox.fetched) == fetched
    assert await _rows(worker, box) == before


async def test_passes_over_a_mailbox_without_a_record_of_changes_are_kept_in_the_database(
    worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    mailbox = FakeMailbox(follows_changes=False, ids_last=False)
    for n in range(5):
        mailbox.deliver(message(f"m{n}", days_old=n + 1))
    report = await run(mailbox, store)
    assert (report.fetched, report.stored, report.more) == (5, 5, False)
    state = await store.load_state()
    assert (state.phase, state.cursor) == (SyncPhase.INCREMENTAL, "names-1")
    assert {row["stamp"] for row in (await _rows(worker, box)).values()} == {"110"}

    # Nothing changed: nothing is fetched, and every row counts as seen by this pass.
    fetched = len(mailbox.fetched)
    quiet = await run(mailbox, store, minutes=5)
    assert (quiet.fetched, quiet.gone, len(mailbox.fetched)) == (0, 0, fetched)
    rows = await _rows(worker, box)
    assert {row["seen_at"] for row in rows.values()} == {NOW + timedelta(minutes=5)}

    mailbox.change("m0", unread=False)
    mailbox.delete("m1")
    mailbox.deliver(message("new", days_old=0.1))
    third = await run(mailbox, store, minutes=10)
    assert (third.fetched, third.stored, third.gone) == (2, 2, 1)
    rows = await _rows(worker, box)
    assert (rows["m0"]["unread"], rows["m0"]["stamp"]) == (False, "010")
    assert rows["m1"]["gone_at"] == NOW + timedelta(minutes=10)
    assert await _present(worker, box) == {"m0", "m2", "m3", "m4", "new"}

    # The provider numbers its messages anew: all of them are copied again.
    mailbox.rename_all()
    renamed = await run(mailbox, store, minutes=15)
    assert renamed.resynced is True
    assert await _present(worker, box) == {"m0*", "m2*", "m3*", "m4*", "new*"}
    assert (await store.load_state()).cursor == "names-2"


async def test_a_sync_cut_off_by_its_limit_or_by_an_error_continues_from_the_database(
    worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    mailbox = FakeMailbox()
    for n in range(7):
        mailbox.deliver(message(f"m{n}", days_old=1 + n / 10))
    first = await run(mailbox, store, max_fetches=3)
    assert first.more
    state = await store.load_state()
    assert (state.phase, state.full_started_at) == (SyncPhase.FULL, NOW)
    assert state.page is not None
    assert state.cursor is not None
    assert len(await _present(worker, box)) == 4

    # The provider says to slow down in the middle of the next page.
    mailbox.fail_at_fetch = len(mailbox.fetched) + 2
    mailbox.failure = MailRateLimitedError("userRateLimitExceeded")
    with pytest.raises(MailRateLimitedError):
        await run(mailbox, store, minutes=5)
    assert len(await _present(worker, box)) == 5
    assert await store.load_state() == state

    done = await run(mailbox, store, minutes=10)
    assert not done.more
    assert len(await _present(worker, box)) == 7
    # Each message was fetched once. Only the refused fetch was made a second time.
    assert sorted(mailbox.fetched) == sorted(f"m{n}" for n in range(7))
    assert (await store.load_state()).phase is SyncPhase.INCREMENTAL


async def test_a_resync_marks_what_left_the_mailbox_and_keeps_the_rest(
    worker: asyncpg.Connection, store: MailStore, box: str
) -> None:
    """The provider has forgotten the changes since the cursor (Gmail: an expired
    `historyId`). Everything in the window is looked at again. What is still there stays,
    what is not is marked as gone, and what lies outside the window is left alone."""
    mailbox = FakeMailbox()
    for name, days in (("stays", 1), ("archived", 2), ("deleted", 3), ("leaves_window", 29.9)):
        mailbox.deliver(message(name, days_old=days))
    await run(mailbox, store)
    assert len(await _present(worker, box)) == 4

    mailbox.change("stays", unread=False)
    mailbox.change("archived", in_inbox=False)
    mailbox.delete("deleted")
    mailbox.deliver(message("arrived", days_old=0))
    mailbox.forget_history()
    mailbox.deliver(message("after", days_old=0))
    report = await run(mailbox, store, minutes=60 * 24)
    assert report.resynced
    assert not report.more
    rows = await _rows(worker, box)
    assert await _present(worker, box) == {"stays", "arrived", "after", "leaves_window"}
    assert rows["stays"]["unread"] is False
    assert rows["archived"]["gone_at"] is not None
    assert rows["deleted"]["gone_at"] is not None
    assert (await store.load_state()).phase is SyncPhase.INCREMENTAL


# Credentials the provider refuses


async def test_a_refusal_of_a_credential_kept_outside_the_database_is_noted_once(
    worker: asyncpg.Connection, engine: AsyncEngine, store: MailStore, box: str
) -> None:
    """An iCloud password is not in the database, so its refusal is noted with the sync."""
    assert await store.is_refused() is False
    async with engine.begin() as conn:
        # A mailbox never synced can be refused: the first login is where it shows.
        assert await mark_refused(conn, OWN, box) is True
    first = await worker.fetchval(
        "SELECT refused_at FROM mail_sync_state WHERE mailbox_id = $1", box
    )
    async with engine.begin() as conn:
        assert await mark_refused(conn, OWN, box) is False
    again = await worker.fetchval(
        "SELECT refused_at FROM mail_sync_state WHERE mailbox_id = $1", box
    )
    assert first is not None
    assert again == first
    assert await store.is_refused() is True
    async with engine.connect() as conn:
        assert (await sync_summaries(conn, OWN))[box].refused is True
        assert await is_refused(conn, OTHER, box) is False

    # How a run ended and where the sync stands do not take the refusal away.
    await store.record_run(outcome="credential_refused", ok=False)
    await store.save_state(SyncState(phase=SyncPhase.INCREMENTAL, cursor="names-1"))
    assert await store.is_refused() is True
    async with engine.begin() as conn:
        assert await clear_refusal(conn, OWN, box) is True
        assert await clear_refusal(conn, OWN, box) is False
        assert await clear_refusal(conn, OWN, _box()) is False
    assert await store.is_refused() is False
    # And the sync stands where it stood.
    assert (await store.load_state()).cursor == "names-1"
    async with engine.connect() as conn:
        assert (await sync_summaries(conn, OWN))[box].refused is False


async def test_a_refused_credential_is_marked_once(engine: AsyncEngine, box: str) -> None:
    async with engine.begin() as conn:
        await seeds_credential(conn, box)
        stored = await get_credential(conn, OWN, box)
        assert stored is not None
        assert stored.refused_at is None
        assert await refuse_credential(conn, OWN, stored) is True
        assert await refuse_credential(conn, OWN, stored) is False
        marked = await get_credential(conn, OWN, box)
        assert marked is not None
        assert marked.refused_at is not None
        assert (await credential_states(conn, OWN))[box] is True


async def test_a_refusal_of_the_token_before_does_not_mark_the_new_one(
    engine: AsyncEngine, box: str
) -> None:
    """Google refuses the old token while the owner is authorising the mailbox again. The
    refusal arrives after the new token was stored, and must not be held against it."""
    async with engine.begin() as conn:
        await seeds_credential(conn, box)
        old = await get_credential(conn, OWN, box)
    assert old is not None
    async with engine.begin() as conn:
        await seeds_credential(conn, box)
    async with engine.begin() as conn:
        assert await refuse_credential(conn, OWN, old) is False
        new = await get_credential(conn, OWN, box)
        assert new is not None
        assert new.refused_at is None
        assert (await credential_states(conn, OWN))[box] is False


async def seeds_credential(conn: AsyncConnection, box: str) -> None:
    """Store a credential the way an authorisation does, replacing the one before."""
    version, wrapped, nonce, ciphertext = seeds.envelope_values()
    await store_credential(
        conn,
        space=OWN,
        mailbox_id=box,
        kind=GOOGLE_REFRESH_TOKEN,
        scopes=frozenset({"scope"}),
        envelope=Envelope(
            key_version=version, wrapped_key=wrapped, nonce=nonce, ciphertext=ciphertext
        ),
    )


# What an error says


async def test_a_database_error_never_quotes_the_message_it_was_storing(
    engine: AsyncEngine, box: str
) -> None:
    """The text of an error ends up in logs and in what Temporal keeps of a failure. An
    engine of this project leaves the values of the statement out of it."""
    private = "A private subject line out of a mailbox"
    statement = text(
        "INSERT INTO mail_messages (space, mailbox_id, provider_id, sender, recipients,"
        " subject, snippet, received_at, labels, in_inbox, in_sent, unread, size_bytes,"
        " seen_at) VALUES ('personal', :box, 'm1', :sender, '{}', :subject, '', now(), '{}',"
        " true, false, false, -1, now())"
    )
    with pytest.raises(DBAPIError) as refused:
        async with engine.begin() as conn:
            await conn.execute(
                statement, {"box": box, "sender": "sam@example.com", "subject": private}
            )
    said = str(refused.value)
    assert "size_not_negative" in said
    for value in (private, "sam@example.com", box):
        assert value not in said, value


async def test_nobody_who_builds_an_engine_can_ask_for_the_values_back(
    database: Database,
) -> None:
    loud = create_engine(database.space_url(OWN), hide_parameters=False)
    try:
        assert loud.sync_engine.hide_parameters is True
    finally:
        await loud.dispose()
