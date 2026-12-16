"""The record of the job applications tracker (SPEC 5.4, PLAN M6): what the database
itself guarantees about it, with the worker's real role."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from core.jobs.reading import JobEvent, Reading
from core.jobs.track import company_key
from db.engine import create_engine
from db.jobs import (
    add_application,
    awaited,
    claim_mail,
    fail_reading,
    join_applications,
    known_applications,
    lock_linking,
    not_yet_scanned,
    note_scanned,
    read_since,
    scanned_until,
    store_reading,
    thread_application,
    to_read,
    touch_application,
    tracked,
    waiting_count,
)
from db.mail import get_message
from tests.db import seeds
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED, FOREIGN = "23514", "42501", "23503"
READING = Reading(
    is_job_related=True,
    event=JobEvent.APPLICATION_CONFIRMATION,
    company="Acme Ltd",
    role="Engineer",
    link="https://jobs.acme.example/1",
    confidence=0.9,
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
    return f"box_{uuid.uuid4().hex[:12]}"


async def _refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


async def _found(worker: asyncpg.Connection, engine: AsyncEngine, box: str, *names: str) -> None:
    """Messages of the copy, looked at and noted as candidates."""
    for name in names:
        await seeds.mail_message(worker, OWN, box, name)
    async with engine.begin() as conn:
        page = await not_yet_scanned(conn, OWN, box, after=None, since=None, limit=100)
        last, seen = page[-1]
        await note_scanned(conn, OWN, box, (seen, last.provider_id), [m for m, _ in page])


async def _read(engine: AsyncEngine, box: str, name: str, **how: Any) -> uuid.UUID:
    task = uuid.uuid4()
    async with engine.begin() as conn:
        assert await claim_mail(conn, OWN, box, name, task, cv_file=None)
        assert await store_reading(
            conn,
            OWN,
            box,
            name,
            task,
            READING,
            **({"application_id": None, "needs_review": False} | how),
        )
    return task


async def test_the_copy_is_looked_through_in_the_order_it_was_seen_and_once(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    for name in ("a", "b", "c"):
        await seeds.mail_message(worker, OWN, box, name)
    await worker.execute(
        "UPDATE mail_messages SET gone_at = now() WHERE mailbox_id = $1 AND provider_id = 'b'", box
    )
    await worker.execute(
        "UPDATE mail_messages SET received_at = now() - interval '60 days'"
        " WHERE mailbox_id = $1 AND provider_id = 'c'",
        box,
    )
    async with engine.begin() as conn:
        assert await scanned_until(conn, OWN, box) is None
        every = await not_yet_scanned(conn, OWN, box, after=None, since=None, limit=10)
        assert [m.provider_id for m, _ in every] == ["a", "c"]
        recent = datetime.now(UTC) - timedelta(days=30)
        assert [
            m.provider_id
            for m, _ in await not_yet_scanned(conn, OWN, box, after=None, since=recent, limit=10)
        ] == ["a"]
        assert len(await not_yet_scanned(conn, OWN, box, after=None, since=None, limit=1)) == 1
        first, seen = every[0]
        assert await note_scanned(conn, OWN, box, (seen, first.provider_id), [first]) == 1
        # Noted once, however often it is looked at.
        assert await note_scanned(conn, OWN, box, (seen, first.provider_id), [first]) == 0
        assert await scanned_until(conn, OWN, box) == (seen, "a")
        rest = await not_yet_scanned(conn, OWN, box, after=(seen, "a"), since=None, limit=10)
        assert [m.provider_id for m, _ in rest] == ["c"]
        assert await scanned_until(conn, OWN, f"{box}_x") is None
    row = await worker.fetchrow("SELECT * FROM job_mail WHERE mailbox_id = $1", box)
    assert row is not None
    assert (row["state"], row["attempts"], row["sent_by_owner"], row["task_id"]) == (
        "waiting",
        0,
        False,
        None,
    )


async def test_a_message_is_claimed_read_once_and_tried_again_only_later(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _found(worker, engine, box, "m1", "m2", "gone")
    await worker.execute(
        "UPDATE mail_messages SET gone_at = now() WHERE mailbox_id = $1 AND provider_id = 'gone'",
        box,
    )
    now = datetime.now(UTC)
    soon, past = now + timedelta(hours=1), now - timedelta(hours=1)

    async def line(again_before: datetime = past, limit: int = 10) -> list[str]:
        async with engine.connect() as conn:
            return await to_read(
                conn, OWN, box, again_before=again_before, max_attempts=3, limit=limit
            )

    # Only what the copy still holds, the oldest first.
    assert sorted(await line()) == ["m1", "m2"]
    assert len(await line(limit=1)) == 1
    task, late = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as conn:
        assert await waiting_count(conn, OWN) >= 3
        assert await claim_mail(conn, OWN, box, "m1", task, cv_file="Alex_CV.pdf")
        assert await awaited(conn, OWN, box, "m1", task) == (None, False)
        assert await awaited(conn, OWN, box, "m1", late) is None
        assert await read_since(conn, OWN, box, past) == 1
        assert await read_since(conn, OWN, box, soon) == 0
    assert await line() == ["m2"]
    # A claim that never came back is taken over once it is old.
    assert sorted(await line(soon)) == ["m1", "m2"]
    async with engine.begin() as conn:
        assert not await fail_reading(conn, OWN, box, "m1", late, reason="x", counted=True)
        assert await fail_reading(conn, OWN, box, "m1", task, reason="llm_down", counted=False)
    row = await worker.fetchrow(
        "SELECT * FROM job_mail WHERE mailbox_id = $1 AND provider_id = 'm1'", box
    )
    assert row is not None
    assert (row["state"], row["attempts"], row["reason"], row["cv_file"]) == (
        "failed",
        0,
        "llm_down",
        "Alex_CV.pdf",
    )
    for tries in (1, 2, 3):
        again = uuid.uuid4()
        async with engine.begin() as conn:
            assert await claim_mail(conn, OWN, box, "m1", again, cv_file=None)
            assert await fail_reading(
                conn, OWN, box, "m1", again, reason="invalid_output", counted=True
            )
        assert ("m1" in await line(soon)) is (tries < 3)
    # Read, it is final.
    task = await _read(engine, box, "m2")
    async with engine.begin() as conn:
        assert not await claim_mail(conn, OWN, box, "m2", uuid.uuid4(), cv_file=None)
        assert not await store_reading(
            conn, OWN, box, "m2", task, READING, application_id=None, needs_review=True
        )
    assert "m2" not in await line(soon)


async def test_applications_are_found_by_company_and_by_thread_and_shown_with_their_mail(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    for name in ("m1", "m2", "m3", "m4"):
        await seeds.mail_message(worker, OWN, box, name)
    await worker.execute(
        "UPDATE mail_messages SET subject = 'We got it', thread_id = 't1'"
        " WHERE mailbox_id = $1 AND provider_id = 'm1'",
        box,
    )
    await worker.execute(
        "UPDATE mail_messages SET thread_id = 't1' WHERE mailbox_id = $1 AND provider_id = 'm2'",
        box,
    )
    await _found(worker, engine, box)
    company = f"Acme {uuid.uuid4().hex[:8]} Ltd"
    first, second = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as conn:
        await lock_linking(conn, OWN)
        assert [
            one for one in await known_applications(conn, OWN) if one.id in (first, second)
        ] == []
        for application_id, role in ((first, ""), (second, "data engineer")):
            await add_application(
                conn, OWN, application_id, company=company, role=role.title(), needs_review=False
            )
        # The keys are worked out when the record is read, and the company's legal form
        # and the case of the role make no difference to them.
        on_record = {
            one.id: (one.company_key, one.role_key)
            for one in await known_applications(conn, OWN)
            if one.id in (first, second)
        }
        folded = company_key(company)
        assert on_record == {first: (folded, ""), second: (folded, "data engineer")}
        # A role named later is taken by an application that had none, and only by it.
        await touch_application(conn, OWN, first, role="Engineer", needs_review=False)
        await touch_application(conn, OWN, second, role="Other", needs_review=True)
        await touch_application(conn, OWN, second, role="", needs_review=False)
    kept = await worker.fetch(
        "SELECT role, needs_review FROM job_applications WHERE company = $1"
        " ORDER BY created_at, id",
        company,
    )
    assert sorted(tuple(row) for row in kept) == [
        ("Data Engineer", True),
        ("Engineer", False),
    ]
    await _read(engine, box, "m1", application_id=first)
    async with engine.begin() as conn:
        assert await thread_application(conn, OWN, box, "t1") == first
        assert await thread_application(conn, OWN, box, "t9") is None
        assert await thread_application(conn, OWN, box, None) is None
        assert await thread_application(conn, OWN, f"{box}_x", "t1") is None
    await _read(engine, box, "m2", application_id=first, needs_review=True)
    await _read(engine, box, "m3")
    task = uuid.uuid4()
    not_job = READING.model_copy(update={"is_job_related": False, "event": JobEvent.OTHER})
    async with engine.begin() as conn:
        await claim_mail(conn, OWN, box, "m4", task, cv_file=None)
        await store_reading(
            conn, OWN, box, "m4", task, not_job, application_id=None, needs_review=False
        )
        found, loose = await tracked(conn, OWN)
        assert await get_message(conn, OWN, box, "m1") is not None
    mine = [a for a in found if a.id in (first, second)]
    # An application with no message about a job is not shown.
    assert [a.id for a in mine] == [first]
    assert [(m.provider_id, m.needs_review) for m in mine[0].messages] == [
        ("m1", False),
        ("m2", True),
    ]
    message = mine[0].messages[0]
    assert (message.subject, message.company, message.link, message.event) == (
        "We got it",
        "Acme Ltd",
        "https://jobs.acme.example/1",
        JobEvent.APPLICATION_CONFIRMATION,
    )
    # Job mail that belongs to no application is kept apart, and other mail nowhere.
    assert [m.provider_id for m in loose if m.mailbox_id == box] == ["m3"]


async def test_the_record_is_read_in_the_order_the_applications_were_made(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    """Which application a join keeps is the one made first, so the order the record is
    read in has to be the order they were made and not the order of their ids."""
    company = f"Initech {uuid.uuid4().hex[:8]}"
    # The one made second has the smaller id, which is what an id order would put first.
    later, earlier = uuid.UUID(int=1), uuid.UUID(int=2)
    for application_id in (earlier, later):
        # One transaction each: the time an application was made is the time of its own.
        async with engine.begin() as conn:
            await add_application(
                conn, OWN, application_id, company=company, role="Engineer", needs_review=False
            )
    async with engine.connect() as conn:
        on_record = [
            one.id for one in await known_applications(conn, OWN) if one.id in (earlier, later)
        ]
    assert on_record == [earlier, later]


async def test_a_join_moves_the_mail_of_one_space_and_leaves_the_other_alone(
    database: Database, worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    """Both spaces can hold an application under the same id: the record is keyed by the
    space and the id together. A join in one space touches nothing in the other."""
    kept, joined = uuid.uuid4(), uuid.uuid4()
    await _found(worker, engine, box, "m1")
    other = await database.connect(OTHER.db_role)
    try:
        for application_id in (kept, joined):
            await other.execute(
                "INSERT INTO job_applications (space, id, company, role)"
                " VALUES ('synaption', $1, 'Initech', 'Engineer')",
                application_id,
            )
        # Its worker writes the row and links it itself: those are the only two things
        # it is allowed to do, and the second one is what a join would undo.
        await other.execute(
            "INSERT INTO job_mail (space, mailbox_id, provider_id, sent_by_owner, occurred_at)"
            " VALUES ('synaption', $1, 'm1', false, now())",
            box,
        )
        await other.execute(
            "UPDATE job_mail SET state = 'read', is_job = true, event = 'other', confidence = 1,"
            " application_id = $2 WHERE space = 'synaption' AND mailbox_id = $1",
            box,
            joined,
        )
        async with engine.begin() as conn:
            for application_id in (kept, joined):
                await add_application(
                    conn,
                    OWN,
                    application_id,
                    company="Initech",
                    role="Engineer",
                    needs_review=False,
                )
        await _read(engine, box, "m1", application_id=joined)
        async with engine.begin() as conn:
            assert await join_applications(conn, OWN, kept, [joined]) == 1
        stayed = await other.fetchval(
            "SELECT application_id FROM job_mail WHERE space = 'synaption' AND mailbox_id = $1",
            box,
        )
        assert stayed == joined
    finally:
        await other.close()


async def test_a_worker_sees_and_writes_only_its_own_spaces_tracker(
    database: Database, worker: asyncpg.Connection, box: str
) -> None:
    other = await database.connect(OTHER.db_role)
    try:
        application = uuid.uuid4()
        await other.execute(
            "INSERT INTO job_applications (space, id, company, role)"
            " VALUES ('synaption', $1, $2, 'B')",
            application,
            box,
        )
        await other.execute(
            "INSERT INTO job_mail (space, mailbox_id, provider_id, sent_by_owner, occurred_at)"
            " VALUES ('synaption', $1, 'm1', false, now())",
            box,
        )
        await other.execute(
            "INSERT INTO job_scan (space, mailbox_id, seen_until, last_id)"
            " VALUES ('synaption', $1, now(), 'm')",
            box,
        )
        for table, column in (
            ("job_applications", "company"),
            ("job_mail", "mailbox_id"),
            ("job_scan", "mailbox_id"),
        ):
            seen = await worker.fetchval(f"SELECT count(*) FROM {table} WHERE {column} = $1", box)
            assert seen == 0, table
        insert = (
            "INSERT INTO job_mail (space, mailbox_id, provider_id, sent_by_owner, occurred_at)"
            " VALUES ('synaption', $1, 'm2', false, now())"
        )
        assert await _refused(worker, insert, box) == DENIED
        # An application of the other space cannot be linked to.
        await worker.execute(
            "INSERT INTO job_mail (space, mailbox_id, provider_id, sent_by_owner, occurred_at)"
            " VALUES ('personal', $1, 'm1', false, now())",
            box,
        )
        link = (
            "UPDATE job_mail SET state = 'read', is_job = true, event = 'other', confidence = 1,"
            " application_id = $2 WHERE mailbox_id = $1"
        )
        assert await _refused(worker, link, box, application) == FOREIGN
    finally:
        await other.close()


async def test_a_worker_deletes_nothing_and_begins_a_row_as_waiting(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _found(worker, engine, box, "m1")
    for table, column in (("job_mail", "mailbox_id"), ("job_scan", "mailbox_id")):
        assert await _refused(worker, f"DELETE FROM {table} WHERE {column} = $1", box) == DENIED
    assert await _refused(worker, "DELETE FROM job_applications WHERE company = $1", box) == DENIED
    moved = "UPDATE job_mail SET provider_id = 'm9' WHERE mailbox_id = $1"
    assert await _refused(worker, moved, box) == DENIED
    insert = (
        "INSERT INTO job_mail (space, mailbox_id, provider_id, sent_by_owner, occurred_at, state)"
        " VALUES ('personal', $1, 'm2', false, now(), 'read')"
    )
    assert await _refused(worker, insert, box) == DENIED
    # It names an application and says what the owner said about it, and that is all:
    # it cannot move one to the other space or give it another id.
    moved = "UPDATE job_applications SET space = 'synaption' WHERE company = $1"
    assert await _refused(worker, moved, box) == DENIED
    renumbered = "UPDATE job_applications SET id = gen_random_uuid() WHERE company = $1"
    assert await _refused(worker, renumbered, box) == DENIED


@pytest.mark.parametrize(
    "change",
    [
        "state = 'done'",
        # A reading is whole or absent, and only a message that was read has one.
        "state = 'read'",
        "is_job = true, event = 'other', confidence = 1",
        "state = 'read', is_job = true, confidence = 1",
        "state = 'read', is_job = true, event = 'other'",
        "state = 'read', is_job = true, event = 'hired', confidence = 1",
        "state = 'read', is_job = true, event = 'other', confidence = 1.5",
        "state = 'read', is_job = true, event = 'other', confidence = 1,"
        " company = repeat('x', 121)",
        "state = 'read', is_job = true, event = 'other', confidence = 1, link = repeat('x', 501)",
        "cv_file = repeat('x', 201)",
        "reason = 'Not a label'",
        "attempts = -1",
        "attempts = 101",
    ],
)
async def test_the_database_keeps_a_message_of_the_tracker_in_shape(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str, change: str
) -> None:
    await _found(worker, engine, box, "m1")
    sql = f"UPDATE job_mail SET {change} WHERE mailbox_id = $1"
    assert await _refused(worker, sql, box) == CHECK


async def test_only_a_message_that_was_read_belongs_to_an_application(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _found(worker, engine, box, "m1")
    application = uuid.uuid4()
    async with engine.begin() as conn:
        await add_application(conn, OWN, application, company=box, role="B", needs_review=False)
    sql = "UPDATE job_mail SET application_id = $2 WHERE mailbox_id = $1"
    assert await _refused(worker, sql, box, application) == CHECK
    assert await _refused(worker, sql.replace("$2", "$2::uuid"), box, uuid.uuid4()) in (
        CHECK,
        FOREIGN,
    )
    long = (
        "INSERT INTO job_applications (space, id, company, role)"
        " VALUES ('personal', $1, repeat('x', 121), '')"
    )
    assert await _refused(worker, long, uuid.uuid4()) == CHECK
    assert (
        await _refused(
            worker,
            "INSERT INTO job_scan (space, mailbox_id, seen_until, last_id)"
            " VALUES ('personal', 'Not A Box', now(), 'm')",
        )
        == CHECK
    )
