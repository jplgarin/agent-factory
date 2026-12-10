"""The record of what the email agent said about each message (SPEC 5.2, PLAN M5b): what
the database itself guarantees about it, with the worker's real role, and how a message
is claimed, answered and asked about again."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.space import Space
from core.mail.triage import Category, TriageState, Verdict
from db.engine import create_engine
from db.mail import note_draft_made, record_draft
from db.triage import (
    TRIAGE_TABLE,
    asked_since,
    claim,
    claim_draft,
    decide,
    draft_answering,
    draft_awaited,
    drafted_texts,
    drafts_asked_since,
    give_up_draft,
    note_act_failed,
    note_acted,
    note_draft,
    records,
    to_act_on,
    to_draft_for,
    waiting,
)
from tests.db import seeds
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
CHECK, DENIED = "23514", "42501"
LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)
VERDICT = Verdict(
    category=Category.FINANCE,
    priority=2,
    needs_reply=False,
    summary="A receipt for the train ticket.",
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
    """A mailbox no other test has touched: the tests share one database."""
    return f"box_{uuid.uuid4().hex[:12]}"


async def _refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


async def _message(worker: asyncpg.Connection, box: str, name: str, **changes: Any) -> str:
    await seeds.mail_message(worker, OWN, box, name)
    for column, value in changes.items():
        await worker.execute(
            f"UPDATE mail_messages SET {column} = $1 WHERE mailbox_id = $2 AND provider_id = $3",
            value,
            box,
            name,
        )
    return name


async def _waiting(
    engine: AsyncEngine, box: str, *, limit: int = 10, **when: datetime
) -> list[str]:
    now = datetime.now(UTC)
    times = {
        "received_after": now - timedelta(hours=48),
        "stale_before": now - timedelta(minutes=30),
        "retry_before": now - timedelta(minutes=15),
    }
    async with engine.connect() as conn:
        return await waiting(conn, OWN, box, max_attempts=3, limit=limit, **(times | when))


async def _claim(
    engine: AsyncEngine, box: str, name: str, task: uuid.UUID | None = None
) -> uuid.UUID:
    task = task or uuid.uuid4()
    async with engine.begin() as conn:
        assert await claim(conn, OWN, box, name, task)
    return task


async def _decide(engine: AsyncEngine, box: str, name: str, task: uuid.UUID, **how: Any) -> bool:
    async with engine.begin() as conn:
        return await decide(conn, OWN, box, name, task, **how)


async def _row(worker: asyncpg.Connection, box: str, name: str) -> Any:
    return await worker.fetchrow(
        "SELECT state, attempts, task_id, category, priority, needs_reply, summary, confidence,"
        " reason, asked_at, decided_at FROM mail_triage WHERE mailbox_id = $1 AND provider_id = $2",
        box,
        name,
    )


async def test_a_new_message_of_the_inbox_waits_and_a_claimed_one_does_not(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    now = datetime.now(UTC)
    await _message(worker, box, "b", received_at=now - timedelta(hours=1))
    await _message(worker, box, "a", received_at=now - timedelta(hours=2))
    await _message(worker, box, "old", received_at=now - timedelta(hours=49))
    await _message(worker, box, "sent", in_inbox=False, in_sent=True)
    await _message(worker, box, "both", in_sent=True)
    await _message(worker, box, "filed", in_inbox=False)
    await _message(worker, box, "gone", gone_at=now)
    await seeds.mail_message(worker, OWN, f"{box}_x", "elsewhere")
    # Oldest first: mail is sorted in the order it came.
    assert await _waiting(engine, box) == ["a", "b"]
    assert await _waiting(engine, box, limit=1) == ["a"]
    task = await _claim(engine, box, "a")
    assert await _waiting(engine, box) == ["b"]
    row = await _row(worker, box, "a")
    assert (row["state"], row["attempts"], row["task_id"]) == ("asked", 1, task)
    assert (row["decided_at"], row["category"]) == (None, None)


async def test_a_verdict_is_stored_for_the_attempt_it_was_asked_under(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _message(worker, box, "m1")
    task = await _claim(engine, box, "m1")
    # An answer for an attempt nobody is waiting for changes nothing.
    assert not await _decide(
        engine, box, "m1", uuid.uuid4(), state=TriageState.SORTED, verdict=VERDICT
    )
    assert (await _row(worker, box, "m1"))["state"] == "asked"
    assert await _decide(engine, box, "m1", task, state=TriageState.SORTED, verdict=VERDICT)
    row = await _row(worker, box, "m1")
    assert (row["state"], row["category"], row["priority"], row["needs_reply"]) == (
        "sorted",
        "finance",
        2,
        False,
    )
    assert (row["summary"], row["confidence"], row["reason"]) == (VERDICT.summary, 0.9, None)
    assert row["decided_at"] >= row["asked_at"]
    # It is final: not stored twice, not claimed again, not waiting.
    other = VERDICT.model_copy(update={"priority": 5})
    assert not await _decide(engine, box, "m1", task, state=TriageState.SORTED, verdict=other)
    async with engine.begin() as conn:
        assert not await claim(conn, OWN, box, "m1", uuid.uuid4())
    assert (await _row(worker, box, "m1"))["priority"] == 2
    assert await _waiting(engine, box) == []


async def test_a_verdict_left_for_the_owner_is_kept_with_its_reason(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _message(worker, box, "m1")
    task = await _claim(engine, box, "m1")
    assert await _decide(
        engine, box, "m1", task, state=TriageState.REVIEW, verdict=VERDICT, reason="low_confidence"
    )
    row = await _row(worker, box, "m1")
    assert (row["state"], row["category"], row["reason"]) == ("review", "finance", "low_confidence")
    assert await _waiting(engine, box) == []


async def test_a_failed_try_is_asked_again_later_and_three_times_at_most(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _message(worker, box, "m1")
    soon = datetime.now(UTC) + timedelta(hours=1)
    for attempt in (1, 2, 3):
        task = await _claim(engine, box, "m1")
        assert await _decide(
            engine, box, "m1", task, state=TriageState.FAILED, reason="invalid_output"
        )
        row = await _row(worker, box, "m1")
        assert (row["state"], row["attempts"], row["reason"]) == (
            "failed",
            attempt,
            "invalid_output",
        )
        # Not at once: only a try that failed a while ago is repeated.
        assert await _waiting(engine, box) == []
        assert await _waiting(engine, box, retry_before=soon) == (["m1"] if attempt < 3 else [])


async def test_a_try_that_had_nothing_to_do_with_the_message_is_not_counted(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _message(worker, box, "m1")
    soon = datetime.now(UTC) + timedelta(hours=1)
    for _ in range(5):
        task = await _claim(engine, box, "m1")
        assert await _decide(
            engine, box, "m1", task, state=TriageState.FAILED, reason="agent_paused", counted=False
        )
        assert (await _row(worker, box, "m1"))["attempts"] == 0
        assert await _waiting(engine, box, retry_before=soon) == ["m1"]


async def test_a_claim_nobody_answered_is_taken_over_once_it_is_old(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _message(worker, box, "m1")
    first = await _claim(engine, box, "m1")
    assert await _waiting(engine, box) == []
    later = datetime.now(UTC) + timedelta(hours=1)
    assert await _waiting(engine, box, stale_before=later) == ["m1"]
    second = await _claim(engine, box, "m1")
    row = await _row(worker, box, "m1")
    assert (row["state"], row["attempts"], row["task_id"]) == ("asked", 2, second)
    # The first attempt's answer comes too late to be taken.
    assert not await _decide(engine, box, "m1", first, state=TriageState.SORTED, verdict=VERDICT)
    # The same task claims nothing twice.
    async with engine.begin() as conn:
        assert not await claim(conn, OWN, box, "m1", second)


async def test_how_many_were_asked_about_is_counted_per_mailbox(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    for name in ("m1", "m2"):
        await _message(worker, box, name)
        await _claim(engine, box, name)
    await _claim(engine, f"{box}_x", "m1")
    async with engine.connect() as conn:
        assert await asked_since(conn, OWN, box, LONG_AGO) == 2
        assert await asked_since(conn, OWN, box, datetime.now(UTC) + timedelta(hours=1)) == 0


async def test_the_record_is_listed_with_its_message_newest_first(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _message(worker, box, "m1", subject="Your receipt", sender="Rail <r@example.com>")
    task = await _claim(engine, box, "m1")
    await _decide(engine, box, "m1", task, state=TriageState.SORTED, verdict=VERDICT)
    await _claim(engine, box, "lost")
    await worker.execute(
        "UPDATE mail_triage SET asked_at = now() + interval '1 minute'"
        " WHERE mailbox_id = $1 AND provider_id = 'lost'",
        box,
    )
    async with engine.connect() as conn:
        found = [r for r in await records(conn, OWN, limit=100) if r.mailbox_id == box]
        assert len(await records(conn, OWN, limit=1)) == 1
        ahead = datetime.now(UTC) + timedelta(seconds=30)
        since = [r for r in await records(conn, OWN, limit=100, since=ahead) if r.mailbox_id == box]
    assert [r.provider_id for r in found] == ["lost", "m1"]
    assert [r.provider_id for r in since] == ["lost"]
    lost, sorted_ = found
    # A message the copy does not hold is listed without who and what.
    assert (lost.state, lost.verdict, lost.sender, lost.subject) == (
        TriageState.ASKED,
        None,
        None,
        None,
    )
    assert (sorted_.state, sorted_.verdict, sorted_.attempts) == (TriageState.SORTED, VERDICT, 1)
    assert (sorted_.sender, sorted_.subject) == ("Rail <r@example.com>", "Your receipt")
    assert None not in (sorted_.received_at, sorted_.decided_at)


async def test_a_worker_sees_and_writes_only_its_own_spaces_record(
    database: Database, worker: asyncpg.Connection, box: str
) -> None:
    other = await database.connect(OTHER.db_role)
    try:
        await other.execute(
            "INSERT INTO mail_triage (space, mailbox_id, provider_id, task_id)"
            " VALUES ('synaption', $1, 'm1', $2)",
            box,
            uuid.uuid4(),
        )
        assert (
            await worker.fetchval("SELECT count(*) FROM mail_triage WHERE mailbox_id = $1", box)
            == 0
        )
        insert = (
            "INSERT INTO mail_triage (space, mailbox_id, provider_id, task_id)"
            " VALUES ($1, $2, 'm2', $3)"
        )
        assert await _refused(worker, insert, "synaption", box, uuid.uuid4()) == DENIED
        changed = await worker.execute(
            "UPDATE mail_triage SET reason = 'x' WHERE mailbox_id = $1", box
        )
        assert changed == "UPDATE 0"
    finally:
        await other.close()


async def test_a_worker_begins_a_row_as_asked_and_deletes_none(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _claim(engine, box, "m1")
    own = "WHERE mailbox_id = $1"
    assert await _refused(worker, f"DELETE FROM mail_triage {own}", box) == DENIED
    assert await _refused(worker, f"UPDATE mail_triage SET provider_id = 'm9' {own}", box) == DENIED
    assert (
        await _refused(worker, f"UPDATE mail_triage SET mailbox_id = 'other' {own}", box) == DENIED
    )
    for column, value in (("state", "'sorted'"), ("attempts", "5"), ("asked_at", "now()")):
        insert = (
            f"INSERT INTO mail_triage (space, mailbox_id, provider_id, task_id, {column})"
            f" VALUES ('personal', $1, 'm2', $2, {value})"
        )
        assert await _refused(worker, insert, box, uuid.uuid4()) == DENIED, column


@pytest.mark.parametrize(
    "change",
    [
        # A verdict is whole or absent.
        "state = 'sorted', decided_at = now(), category = 'finance'",
        "state = 'sorted', decided_at = now()",
        # Only an answer has one.
        "state = 'failed', decided_at = now(), reason = 'x', category = 'finance', priority = 2,"
        " needs_reply = false, summary = '', confidence = 0.5",
        # A decided row says when, and a waiting one does not.
        "state = 'failed', reason = 'x'",
        "decided_at = now()",
        # A message left for the owner, or failed, says why. A sorted one has no why.
        "state = 'failed', decided_at = now()",
        "state = 'review', decided_at = now(), category = 'finance', priority = 2,"
        " needs_reply = false, summary = '', confidence = 0.5",
        "state = 'sorted', decided_at = now(), reason = 'x', category = 'finance', priority = 2,"
        " needs_reply = false, summary = '', confidence = 0.5",
        # The shapes.
        "state = 'done', decided_at = now()",
        "state = 'sorted', decided_at = now(), category = 'Finance!', priority = 2,"
        " needs_reply = false, summary = '', confidence = 0.5",
        "state = 'sorted', decided_at = now(), category = 'finance', priority = 6,"
        " needs_reply = false, summary = '', confidence = 0.5",
        "state = 'sorted', decided_at = now(), category = 'finance', priority = 2,"
        " needs_reply = false, summary = '', confidence = 1.5",
        "state = 'sorted', decided_at = now(), category = 'finance', priority = 2,"
        " needs_reply = false, summary = repeat('x', 401), confidence = 0.5",
        "state = 'failed', decided_at = now(), reason = 'Not a label'",
        "attempts = -1",
        "attempts = 101",
    ],
)
async def test_the_database_keeps_a_row_in_shape(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str, change: str
) -> None:
    await _claim(engine, box, "m1")
    sql = f"UPDATE mail_triage SET {change} WHERE mailbox_id = $1"
    assert await _refused(worker, sql, box) == CHECK


async def test_the_shapes_of_the_keys_are_kept(worker: asyncpg.Connection) -> None:
    insert = (
        "INSERT INTO mail_triage (space, mailbox_id, provider_id, task_id)"
        " VALUES ('personal', $1, $2, $3)"
    )
    assert await _refused(worker, insert, "Not A Box", "m1", uuid.uuid4()) == CHECK
    assert await _refused(worker, insert, "box", "", uuid.uuid4()) == CHECK
    assert await _refused(worker, insert, "box", "x" * 201, uuid.uuid4()) == CHECK
    assert TRIAGE_TABLE == "mail_triage"


# What was done with a sorted message (M5b-2)


async def _one(worker: asyncpg.Connection, sql: str, *args: object) -> Any:
    """The one row `sql` finds."""
    row = await worker.fetchrow(sql, *args)
    assert row is not None
    return row


async def _sorted(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str, name: str, **how: Any
) -> None:
    await _message(worker, box, name)
    task = await _claim(engine, box, name)
    verdict = VERDICT.model_copy(update=how)
    assert await _decide(engine, box, name, task, state=TriageState.SORTED, verdict=verdict)


async def _to_act_on(engine: AsyncEngine, box: str, limit: int = 10) -> list[tuple[str, Verdict]]:
    async with engine.connect() as conn:
        return await to_act_on(conn, OWN, box, max_tries=3, limit=limit)


async def test_only_a_sorted_message_waits_for_its_rules_and_only_once(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _sorted(worker, engine, box, "first", priority=4)
    await _sorted(worker, engine, box, "second")
    await _message(worker, box, "asked")
    await _claim(engine, box, "asked")
    await _message(worker, box, "unsure")
    task = await _claim(engine, box, "unsure")
    await _decide(
        engine, box, "unsure", task, state=TriageState.REVIEW, verdict=VERDICT, reason="x"
    )
    await _sorted(worker, engine, f"{box}_x", "elsewhere")
    waiting_for_rules = await _to_act_on(engine, box)
    # In the order they were sorted, each with its own verdict.
    assert [name for name, _ in waiting_for_rules] == ["first", "second"]
    assert waiting_for_rules[0][1] == VERDICT.model_copy(update={"priority": 4})
    assert len(await _to_act_on(engine, box, limit=1)) == 1

    async with engine.begin() as conn:
        done = {"actions": ["apply_labels", "archive"], "applied": False}
        assert await note_acted(conn, OWN, box, "first", **done)
        # Not twice, and not for a message that is not sorted.
        assert not await note_acted(conn, OWN, box, "first", actions=[], applied=True)
        assert not await note_acted(conn, OWN, box, "unsure", actions=[], applied=True)
        assert not await note_acted(conn, OWN, box, "asked", actions=[], applied=True)
    assert [name for name, _ in await _to_act_on(engine, box)] == ["second"]
    row = await _one(
        worker,
        "SELECT acted_at, actions, applied, act_note FROM mail_triage"
        " WHERE mailbox_id = $1 AND provider_id = 'first'",
        box,
    )
    assert (row["actions"], row["applied"], row["act_note"]) == (
        ["apply_labels", "archive"],
        False,
        None,
    )
    assert row["acted_at"] is not None
    async with engine.connect() as conn:
        listed = {r.provider_id: r for r in await records(conn, OWN, limit=100)}
    assert (listed["first"].actions, listed["first"].applied) == (
        ("apply_labels", "archive"),
        False,
    )
    assert (listed["second"].actions, listed["second"].applied) == ((), None)


async def test_a_change_that_failed_is_counted_and_given_up_in_the_end(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _sorted(worker, engine, box, "m1")
    for tries in (1, 2, 3):
        assert [name for name, _ in await _to_act_on(engine, box)] == ["m1"]
        async with engine.begin() as conn:
            await note_act_failed(conn, OWN, box, "m1", note="change_failed")
        row = await _one(
            worker,
            "SELECT acted_at, act_tries, act_note FROM mail_triage WHERE mailbox_id = $1",
            box,
        )
        assert (row["acted_at"], row["act_tries"], row["act_note"]) == (
            None,
            tries,
            "change_failed",
        )
    assert await _to_act_on(engine, box) == []
    # A failure after the rules were applied is not counted against them.
    await _sorted(worker, engine, box, "m2")
    async with engine.begin() as conn:
        assert await note_acted(conn, OWN, box, "m2", actions=[], applied=False, note="gone")
        await note_act_failed(conn, OWN, box, "m2", note="change_failed")
    row = await _one(
        worker,
        "SELECT act_tries, act_note FROM mail_triage WHERE mailbox_id = $1 AND provider_id = 'm2'",
        box,
    )
    assert (row["act_tries"], row["act_note"]) == (0, "gone")


@pytest.mark.parametrize(
    "change",
    [
        # Acting says whether it was done in the mailbox, and the other way round.
        "acted_at = now()",
        "applied = true",
        # Only the three changes that can be undone, each once.
        "acted_at = now(), applied = true, actions = '{delete}'",
        "acted_at = now(), applied = true, actions = '{archive,archive,archive,archive}'",
        # No changes on record for a message that was not acted on.
        "actions = '{archive}'",
        "act_tries = -1",
        "act_tries = 101",
        "act_note = 'Not a label'",
    ],
)
async def test_the_database_keeps_the_record_of_acting_in_shape(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str, change: str
) -> None:
    await _sorted(worker, engine, box, "m1")
    sql = f"UPDATE mail_triage SET {change} WHERE mailbox_id = $1"
    assert await _refused(worker, sql, box) == CHECK


async def test_a_message_that_is_not_sorted_cannot_be_marked_as_acted_on(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _claim(engine, box, "m1")
    sql = "UPDATE mail_triage SET acted_at = now(), applied = false WHERE mailbox_id = $1"
    assert await _refused(worker, sql, box) == CHECK


# The reply drafted to a sorted message (M5b-3)

KEY, OTHER_KEY = "ab" * 32, "cd" * 32


async def _to_draft_for(engine: AsyncEngine, box: str, **how: Any) -> list[str]:
    settings: dict[str, Any] = {
        "min_priority": 3,
        "again_before": datetime.now(UTC) - timedelta(minutes=30),
        "max_tries": 3,
        "limit": 10,
    }
    async with engine.connect() as conn:
        return await to_draft_for(conn, OWN, box, **(settings | how))


async def _draft_row(worker: asyncpg.Connection, box: str, name: str) -> Any:
    return await _one(
        worker,
        "SELECT draft_state, draft_task_id, draft_tries, draft_key, draft_reason, draft_asked_at"
        " FROM mail_triage WHERE mailbox_id = $1 AND provider_id = $2",
        box,
        name,
    )


async def test_a_reply_waits_to_be_drafted_only_where_one_is_expected(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _sorted(worker, engine, box, "wanted", needs_reply=True, priority=3)
    await _sorted(worker, engine, box, "urgent", needs_reply=True, priority=5)
    await _sorted(worker, engine, box, "low", needs_reply=True, priority=2)
    await _sorted(worker, engine, box, "no_reply", needs_reply=False, priority=5)
    await _sorted(worker, engine, box, "gone", needs_reply=True, priority=5)
    await worker.execute(
        "UPDATE mail_messages SET gone_at = now() WHERE mailbox_id = $1 AND provider_id = 'gone'",
        box,
    )
    await _message(worker, box, "unsure")
    task = await _claim(engine, box, "unsure")
    unsure = VERDICT.model_copy(update={"needs_reply": True, "priority": 5})
    await _decide(engine, box, "unsure", task, state=TriageState.REVIEW, verdict=unsure, reason="x")
    await _sorted(worker, engine, f"{box}_x", "elsewhere", needs_reply=True, priority=5)
    # In the order they were sorted.
    assert await _to_draft_for(engine, box) == ["wanted", "urgent"]
    assert await _to_draft_for(engine, box, min_priority=4) == ["urgent"]
    assert await _to_draft_for(engine, box, limit=1) == ["wanted"]


async def test_a_reply_is_claimed_answered_once_and_never_asked_for_again(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _sorted(worker, engine, box, "m1", needs_reply=True, priority=3)
    task, late = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as conn:
        assert await claim_draft(conn, OWN, box, "m1", task)
        assert await draft_awaited(conn, OWN, box, "m1", task)
        assert not await draft_awaited(conn, OWN, box, "m1", late)
        assert await drafts_asked_since(conn, OWN, box, LONG_AGO) == 1
    row = await _draft_row(worker, box, "m1")
    assert (row["draft_state"], row["draft_task_id"], row["draft_tries"]) == ("asked", task, 1)
    assert await _to_draft_for(engine, box) == []
    async with engine.begin() as conn:
        # An answer for another attempt changes nothing.
        assert not await note_draft(conn, OWN, box, "m1", late, key=OTHER_KEY)
        assert await note_draft(conn, OWN, box, "m1", task, key=KEY)
        assert not await note_draft(conn, OWN, box, "m1", task, key=OTHER_KEY)
        # It has its reply. Nothing claims it again.
        assert not await claim_draft(conn, OWN, box, "m1", uuid.uuid4())
        assert not await draft_awaited(conn, OWN, box, "m1", task)
    row = await _draft_row(worker, box, "m1")
    assert (row["draft_state"], row["draft_key"], row["draft_reason"]) == ("drafted", KEY, None)
    later = datetime.now(UTC) + timedelta(days=1)
    assert await _to_draft_for(engine, box, again_before=later) == []
    async with engine.connect() as conn:
        (listed,) = [r for r in await records(conn, OWN, limit=100) if r.mailbox_id == box]
    assert (listed.draft_state, listed.draft_key, listed.draft_reason) == ("drafted", KEY, None)


async def test_a_failed_attempt_is_repeated_later_a_few_times_and_not_if_given_up(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _sorted(worker, engine, box, "m1", needs_reply=True, priority=3)
    later = datetime.now(UTC) + timedelta(days=1)
    for tries in (1, 2, 3):
        task = uuid.uuid4()
        async with engine.begin() as conn:
            assert await claim_draft(conn, OWN, box, "m1", task)
            # While it is asked, and old, it is taken over like a failed one.
            assert await note_draft(conn, OWN, box, "m1", task, reason="unusable_answer")
        row = await _draft_row(worker, box, "m1")
        assert (row["draft_state"], row["draft_tries"], row["draft_reason"]) == (
            "failed",
            tries,
            "unusable_answer",
        )
        assert await _to_draft_for(engine, box) == []
        assert await _to_draft_for(engine, box, again_before=later) == (["m1"] if tries < 3 else [])

    # A failure that is not the message's uses up no try.
    await _sorted(worker, engine, box, "m2", needs_reply=True, priority=3)
    for _ in range(5):
        task = uuid.uuid4()
        async with engine.begin() as conn:
            assert await claim_draft(conn, OWN, box, "m2", task)
            assert await note_draft(conn, OWN, box, "m2", task, reason="llm_down", counted=False)
        assert (await _draft_row(worker, box, "m2"))["draft_tries"] == 0
    assert await _to_draft_for(engine, box, again_before=later) == ["m2"]
    # Until it is given up for good.
    async with engine.begin() as conn:
        await give_up_draft(conn, OWN, box, "m2")
    assert "m2" not in await _to_draft_for(engine, box, again_before=later, max_tries=50)
    # Giving up is for a failed attempt only: a drafted reply stays as it is.
    await _sorted(worker, engine, box, "m3", needs_reply=True, priority=3)
    task = uuid.uuid4()
    async with engine.begin() as conn:
        await claim_draft(conn, OWN, box, "m3", task)
        await give_up_draft(conn, OWN, box, "m3")
        await note_draft(conn, OWN, box, "m3", task, key=KEY)
        await give_up_draft(conn, OWN, box, "m3")
    assert (await _draft_row(worker, box, "m3"))["draft_tries"] == 1


async def test_a_message_that_is_not_sorted_gets_no_reply(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    await _message(worker, box, "m1")
    await _claim(engine, box, "m1")
    async with engine.begin() as conn:
        assert not await claim_draft(conn, OWN, box, "m1", uuid.uuid4())
        assert not await claim_draft(conn, OWN, box, "nothing", uuid.uuid4())
    sql = (
        "UPDATE mail_triage SET draft_state = 'asked', draft_task_id = $2, draft_asked_at = now()"
        " WHERE mailbox_id = $1"
    )
    assert await _refused(worker, sql, box, uuid.uuid4()) == CHECK


async def test_a_reply_on_record_is_found_by_the_message_it_answers_and_read_with_its_text(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str
) -> None:
    async with engine.begin() as conn:
        assert await draft_answering(conn, OWN, box, "m1", shadow=True) is None
        await record_draft(conn, OWN, box, reply_to="m1", key=KEY, body="Recorded.", shadow=True)
        await record_draft(conn, OWN, box, reply_to="m2", key=OTHER_KEY, body="Made.", shadow=False)
        assert await draft_answering(conn, OWN, box, "m1", shadow=True) == KEY
        # A recorded reply is not one a mailbox holds, and the other way round.
        assert await draft_answering(conn, OWN, box, "m1", shadow=False) is None
        assert await draft_answering(conn, OWN, box, "m2", shadow=True) is None
        # Begun and never confirmed: the mailbox is not known to hold it.
        assert await draft_answering(conn, OWN, box, "m2", shadow=False) is None
        await note_draft_made(conn, OWN, box, OTHER_KEY, "r1")
        assert await draft_answering(conn, OWN, box, "m2", shadow=False) == OTHER_KEY
        assert await draft_answering(conn, OWN, f"{box}_x", "m2", shadow=False) is None
        found = await drafted_texts(
            conn, OWN, [(box, KEY), (box, OTHER_KEY), (box, "ef" * 32), (f"{box}_x", KEY)]
        )
    assert {key: (draft.text, draft.in_mailbox) for (_, key), draft in found.items()} == {
        KEY: ("Recorded.", False),
        OTHER_KEY: ("Made.", True),
    }


@pytest.mark.parametrize(
    "change",
    [
        "draft_state = 'sent'",
        # An attempt names its task and its time, and nothing else does.
        "draft_state = 'asked', draft_asked_at = now()",
        "draft_state = 'asked', draft_task_id = gen_random_uuid()",
        "draft_task_id = gen_random_uuid()",
        # A drafted reply names its draft, and only a drafted one.
        "draft_state = 'drafted', draft_task_id = gen_random_uuid(), draft_asked_at = now()",
        "draft_state = 'asked', draft_task_id = gen_random_uuid(), draft_asked_at = now(),"
        " draft_key = repeat('ab', 32)",
        "draft_state = 'drafted', draft_task_id = gen_random_uuid(), draft_asked_at = now(),"
        " draft_key = 'not a key'",
        # A failed one says why, and only a failed one.
        "draft_state = 'failed', draft_task_id = gen_random_uuid(), draft_asked_at = now()",
        "draft_state = 'asked', draft_task_id = gen_random_uuid(), draft_asked_at = now(),"
        " draft_reason = 'x'",
        "draft_state = 'failed', draft_task_id = gen_random_uuid(), draft_asked_at = now(),"
        " draft_reason = 'Not a label'",
        "draft_tries = -1",
        "draft_tries = 101",
    ],
)
async def test_the_database_keeps_the_record_of_drafting_in_shape(
    worker: asyncpg.Connection, engine: AsyncEngine, box: str, change: str
) -> None:
    await _sorted(worker, engine, box, "m1")
    sql = f"UPDATE mail_triage SET {change} WHERE mailbox_id = $1"
    assert await _refused(worker, sql, box) == CHECK
