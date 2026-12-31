"""Retention (PLAN G2, M7; docs/RETENTION.md): text that came from mail is cleared after
30 days, by one database function, called by a role that can do nothing else.

What these tests pin down: nothing younger than 30 days is touched, whoever asks; what is
cleared is left in a shape the rest of the system still reads; the two triggers that keep
a finished run and a finished tool call from changing let through this one change and no
other; and the role's password is worth nothing but a sweep.
"""

import hashlib
import json
import os
import uuid
from datetime import timedelta
from typing import Any

import asyncpg
import pytest
import structlog

from apps.retention.__main__ import AGAIN_AFTER_FAILURE_S, EVERY_S, keep_sweeping, sweep
from core.domain.space import Space
from core.domain.task import RunStatus
from core.memory.embedding import EMBEDDING_DIM
from core.orchestration.brief import TaskBrief
from core.runtime.budget import RunUsage
from core.runtime.state import RunResult
from db.engine import create_engine
from tests.db import seeds
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

DENIED, CHECK = "42501", "23514"
OLD, YOUNG = timedelta(days=31), timedelta(days=29)
# A result as a worker stores it.
RESULT: dict[str, Any] = RunResult(
    status=RunStatus.DONE,
    output={"summary": "What a stranger's message said."},
    detail="The model's own words about it.",
    usage=RunUsage(llm_calls=1, input_tokens=900, output_tokens=40),
    tainted=True,
).model_dump(mode="json")
CLEARED = RESULT | {"output": {}, "detail": None}
BRIEF = {
    "objective": "Sort the one email message in the context.",
    "context": "<untrusted_data>Dear owner, my account number is ...</untrusted_data>",
    "constraints": [],
    "success_criteria": [],
    "topic": None,
}


class Seeded:
    """One task with everything a run leaves behind, all of the same age."""

    def __init__(self) -> None:
        self.task, self.run = uuid.uuid4(), uuid.uuid4()
        self.approval = uuid.uuid4()
        self.effect = f"{self.run}:0:mail.search"
        self.body = f"a drafted reply {uuid.uuid4()}".encode()


async def seed(
    conn: asyncpg.Connection,
    age: timedelta,
    *,
    space: Space = Space.PERSONAL,
    task_status: str = "succeeded",
    approval_status: str = "approved",
    trust: str = "untrusted",
) -> Seeded:
    made = Seeded()
    agent = f"email.{space.value}"
    await conn.execute(
        "INSERT INTO tasks (id, space, origin, requested_by, agent_id, input, priority, budget,"
        " status, created_at) VALUES ($1, $2, 'schedule', 'triage', $3, $4, 'normal', '{}', $5,"
        " now() - $6::interval)",
        made.task,
        space.value,
        agent,
        json.dumps(BRIEF),
        task_status,
        age,
    )
    await conn.execute(
        "INSERT INTO runs (id, space, task_id, agent_id, status, started_at, tainted)"
        " VALUES ($1, $2, $3, $4, 'running', now() - $5::interval, $6)",
        made.run,
        space.value,
        made.task,
        agent,
        age,
        trust == "untrusted",
    )
    await conn.execute(
        "INSERT INTO tool_effects (space, idempotency_key, run_id, step_no, tool,"
        " arguments_sha256, status, created_at) VALUES ($1, $2, $3, 0, 'mail.search', $4,"
        " 'started', now() - $5::interval)",
        space.value,
        made.effect,
        made.run,
        hashlib.sha256(b"{}").digest(),
        age,
    )
    await conn.execute(
        "UPDATE tool_effects SET status = 'finished', finished_at = now() - $2::interval,"
        " output = 'Subject: something private', is_error = false, untrusted = true"
        " WHERE idempotency_key = $1",
        made.effect,
        age,
    )
    await conn.execute(
        "INSERT INTO approvals (id, space, task_id, run_id, call_id, tool, payload, status,"
        " requested_at, expires_at, decided_by, decided_at) VALUES ($1, $2, $3, $4, 'c1',"
        " 'mail.create_draft', $5, $6, now() - $7::interval, now() - $7::interval + interval"
        " '1 day', $8::text, CASE WHEN $8::text IS NULL THEN NULL ELSE now() - $7::interval END)",
        made.approval,
        space.value,
        made.task,
        made.run,
        json.dumps({"arguments": {"body": "Dear Sam, ..."}}),
        approval_status,
        age,
        None if approval_status == "pending" else "owner",
    )
    await conn.execute(
        "INSERT INTO memory_episodes (id, space, run_id, topic, summary, trust, created_at)"
        " VALUES ($1, $2, $3, NULL, 'Answer: what the message said', $4, now() - $5::interval)",
        uuid.uuid4(),
        space.value,
        made.run,
        trust,
        age,
    )
    if task_status != "running":
        await conn.execute(
            "UPDATE runs SET status = 'done', finished_at = now() - $2::interval, result = $3"
            " WHERE id = $1",
            made.run,
            age,
            json.dumps(RESULT),
        )
    await conn.execute(
        "INSERT INTO message_content (space, content_hash, content, created_at)"
        " VALUES ($1, sha256($2), $2, now() - $3::interval)",
        space.value,
        made.body,
        age,
    )
    return made


async def held(conn: asyncpg.Connection, made: Seeded) -> dict[str, Any]:
    """What is left of one seeded task."""
    row = await conn.fetchrow(
        "SELECT t.input, r.result, e.output, a.payload,"
        " (SELECT count(*) FROM memory_episodes m WHERE m.run_id = r.id) AS episodes,"
        " (SELECT count(*) FROM message_content c WHERE c.content = $4) AS bodies"
        " FROM tasks t JOIN runs r ON r.task_id = t.id"
        " JOIN tool_effects e ON e.run_id = r.id JOIN approvals a ON a.run_id = r.id"
        " WHERE t.id = $1 AND e.idempotency_key = $2 AND a.id = $3",
        made.task,
        made.effect,
        made.approval,
        made.body,
    )
    assert row is not None
    return {
        "input": json.loads(row["input"]),
        "result": row["result"] and json.loads(row["result"]),
        "output": row["output"],
        "payload": json.loads(row["payload"]),
        "episodes": row["episodes"],
        "bodies": row["bodies"],
    }


# What the sweep deletes because it has expired, and not because it is 30 days old.
EXPIRED_ONLY = {"memory_items", "mailbox_auth_flows", "brain_entries"}


async def swept(database: Database) -> dict[str, int]:
    conn = await database.connect("af_retention")
    try:
        return {
            r["item"]: r["cleared"] for r in await conn.fetch("SELECT * FROM retention_sweep()")
        }
    finally:
        await conn.close()


async def test_a_sweep_clears_what_is_older_than_thirty_days_and_nothing_younger(
    database: Database, superuser: asyncpg.Connection
) -> None:
    old = await seed(superuser, OLD)
    other_space = await seed(superuser, OLD, space=Space.SYNAPTION)
    young = await seed(superuser, YOUNG)
    before = await held(superuser, young)

    counts = await swept(database)
    assert set(counts) == {
        "message_content",
        "tasks.input",
        "runs.result",
        "tool_effects.output",
        "approvals.payload",
        "memory_episodes",
        "memory_items",
        "mailbox_auth_flows",
        "brain_entries",
    }
    assert all(count >= 2 for name, count in counts.items() if name not in EXPIRED_ONLY)

    for made in (old, other_space):
        left = await held(superuser, made)
        # Still a brief and still a result, for whatever shows a task or a run.
        brief = TaskBrief.model_validate(left["input"])
        assert (brief.objective, brief.context) == ("(cleared after 30 days)", "")
        result = RunResult.model_validate(left["result"])
        assert (result.output, result.detail) == ({}, None)
        # How the run ended, what it cost and that it read untrusted text all stay.
        assert left["result"] == CLEARED
        assert (left["output"], left["payload"]) == ("", {"cleared": True})
        assert (left["episodes"], left["bodies"]) == (0, 0)
    # A day short of the 30, and not a character is gone.
    assert await held(superuser, young) == before
    assert before["result"] == RESULT

    # Nothing is left for a second sweep to do to them.
    again = await swept(database)
    assert all(count == 0 for count in again.values())


async def test_what_is_still_in_use_is_left_alone_however_old(
    database: Database, superuser: asyncpg.Connection
) -> None:
    running = await seed(superuser, OLD, task_status="running", approval_status="pending")
    waiting = await seed(superuser, OLD, task_status="waiting_approval", approval_status="pending")
    trusted = await seed(superuser, OLD, trust="trusted")
    await swept(database)
    for made in (running, waiting):
        left = await held(superuser, made)
        # A task that has not ended keeps its brief, and an approval nobody decided its
        # payload: the owner has still to read what he is asked.
        assert left["input"] == BRIEF
        assert left["payload"] == {"arguments": {"body": "Dear Sam, ..."}}
    assert (await held(superuser, running))["result"] is None
    # An episode of a run that read nothing untrusted is the agent's memory, and stays.
    assert (await held(superuser, trusted))["episodes"] == 1


TABLES = (
    "tasks",
    "runs",
    "steps",
    "tool_effects",
    "approvals",
    "message_content",
    "memory_episodes",
    "memory_items",
    "mail_messages",
    "mail_triage",
    "mail_drafts",
    "job_mail",
    "mailbox_credentials",
    "mailbox_auth_flows",
    "audit_events",
    "brain_entries",
    "brain_orders",
)


async def test_the_retention_role_can_call_the_sweep_and_do_nothing_else(
    database: Database, superuser: asyncpg.Connection
) -> None:
    await seed(superuser, OLD)
    conn = await database.connect("af_retention")
    try:
        for table in TABLES:
            for statement in (
                f"SELECT count(*) FROM {table}",
                f"DELETE FROM {table}",
                f"INSERT INTO {table} DEFAULT VALUES",
                f"TRUNCATE {table}",
            ):
                with pytest.raises(asyncpg.PostgresError) as error:
                    await conn.execute(statement)
                assert sqlstate(error.value) == DENIED, statement
        for call in (
            "SELECT approval_decide(gen_random_uuid(), true, 'x')",
            "SELECT approval_expire(gen_random_uuid())",
            "CREATE TABLE mine (x int)",
            "SET ROLE af_owner",
            "SET ROLE af_personal",
        ):
            with pytest.raises(asyncpg.PostgresError) as error:
                await conn.execute(call)
            assert sqlstate(error.value) == DENIED, call
        # The one thing it can do takes no argument: how old is old is not its to say.
        signature = await superuser.fetchval(
            "SELECT pg_get_function_identity_arguments('retention_sweep'::regproc)"
        )
        assert signature == ""
        assert await conn.fetch("SELECT * FROM retention_sweep()")
    finally:
        await conn.close()
    limit = await superuser.fetchval(
        "SELECT rolconnlimit FROM pg_roles WHERE rolname = 'af_retention'"
    )
    assert limit == 2


@pytest.mark.parametrize(
    "role",
    ["af_personal", "af_synaption", "af_gateway_personal", "af_gateway_synaption"],
)
async def test_no_other_role_can_call_the_sweep(database: Database, role: str) -> None:
    conn = await database.connect(role)
    try:
        with pytest.raises(asyncpg.PostgresError) as error:
            await conn.execute("SELECT * FROM retention_sweep()")
        assert sqlstate(error.value) == DENIED
    finally:
        await conn.close()


async def test_a_finished_run_still_cannot_change_except_to_be_cleared_when_old(
    superuser: asyncpg.Connection,
) -> None:
    old, young = await seed(superuser, OLD), await seed(superuser, YOUNG)
    cleared = json.dumps(CLEARED)

    async def refused(statement: str, *args: Any) -> None:
        with pytest.raises(asyncpg.PostgresError) as error:
            async with superuser.transaction():
                await superuser.execute(statement, *args)
        assert sqlstate(error.value) == CHECK, statement

    # A young run cannot be cleared, by anybody.
    await refused("UPDATE runs SET result = $2 WHERE id = $1", young.run, cleared)
    # An old one cannot be given another answer, another ending or another cost.
    forged = json.dumps(RESULT | {"output": {"summary": "Something else."}})
    await refused("UPDATE runs SET result = $2 WHERE id = $1", old.run, forged)
    cheaper = json.dumps(CLEARED | {"tainted": False})
    await refused("UPDATE runs SET result = $2 WHERE id = $1", old.run, cheaper)
    await refused("UPDATE runs SET result = '{}' WHERE id = $1", old.run)
    await refused("UPDATE runs SET result = $2, status = 'failed' WHERE id = $1", old.run, cleared)
    await refused(
        "UPDATE runs SET result = $2, finished_at = now() WHERE id = $1", old.run, cleared
    )
    # The one change that is let through.
    await superuser.execute("UPDATE runs SET result = $2 WHERE id = $1", old.run, cleared)
    assert (await held(superuser, old))["result"] == CLEARED


async def test_a_finished_tool_call_still_cannot_change_except_to_be_emptied_when_old(
    superuser: asyncpg.Connection,
) -> None:
    old, young = await seed(superuser, OLD), await seed(superuser, YOUNG)

    async def refused(statement: str, key: str) -> None:
        with pytest.raises(asyncpg.PostgresError) as error:
            async with superuser.transaction():
                await superuser.execute(statement, key)
        assert sqlstate(error.value) == CHECK, statement

    where = " WHERE idempotency_key = $1"
    await refused("UPDATE tool_effects SET output = ''" + where, young.effect)
    await refused("UPDATE tool_effects SET output = 'another answer'" + where, old.effect)
    await refused("UPDATE tool_effects SET output = '', is_error = true" + where, old.effect)
    await refused("UPDATE tool_effects SET output = '', untrusted = false" + where, old.effect)
    await refused("UPDATE tool_effects SET output = '', tool = 'mail.archive'" + where, old.effect)
    await refused("UPDATE tool_effects SET output = '', finished_at = now()" + where, old.effect)
    await superuser.execute("UPDATE tool_effects SET output = ''" + where, old.effect)
    assert (await held(superuser, old))["output"] == ""


async def test_the_job_sweeps_logs_counts_and_goes_on_after_a_failure(
    database: Database, superuser: asyncpg.Connection
) -> None:
    made = await seed(superuser, OLD)
    engine = create_engine(database.url("af_retention"), pool_size=1, max_overflow=0)
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    try:
        counts = await sweep(engine)
        assert counts["tasks.input"] >= 1
        assert (await held(superuser, made))["bodies"] == 0
        with structlog.testing.capture_logs() as logs:
            await keep_sweeping(engine, sleep=sleep, rounds=2)
        # A day between two sweeps, and none after the last one asked for.
        assert slept == [EVERY_S]
        assert [entry["event"] for entry in logs] == ["retention_swept", "retention_swept"]
        # Counts by kind. Nothing of a row.
        assert set(logs[0]["cleared"]) == set(counts)
        assert all(isinstance(count, int) for count in logs[0]["cleared"].values())
    finally:
        await engine.dispose()

    # A database that cannot be reached: the job says so and tries again soon.
    nowhere = create_engine("postgresql://af_retention:x@127.0.0.1:1/agent_factory")
    slept.clear()
    try:
        with structlog.testing.capture_logs() as logs:
            await keep_sweeping(nowhere, sleep=sleep, rounds=2)
    finally:
        await nowhere.dispose()
    assert slept == [AGAIN_AFTER_FAILURE_S]
    assert [entry["event"] for entry in logs] == ["retention_failed", "retention_failed"]


async def test_a_run_that_did_not_end_well_is_cleared_to_a_result_that_is_still_one(
    database: Database, superuser: asyncpg.Connection
) -> None:
    made = await seed(superuser, OLD, task_status="running")
    failed = RunResult(
        status=RunStatus.FAILED,
        reason="model_refused",
        detail="The model's own words about why.",
        usage=RunUsage(llm_calls=1),
        tainted=True,
    ).model_dump(mode="json")
    await superuser.execute(
        "UPDATE runs SET status = 'failed', finished_at = now() - $2::interval, result = $3"
        " WHERE id = $1",
        made.run,
        OLD,
        json.dumps(failed),
    )
    await superuser.execute("UPDATE tasks SET status = 'failed' WHERE id = $1", made.task)
    await swept(database)
    left = (await held(superuser, made))["result"]
    # It had no output, and has none now. Why it failed stays; what the model said goes.
    assert left == failed | {"detail": None}
    assert RunResult.model_validate(left).reason == "model_refused"


ITEM = (
    "INSERT INTO memory_items (id, space, kind, content, content_hash, source_kind, source_ref,"
    " created_by_agent, confidence, trust, embedding, embedding_model, embedding_dim, created_at,"
    " expires_at) VALUES ($1, $2::space, 'fact', 'A note.', sha256(convert_to('A note.', 'UTF8')),"
    " 'owner', 'ref', 'email.' || $2::text, 0.5, 'trusted', $3::vector, 'raw', $4,"
    " now() - interval '3 days', $5::timestamptz)"
)
FLOW = (
    "INSERT INTO mailbox_auth_flows (space, id, mailbox_id, state_hash, redirect_uri,"
    f" {seeds.ENVELOPE_COLUMNS}, created_at, expires_at) VALUES ($1, $2, 'personal_gmail', $3,"
    " 'http://127.0.0.1:53682', $4, $5, $6, $7, now() - $8::interval - interval '10 minutes',"
    " now() - $8::interval)"
)


async def test_a_sweep_deletes_what_has_expired_and_nothing_that_has_not(
    database: Database, superuser: asyncpg.Connection
) -> None:
    vector = "[" + ",".join(["0.1"] * EMBEDDING_DIM) + "]"

    async def item(space: Space, expires: str | None) -> uuid.UUID:
        made = uuid.uuid4()
        when = None if expires is None else await superuser.fetchval(f"SELECT now() + {expires}")
        await superuser.execute(ITEM, made, space.value, vector, EMBEDDING_DIM, when)
        return made

    async def flow(space: Space, ended: timedelta) -> uuid.UUID:
        made = uuid.uuid4()
        await superuser.execute(
            FLOW, space.value, made, os.urandom(32), *seeds.envelope_values(), ended
        )
        return made

    gone_items = [
        await item(Space.PERSONAL, "interval '-1 minute'"),
        await item(Space.SYNAPTION, "interval '-2 days'"),
    ]
    kept_items = [
        await item(Space.PERSONAL, "interval '1 hour'"),
        # No end at all is what most of memory has.
        await item(Space.SYNAPTION, None),
    ]
    gone_flows = [
        await flow(Space.PERSONAL, timedelta(days=1, minutes=1)),
        await flow(Space.SYNAPTION, timedelta(days=40)),
    ]
    # Over, and not yet a day ago: the row still says why a late answer is refused.
    kept_flows = [
        await flow(Space.PERSONAL, timedelta(hours=23)),
        await flow(Space.SYNAPTION, timedelta(minutes=-5)),
    ]

    counts = await swept(database)
    assert (counts["memory_items"], counts["mailbox_auth_flows"]) == (2, 2)

    async def left(table: str, ids: list[uuid.UUID]) -> int | None:
        return await superuser.fetchval(
            f"SELECT count(*) FROM {table} WHERE id = ANY($1::uuid[])",
            ids,
        )

    assert await left("memory_items", gone_items) == 0
    assert await left("memory_items", kept_items) == 2
    assert await left("mailbox_auth_flows", gone_flows) == 0
    assert await left("mailbox_auth_flows", kept_flows) == 2
    again = await swept(database)
    assert (again["memory_items"], again["mailbox_auth_flows"]) == (0, 0)


ENTRY = (
    f"INSERT INTO brain_entries (space, id, kind, areas, {seeds.ENVELOPE_COLUMNS}, created_at,"
    " retired_at) VALUES ($1, $2, 'preference', '{mail}', $3, $4, $5, $6,"
    " now() - interval '400 days', now() - $7::interval)"
)


async def test_a_sweep_deletes_an_entry_of_the_brain_thirty_days_after_it_was_taken_back(
    database: Database, superuser: asyncpg.Connection
) -> None:
    """Taking a line back is not deleting it: for 30 days it is there, sealed and in
    nothing. Then the sweep deletes it, which is the one way a row of the brain leaves.
    A line that stands is never touched, however long ago it was kept."""

    async def entry(space: Space, retired: timedelta | None) -> uuid.UUID:
        made = uuid.uuid4()
        await superuser.execute(ENTRY, space.value, made, *seeds.envelope_values(), retired)
        return made

    gone = [
        await entry(Space.PERSONAL, timedelta(days=30, minutes=1)),
        await entry(Space.SYNAPTION, timedelta(days=200)),
    ]
    kept = [
        await entry(Space.PERSONAL, timedelta(days=29, hours=23)),
        await entry(Space.SYNAPTION, timedelta(minutes=1)),
        # Kept more than a year ago and never taken back.
        await entry(Space.PERSONAL, None),
        await entry(Space.SYNAPTION, None),
    ]

    async def left(ids: list[uuid.UUID]) -> int | None:
        return await superuser.fetchval(
            "SELECT count(*) FROM brain_entries WHERE id = ANY($1::uuid[])", ids
        )

    assert (await swept(database))["brain_entries"] == 2
    assert (await left(gone), await left(kept)) == (0, 4)
    assert (await swept(database))["brain_entries"] == 0
    assert await left(kept) == 4


@pytest.mark.parametrize("part", ["retention_sweep_content", "retention_sweep_expired"])
async def test_the_part_of_the_sweep_that_was_renamed_is_nobodys_to_call(
    database: Database, part: str
) -> None:
    for role in ("af_retention", "af_personal", "af_gateway_personal"):
        conn = await database.connect(role)
        try:
            with pytest.raises(asyncpg.PostgresError) as error:
                await conn.fetch(f"SELECT * FROM {part}()")
            assert sqlstate(error.value) == DENIED
        finally:
            await conn.close()
