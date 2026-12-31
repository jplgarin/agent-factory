"""PLAN M4 in the database: who may decide an approval, how a run's progress is recorded
once, the journal of tool calls, and what the gateway's roles may see and do."""

import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from core.domain.approval import Approval, ApprovalStatus
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.step import Step, StepKind
from core.domain.task import Run, RunStatus, Task, TaskOrigin, TaskStatus
from db.approvals import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    decide_approval,
    expire_approval,
    get_approval,
    open_approval,
)
from db.engine import create_engine
from db.runs import RunRecordError, advance_run, begin_run, record_step, run_is_tainted
from db.tool_effects import (
    EffectConflictError,
    EffectState,
    StoredOutput,
    arguments_hash,
    claim_effect,
    finish_effect,
)
from tests.db import seeds
from tests.db.catalog import sqlstate
from tests.db.conftest import Database

NOW = datetime.now(UTC)
BUDGET = Budget(max_steps=4, max_tokens=1000, max_cost_usd=Decimal("0.1"), timeout_s=60)
OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
DENIED = "42501"


@pytest.fixture
async def worker(database: Database) -> AsyncIterator[asyncpg.Connection]:
    conn = await database.connect(OWN.db_role)
    yield conn
    await conn.close()


@pytest.fixture
async def gateway(database: Database) -> AsyncIterator[asyncpg.Connection]:
    conn = await database.connect(OWN.gateway_db_role)
    yield conn
    await conn.close()


@pytest.fixture
async def worker_engine(database: Database) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database.space_url(OWN))
    yield engine
    await engine.dispose()


@pytest.fixture
async def gateway_engine(database: Database) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database.gateway_url(OWN))
    yield engine
    await engine.dispose()


async def _pending(conn: asyncpg.Connection, space: Space = OWN, **columns: object) -> uuid.UUID:
    """A pending approval of `space`, written by that space's worker connection."""
    task_id = await seeds.task(conn, space)
    run_id = await seeds.run(conn, space, task_id)
    approval_id = uuid.uuid4()
    values: dict[str, object] = {
        "requested_at": NOW,
        "expires_at": NOW + timedelta(hours=24),
    } | columns
    await conn.execute(
        "INSERT INTO approvals (id, space, task_id, run_id, call_id, tool, payload, status,"
        " requested_at, expires_at) VALUES ($1, $2, $3, $4, 'c1', 'mail.send_draft', '{}',"
        " 'pending', $5, $6)",
        approval_id,
        space.value,
        task_id,
        run_id,
        values["requested_at"],
        values["expires_at"],
    )
    return approval_id


async def _status(conn: asyncpg.Connection, approval_id: uuid.UUID) -> str:
    return str(await conn.fetchval("SELECT status FROM approvals WHERE id = $1", approval_id))


async def _refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    """The SQLSTATE Postgres refused `sql` with, or None if it ran."""
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


# Approvals: a worker cannot approve or reject


async def test_a_worker_role_cannot_approve_or_reject(worker: asyncpg.Connection) -> None:
    """Every way a worker's role could turn a pending approval into a decided one."""
    approval_id = await _pending(worker)
    attempts = [
        ("SELECT approval_decide($1, true, 'worker')", approval_id),
        ("SELECT approval_decide($1, false, 'worker')", approval_id),
        (
            "UPDATE approvals SET status = 'approved', decided_by = 'w', decided_at = now()"
            " WHERE id = $1",
            approval_id,
        ),
        (
            "UPDATE approvals SET status = 'rejected', decided_by = 'w', decided_at = now()"
            " WHERE id = $1",
            approval_id,
        ),
        ("UPDATE approvals SET payload = '{}' WHERE id = $1", approval_id),
        ("DELETE FROM approvals WHERE id = $1", approval_id),
    ]
    for sql, argument in attempts:
        assert await _refused(worker, sql, argument) == DENIED, sql
    assert await _status(worker, approval_id) == "pending"


@pytest.mark.parametrize("status", ["approved", "rejected", "expired"])
async def test_a_worker_role_cannot_open_an_approval_that_is_already_resolved(
    worker: asyncpg.Connection, status: str
) -> None:
    task_id = await seeds.task(worker, OWN)
    run_id = await seeds.run(worker, OWN, task_id)
    decided_by = None if status == "expired" else "worker"
    refused = await _refused(
        worker,
        "INSERT INTO approvals (id, space, task_id, run_id, call_id, tool, payload, status,"
        " requested_at, expires_at, decided_by, decided_at) VALUES ($1, 'personal', $2, $3,"
        " 'c1', 'mail.send_draft', '{}', $4, now(), now() + interval '1 day', $5, now())",
        uuid.uuid4(),
        task_id,
        run_id,
        status,
        decided_by,
    )
    assert refused == DENIED


async def test_no_role_but_the_gateways_can_call_the_decision(
    database: Database, superuser: asyncpg.Connection
) -> None:
    allowed = {
        row["rolname"]
        for row in await superuser.fetch(
            "SELECT rolname FROM pg_roles WHERE NOT rolsuper AND has_function_privilege("
            "rolname, 'approval_decide(uuid, boolean, text)', 'EXECUTE')"
        )
    }
    # af_owner owns the function. It is the migration role and no process runs as it.
    assert allowed == {"af_owner", "af_gateway_personal", "af_gateway_synaption"}
    assert not await superuser.fetchval(
        "SELECT has_function_privilege('public', 'approval_decide(uuid, boolean, text)', 'EXECUTE')"
    )
    owner = await database.connect("af_owner")
    try:
        # The owner belongs to no space, so even it cannot decide through the function.
        assert await _refused(owner, "SELECT approval_decide($1, true, 'x')", uuid.uuid4()) == (
            DENIED
        )
    finally:
        await owner.close()


# Approvals: the gateway decides


@pytest.mark.parametrize(("approved", "status"), [(True, "approved"), (False, "rejected")])
async def test_the_gateway_role_records_the_owners_decision(
    worker: asyncpg.Connection, gateway_engine: AsyncEngine, approved: bool, status: str
) -> None:
    approval_id = await _pending(worker)
    async with gateway_engine.begin() as conn:
        result = await decide_approval(conn, approval_id, approved=approved, decided_by="owner")
    assert result.value == status
    row = await worker.fetchrow(
        "SELECT status, decided_by, decided_at FROM approvals WHERE id = $1", approval_id
    )
    assert row is not None
    assert (row["status"], row["decided_by"]) == (status, "owner")
    assert abs((row["decided_at"] - datetime.now(UTC)).total_seconds()) < 30


async def test_deciding_twice_the_same_way_is_harmless_and_the_other_way_is_refused(
    worker: asyncpg.Connection, gateway_engine: AsyncEngine
) -> None:
    approval_id = await _pending(worker)
    async with gateway_engine.begin() as conn:
        await decide_approval(conn, approval_id, approved=True, decided_by="owner")
    first = await worker.fetchval("SELECT decided_at FROM approvals WHERE id = $1", approval_id)
    async with gateway_engine.begin() as conn:
        again = await decide_approval(conn, approval_id, approved=True, decided_by="someone")
    assert again is ApprovalStatus.APPROVED
    row = await worker.fetchrow(
        "SELECT decided_by, decided_at FROM approvals WHERE id = $1", approval_id
    )
    assert row is not None
    assert (row["decided_by"], row["decided_at"]) == ("owner", first)
    with pytest.raises(ApprovalConflictError, match="already approved"):
        async with gateway_engine.begin() as conn:
            await decide_approval(conn, approval_id, approved=False, decided_by="owner")
    assert await _status(worker, approval_id) == "approved"


async def test_an_approval_past_its_time_cannot_be_decided(
    worker: asyncpg.Connection, gateway_engine: AsyncEngine
) -> None:
    approval_id = await _pending(
        worker, requested_at=NOW - timedelta(hours=25), expires_at=NOW - timedelta(hours=1)
    )
    with pytest.raises(ApprovalConflictError, match="expired"):
        async with gateway_engine.begin() as conn:
            await decide_approval(conn, approval_id, approved=True, decided_by="owner")
    assert await _status(worker, approval_id) == "pending"


@pytest.mark.parametrize("decided_by", ["", "   ", "x" * 201])
async def test_a_decision_names_who_made_it(
    worker: asyncpg.Connection, gateway_engine: AsyncEngine, decided_by: str
) -> None:
    approval_id = await _pending(worker)
    with pytest.raises(IntegrityError, match="names who made it"):
        async with gateway_engine.begin() as conn:
            await decide_approval(conn, approval_id, approved=True, decided_by=decided_by)


async def test_the_gateway_of_one_space_cannot_decide_for_the_other(
    database: Database, gateway_engine: AsyncEngine
) -> None:
    other_worker = await database.connect(OTHER.db_role)
    try:
        approval_id = await _pending(other_worker, OTHER)
        with pytest.raises(ApprovalNotFoundError):
            async with gateway_engine.begin() as conn:
                await decide_approval(conn, approval_id, approved=True, decided_by="owner")
        async with gateway_engine.connect() as conn:
            assert await get_approval(conn, OTHER, approval_id) is None
        assert await _status(other_worker, approval_id) == "pending"
    finally:
        await other_worker.close()
    with pytest.raises(ApprovalNotFoundError):
        async with gateway_engine.begin() as conn:
            await decide_approval(conn, uuid.uuid4(), approved=True, decided_by="owner")


async def test_the_gateway_role_cannot_write_approvals_directly(
    worker: asyncpg.Connection, gateway: asyncpg.Connection
) -> None:
    approval_id = await _pending(worker)
    for sql in (
        "UPDATE approvals SET status = 'approved', decided_by = 'g', decided_at = now()"
        " WHERE id = $1",
        "DELETE FROM approvals WHERE id = $1",
        "SELECT approval_expire($1)",
    ):
        assert await _refused(gateway, sql, approval_id) == DENIED, sql
    assert await _status(worker, approval_id) == "pending"


# Approvals: expiry


async def test_a_worker_lets_a_pending_approval_expire(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    approval_id = await _pending(worker)
    async with worker_engine.begin() as conn:
        assert await expire_approval(conn, approval_id) is ApprovalStatus.EXPIRED
        assert await expire_approval(conn, approval_id) is ApprovalStatus.EXPIRED
    row = await worker.fetchrow(
        "SELECT status, decided_by, decided_at FROM approvals WHERE id = $1", approval_id
    )
    assert row is not None
    assert (row["status"], row["decided_by"]) == ("expired", None)
    assert row["decided_at"] is not None


async def test_expiry_does_not_undo_a_decision(
    worker: asyncpg.Connection, worker_engine: AsyncEngine, gateway_engine: AsyncEngine
) -> None:
    approval_id = await _pending(worker)
    async with gateway_engine.begin() as conn:
        await decide_approval(conn, approval_id, approved=True, decided_by="owner")
    async with worker_engine.begin() as conn:
        assert await expire_approval(conn, approval_id) is ApprovalStatus.APPROVED
    assert await _status(worker, approval_id) == "approved"
    expired = await _pending(worker)
    async with worker_engine.begin() as conn:
        await expire_approval(conn, expired)
    with pytest.raises(ApprovalConflictError, match="already expired"):
        async with gateway_engine.begin() as conn:
            await decide_approval(conn, expired, approved=True, decided_by="owner")


async def test_a_worker_cannot_expire_an_approval_of_the_other_space(
    database: Database, worker_engine: AsyncEngine
) -> None:
    other_worker = await database.connect(OTHER.db_role)
    try:
        approval_id = await _pending(other_worker, OTHER)
        with pytest.raises(ApprovalNotFoundError):
            async with worker_engine.begin() as conn:
                await expire_approval(conn, approval_id)
        assert await _status(other_worker, approval_id) == "pending"
    finally:
        await other_worker.close()


async def test_opening_an_approval_twice_keeps_the_first(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    task_id = await seeds.task(worker, OWN)
    run_id = await seeds.run(worker, OWN, task_id)
    first = Approval.request(
        space=OWN, task_id=task_id, run_id=run_id, payload={"tool": "mail.send_draft"}, at=NOW
    )
    # The same approval as a retried activity sends it, with another payload by mistake.
    again = first.model_copy(update={"payload": {"tool": "mail.purge"}})
    async with worker_engine.begin() as conn:
        await open_approval(conn, first, call_id="c1", tool="mail.send_draft")
        await open_approval(conn, again, call_id="c1", tool="mail.purge")
        found = await get_approval(conn, OWN, first.id)
        assert found is not None
        assert found.approval == first
        assert (found.call_id, found.tool) == ("c1", "mail.send_draft")
        assert await get_approval(conn, OTHER, first.id) is None
        assert await get_approval(conn, OWN, uuid.uuid4()) is None
    decided = first.decide(approved=True, by="owner", at=NOW + timedelta(minutes=1))
    with pytest.raises(ValueError, match="opened as pending"):
        async with worker_engine.begin() as conn:
            await open_approval(conn, decided, call_id="c3", tool="mail.send_draft")


# Runs


def _task(agent: str = "email.personal", **more: object) -> Task:
    data: dict[str, object] = {
        "space": OWN,
        "origin": TaskOrigin.API,
        "requested_by": "owner",
        "agent_id": agent,
        "input": {"objective": "synthetic"},
        "budget": BUDGET,
        "created_at": NOW,
    }
    return Task.model_validate(data | more)


def _run(task: Task, **more: object) -> Run:
    data: dict[str, object] = {
        "space": task.space,
        "task_id": task.id,
        "agent_id": task.agent_id,
        "started_at": NOW,
    }
    return Run.model_validate(data | more)


async def test_beginning_a_run_twice_writes_it_once(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    task = _task()
    run = _run(task)
    async with worker_engine.begin() as conn:
        assert await begin_run(conn, task, run) is True
    async with worker_engine.begin() as conn:
        assert await begin_run(conn, task, run) is False
    assert await worker.fetchval("SELECT count(*) FROM runs WHERE task_id = $1", task.id) == 1
    row = await worker.fetchrow("SELECT status, budget FROM tasks WHERE id = $1", task.id)
    assert row is not None
    assert row["status"] == "running"
    assert '"max_cost_usd": "0.1"' in row["budget"]


async def test_a_delegated_task_is_stored_with_its_parent(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    parent = _task()
    child = _task(origin=TaskOrigin.AGENT, parent_task_id=parent.id, requested_by="email.personal")
    async with worker_engine.begin() as conn:
        await begin_run(conn, parent, _run(parent))
        assert await begin_run(conn, child, _run(child, tainted=True)) is True
    assert await worker.fetchval("SELECT parent_task_id FROM tasks WHERE id = $1", child.id) == (
        parent.id
    )
    assert await worker.fetchval("SELECT tainted FROM runs WHERE task_id = $1", child.id) is True


async def test_a_run_begins_on_the_task_the_gateway_took_in(
    gateway: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    task = _task()
    await gateway.execute(
        "INSERT INTO tasks (id, space, origin, requested_by, agent_id, input, priority, budget,"
        " status) VALUES ($1, 'personal', 'api', 'owner', $2, '{}', 'normal', $3, 'pending')",
        task.id,
        task.agent_id,
        seeds.BUDGET,
    )
    async with worker_engine.begin() as conn:
        assert await begin_run(conn, task, _run(task)) is False
    assert await gateway.fetchval("SELECT status FROM tasks WHERE id = $1", task.id) == "running"
    other_agent = _task("orchestrator.personal", id=task.id)
    with pytest.raises(RunRecordError, match=r"not a task of orchestrator\.personal"):
        async with worker_engine.begin() as conn:
            await begin_run(conn, other_agent, _run(other_agent))


async def test_a_run_must_belong_to_its_task(worker_engine: AsyncEngine) -> None:
    task = _task()
    with pytest.raises(RunRecordError, match="does not belong"):
        async with worker_engine.begin() as conn:
            await begin_run(conn, task, _run(task, task_id=uuid.uuid4()))


async def test_each_transition_of_a_run_is_recorded_once_and_in_order(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    run_id = await seeds.run(worker, OWN)
    async with worker_engine.begin() as conn:
        assert await advance_run(conn, space=OWN, run_id=run_id, seq=1, tainted=False) is True
        assert await run_is_tainted(conn, OWN, run_id) is False
        # The same transition again, as a retried activity sends it: nothing changes.
        assert await advance_run(conn, space=OWN, run_id=run_id, seq=1, tainted=True) is False
        assert await run_is_tainted(conn, OWN, run_id) is False
        assert await advance_run(conn, space=OWN, run_id=run_id, seq=2, tainted=True) is True
        assert await run_is_tainted(conn, OWN, run_id) is True
        # Taint stays once it is set.
        assert await advance_run(conn, space=OWN, run_id=run_id, seq=3, tainted=False) is True
        assert await run_is_tainted(conn, OWN, run_id) is True
    with pytest.raises(RunRecordError, match="is at transition 3, cannot record 5"):
        async with worker_engine.begin() as conn:
            await advance_run(conn, space=OWN, run_id=run_id, seq=5, tainted=False)
    with pytest.raises(RunRecordError, match="no run"):
        async with worker_engine.begin() as conn:
            await advance_run(conn, space=OTHER, run_id=run_id, seq=4, tainted=False)
    with pytest.raises(RunRecordError, match="no run"):
        async with worker_engine.connect() as conn:
            await run_is_tainted(conn, OWN, uuid.uuid4())


async def test_a_finished_run_keeps_its_result(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    run_id = await seeds.run(worker, OWN)
    result = {"status": "done", "output": {"answer": 42}}
    async with worker_engine.begin() as conn:
        done = (RunStatus.DONE, NOW, result)
        assert await advance_run(
            conn, space=OWN, run_id=run_id, seq=1, tainted=False, finished=done
        )
    row = await worker.fetchrow(
        "SELECT status, finished_at, result FROM runs WHERE id = $1", run_id
    )
    assert row is not None
    assert (row["status"], row["finished_at"]) == ("done", NOW)
    assert '"answer": 42' in row["result"]
    with pytest.raises(IntegrityError, match="has finished and cannot change"):
        async with worker_engine.begin() as conn:
            await advance_run(conn, space=OWN, run_id=run_id, seq=2, tainted=False)
    for sql in (
        "UPDATE runs SET result = '{}' WHERE id = $1",
        "UPDATE runs SET status = 'failed' WHERE id = $1",
    ):
        assert await _refused(worker, sql, run_id) == "23514", sql


async def test_the_database_refuses_progress_out_of_order(worker: asyncpg.Connection) -> None:
    run_id = await seeds.run(worker, OWN)
    assert await _refused(worker, "UPDATE runs SET transition_seq = 2 WHERE id = $1", run_id) == (
        "23514"
    )
    await worker.execute("UPDATE runs SET transition_seq = 1 WHERE id = $1", run_id)
    assert await _refused(worker, "UPDATE runs SET transition_seq = 0 WHERE id = $1", run_id) == (
        "23514"
    )
    assert await _refused(
        worker, "UPDATE runs SET status = 'done', finished_at = now() WHERE id = $1", run_id
    ) == ("23514")


async def test_a_worker_can_change_only_the_progress_of_runs_and_tasks(
    worker: asyncpg.Connection,
) -> None:
    task_id = await seeds.task(worker, OWN)
    run_id = await seeds.run(worker, OWN, task_id)
    for sql, row_id in (
        ("UPDATE runs SET agent_id = 'orchestrator.personal' WHERE id = $1", run_id),
        ("UPDATE runs SET started_at = now() WHERE id = $1", run_id),
        ("UPDATE tasks SET input = '{}' WHERE id = $1", task_id),
        ("UPDATE tasks SET budget = '{}' WHERE id = $1", task_id),
        ("UPDATE tasks SET agent_id = 'orchestrator.personal' WHERE id = $1", task_id),
        ("UPDATE tasks SET requested_by = 'someone' WHERE id = $1", task_id),
        ("DELETE FROM runs WHERE id = $1", run_id),
        ("DELETE FROM tasks WHERE id = $1", task_id),
    ):
        assert await _refused(worker, sql, row_id) == DENIED, sql
    assert await _refused(worker, "UPDATE tasks SET status = 'running' WHERE id = $1", task_id) is (
        None
    )


async def test_a_step_is_stored_once(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    run_id = await seeds.run(worker, OWN)

    def step(name: str) -> Step:
        return Step(
            space=OWN,
            run_id=run_id,
            step_no=0,
            kind=StepKind.LLM,
            name=name,
            model="test-model",
            prompt_version="1.0.0",
            input={"request_sha256": "0" * 64},
            output={"stop_reason": "end_turn"},
            input_tokens=100,
            output_tokens=20,
            cost_usd=Decimal("0.0003"),
            latency_ms=1200,
            created_at=NOW,
        )

    async with worker_engine.begin() as conn:
        await record_step(conn, step("act"))
        await record_step(conn, step("a retry of the same step"))
    rows = await worker.fetch("SELECT name, cost_usd FROM steps WHERE run_id = $1", run_id)
    assert [(r["name"], r["cost_usd"]) for r in rows] == [("act", Decimal("0.000300"))]


# The journal of tool calls


def _claim_args(run_id: uuid.UUID, key: str | None = None, arguments: str = "{}") -> dict[str, Any]:
    return {
        "space": OWN,
        "key": key or f"{run_id}:0:mail.search",
        "run_id": run_id,
        "step_no": 0,
        "tool": "mail.search",
        "arguments_sha256": arguments_hash(arguments),
    }


async def test_a_tool_call_is_journalled_before_and_after(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    run_id = await seeds.run(worker, OWN)
    whole = hashlib.sha256(b"whole output").hexdigest()
    answer = StoredOutput("found 3", False, None, True, 5000, whole)
    async with worker_engine.begin() as conn:
        assert (await claim_effect(conn, **_claim_args(run_id))).state is EffectState.NEW
    async with worker_engine.begin() as conn:
        # A second attempt finds the intent and no answer: the tool may or may not have run.
        claim = await claim_effect(conn, **_claim_args(run_id))
        assert (claim.state, claim.stored) == (EffectState.STARTED, None)
        await finish_effect(conn, space=OWN, key=_claim_args(run_id)["key"], result=answer)
    async with worker_engine.begin() as conn:
        claim = await claim_effect(conn, **_claim_args(run_id))
        assert (claim.state, claim.stored) == (EffectState.FINISHED, answer)
        # The first answer stands.
        other = StoredOutput("something else", True, "tool_error", False, None, None)
        await finish_effect(conn, space=OWN, key=_claim_args(run_id)["key"], result=other)
        assert (await claim_effect(conn, **_claim_args(run_id))).stored == answer


async def test_a_journal_entry_that_is_finished_cannot_change(worker: asyncpg.Connection) -> None:
    key = await seeds.tool_effect(worker, OWN)
    finish = (
        "UPDATE tool_effects SET status = 'finished', output = $2, is_error = false,"
        " untrusted = false, finished_at = now() WHERE idempotency_key = $1"
    )
    assert await _refused(worker, finish, key, "first") is None
    assert await _refused(worker, finish, key, "second") == "23514"
    assert await _refused(
        worker, "UPDATE tool_effects SET output = 'x' WHERE idempotency_key = $1", key
    ) == ("23514")
    assert await _refused(worker, "DELETE FROM tool_effects WHERE idempotency_key = $1", key) == (
        DENIED
    )
    # The intent itself is not rewritable either: only the answer columns can be set.
    other = await seeds.tool_effect(worker, OWN)
    assert await _refused(
        worker, "UPDATE tool_effects SET tool = 'mail.send_draft' WHERE idempotency_key = $1", other
    ) == (DENIED)


async def test_an_idempotency_key_belongs_to_one_call(
    worker: asyncpg.Connection, worker_engine: AsyncEngine
) -> None:
    run_id = await seeds.run(worker, OWN)
    other_run = await seeds.run(worker, OWN)
    key = f"{run_id}:0:mail.search"
    async with worker_engine.begin() as conn:
        await claim_effect(conn, **_claim_args(run_id))
    for changed in (
        _claim_args(run_id, arguments='{"query":"other"}'),
        _claim_args(other_run, key=key),
        {**_claim_args(run_id), "tool": "mail.send_draft"},
    ):
        with pytest.raises(EffectConflictError, match="belongs to another call"):
            async with worker_engine.begin() as conn:
                await claim_effect(conn, **changed)


# The gateway's roles


async def test_the_gateway_role_reads_only_its_own_space(
    database: Database, worker: asyncpg.Connection, gateway: asyncpg.Connection
) -> None:
    other_worker = await database.connect(OTHER.db_role)
    try:
        for conn, space in ((worker, OWN), (other_worker, OTHER)):
            await seeds.step(conn, space)
            await seeds.approval(conn, space)
            await seeds.audit_event(conn, space)
    finally:
        await other_worker.close()
    for table in ("tasks", "runs", "steps", "approvals", "audit_events", "audit_chain_heads"):
        spaces = {r["space"] for r in await gateway.fetch(f"SELECT DISTINCT space FROM {table}")}
        assert spaces == {"personal"}, table


@pytest.mark.parametrize(
    "table", ["memory_items", "memory_episodes", "message_content", "tool_effects"]
)
async def test_the_gateway_role_has_no_access_to_what_only_workers_need(
    gateway: asyncpg.Connection, table: str
) -> None:
    assert await _refused(gateway, f"SELECT 1 FROM {table} LIMIT 1") == DENIED


async def test_the_gateway_role_takes_in_only_new_tasks_of_the_owner_in_its_space(
    gateway: asyncpg.Connection,
) -> None:
    insert = (
        "INSERT INTO tasks (id, space, origin, requested_by, agent_id, input, priority, budget,"
        " status) VALUES ($1, $2, $3, 'owner', $4, '{}', 'normal', $5, $6)"
    )

    async def take_in(space: str, origin: str, status: str) -> str | None:
        agent = f"email.{space}"
        return await _refused(
            gateway, insert, uuid.uuid4(), space, origin, agent, seeds.BUDGET, status
        )

    assert await take_in("personal", "api", "pending") is None
    assert await take_in("synaption", "api", "pending") == DENIED
    assert await take_in("personal", "schedule", "pending") == DENIED
    assert await take_in("personal", "api", "running") == DENIED
    assert await take_in("personal", "api", "succeeded") == DENIED
    task_id = await gateway.fetchval("SELECT id FROM tasks LIMIT 1")
    for sql in (
        "UPDATE tasks SET status = 'succeeded' WHERE id = $1",
        "UPDATE tasks SET input = '{}' WHERE id = $1",
        "DELETE FROM tasks WHERE id = $1",
    ):
        assert await _refused(gateway, sql, task_id) == DENIED, sql
    # A task cannot be given a parent by the gateway: that column is not granted.
    assert await _refused(
        gateway,
        "INSERT INTO tasks (id, space, origin, requested_by, agent_id, input, priority, budget,"
        " status, parent_task_id) VALUES ($1, 'personal', 'agent', 'owner', 'email.personal',"
        " '{}', 'normal', $2, 'pending', $3)",
        uuid.uuid4(),
        seeds.BUDGET,
        task_id,
    ) == (DENIED)


async def test_the_gateway_role_cannot_write_runs_or_steps(
    worker: asyncpg.Connection, gateway: asyncpg.Connection
) -> None:
    run_id = await seeds.run(worker, OWN)
    for sql in (
        "UPDATE runs SET tainted = true WHERE id = $1",
        "UPDATE runs SET status = 'done', finished_at = now(), result = '{}' WHERE id = $1",
        "DELETE FROM runs WHERE id = $1",
        "INSERT INTO steps (id, space, run_id, step_no, kind, name, input, input_tokens,"
        " output_tokens, cost_usd, latency_ms) VALUES (gen_random_uuid(), 'personal', $1, 0,"
        " 'tool', 'x', '{}', 0, 0, 0, 0)",
    ):
        assert await _refused(gateway, sql, run_id) == DENIED, sql


async def test_the_gateway_role_appends_to_its_own_audit_chain_only(
    gateway: asyncpg.Connection,
) -> None:
    append = (
        "INSERT INTO audit_events (space, event_type, actor, payload)"
        " VALUES ($1, 'approval', 'owner', '{}')"
    )
    head = "SELECT seq FROM audit_chain_heads"
    before = int(str(await gateway.fetchval(head)))
    assert await _refused(gateway, append, "personal") is None
    assert await gateway.fetchval(head) == before + 1
    assert await _refused(gateway, append, "synaption") == DENIED
    assert await _refused(gateway, "UPDATE audit_events SET actor = 'x'") == DENIED
    assert await _refused(gateway, "DELETE FROM audit_events") == DENIED


async def test_every_policy_of_a_gateway_role_names_its_own_space(
    superuser: asyncpg.Connection,
) -> None:
    for space in Space:
        policies = await superuser.fetch(
            "SELECT tablename, cmd, qual, with_check FROM pg_policies"
            " WHERE schemaname = 'public' AND $1 = ANY(roles)",
            space.gateway_db_role,
        )
        assert {p["tablename"] for p in policies} == {
            "tasks",
            "runs",
            "steps",
            "approvals",
            "audit_events",
            "audit_chain_heads",
            "agent_pauses",
            # Written by the gateway and never read by it (docs/MAIL_SENDING.md).
            "mail_send_orders",
            # The same, for a change to the owner's brain (docs/BRAIN.md).
            "brain_orders",
        }
        assert {p["cmd"] for p in policies} == {"SELECT", "INSERT"}
        own = f"'{space.value}'::space"
        for policy in policies:
            for expression in (policy["qual"], policy["with_check"]):
                assert expression is None or own in expression, policy


async def test_a_dbapi_error_that_is_not_about_the_approval_passes_through(
    worker_engine: AsyncEngine,
) -> None:
    """A worker calling the decision gets the database's refusal, not a 'not found'."""
    with pytest.raises(DBAPIError, match="permission denied for function approval_decide"):
        async with worker_engine.begin() as conn:
            await decide_approval(conn, uuid.uuid4(), approved=True, decided_by="worker")
    assert TaskStatus.WAITING_APPROVAL.value == "waiting_approval"
