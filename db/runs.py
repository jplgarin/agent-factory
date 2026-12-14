"""What a worker writes about tasks and runs (PLAN M4). Every function runs inside the
caller's transaction and is safe to repeat: an activity that is retried writes nothing twice.

The connection logs in as one space's role, so row-level security scopes every statement;
the explicit `space` predicates are a second check.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.approval import ApprovalStatus
from core.domain.space import Space
from core.domain.step import Step, StepKind
from core.domain.task import Run, RunStatus, Task, TaskStatus
from db.models import ApprovalRow, RunRow, StepRow, TaskRow

TASK_STATUS_OF = {
    RunStatus.DONE: TaskStatus.SUCCEEDED,
    RunStatus.ESCALATED: TaskStatus.ESCALATED,
    RunStatus.FAILED: TaskStatus.FAILED,
    RunStatus.BUDGET_EXCEEDED: TaskStatus.BUDGET_EXCEEDED,
}


class RunRecordError(Exception):
    """What is being written does not fit what is stored: a bug in the caller."""


def _json(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


async def begin_run(conn: AsyncConnection, task: Task, run: Run) -> bool:
    """Store the task if it is not there yet, store the run, and mark the task as running.

    Returns whether this call created the task. A task the gateway took in already exists;
    it must then be for the same agent."""
    if run.space is not task.space or run.task_id != task.id or run.agent_id != task.agent_id:
        raise RunRecordError("the run does not belong to the task")
    inserted = await conn.execute(
        insert(TaskRow)
        .values(
            id=task.id,
            space=task.space,
            origin=task.origin,
            requested_by=task.requested_by,
            agent_id=task.agent_id,
            input=task.input,
            priority=task.priority,
            budget=_json(task.budget.model_dump(mode="json")),
            status=TaskStatus.PENDING,
            parent_task_id=task.parent_task_id,
        )
        .on_conflict_do_nothing()
        .returning(TaskRow.id)
    )
    created = inserted.one_or_none() is not None
    stored = (
        await conn.execute(
            select(TaskRow.agent_id).where(TaskRow.space == task.space, TaskRow.id == task.id)
        )
    ).one_or_none()
    if stored is None or stored.agent_id != task.agent_id:
        raise RunRecordError(f"task {task.id} is not a task of {task.agent_id}")
    await conn.execute(
        insert(RunRow)
        .values(
            id=run.id,
            space=run.space,
            task_id=run.task_id,
            agent_id=run.agent_id,
            status=RunStatus.RUNNING,
            started_at=run.started_at,
            tainted=run.tainted,
        )
        .on_conflict_do_nothing()
    )
    await set_task_status(conn, task.space, task.id, TaskStatus.RUNNING)
    return created


async def set_task_status(
    conn: AsyncConnection, space: Space, task_id: UUID, status: TaskStatus
) -> None:
    await conn.execute(
        update(TaskRow)
        .where(TaskRow.space == space, TaskRow.id == task_id)
        .values(status=status, updated_at=func.now())
    )


async def advance_run(
    conn: AsyncConnection,
    *,
    space: Space,
    run_id: UUID,
    seq: int,
    tainted: bool,
    finished: tuple[RunStatus, datetime, dict[str, JsonValue]] | None = None,
) -> bool:
    """Record transition number `seq` of a run: move its counter from `seq - 1` to `seq`.

    Returns False, having changed nothing, if that transition was already recorded. The
    caller writes everything else of the transition only when this returns True, in the
    same transaction, so a transition is recorded once however often it is retried.
    """
    values: dict[str, Any] = {"transition_seq": seq}
    if tainted:
        values["tainted"] = True
    if finished is not None:
        status, at, result = finished
        values |= {"status": status, "finished_at": at, "result": result}
    moved = await conn.execute(
        update(RunRow)
        .where(RunRow.space == space, RunRow.id == run_id, RunRow.transition_seq == seq - 1)
        .values(**values)
        .returning(RunRow.id)
    )
    if moved.one_or_none() is not None:
        return True
    recorded = (
        await conn.execute(
            select(RunRow.transition_seq).where(RunRow.space == space, RunRow.id == run_id)
        )
    ).scalar_one_or_none()
    if recorded is None:
        raise RunRecordError(f"no run {run_id} in space {space.value}")
    if recorded < seq:
        raise RunRecordError(f"run {run_id} is at transition {recorded}, cannot record {seq}")
    return False


async def run_is_tainted(conn: AsyncConnection, space: Space, run_id: UUID) -> bool:
    tainted = (
        await conn.execute(select(RunRow.tainted).where(RunRow.space == space, RunRow.id == run_id))
    ).scalar_one_or_none()
    if tainted is None:
        raise RunRecordError(f"no run {run_id} in space {space.value}")
    return bool(tainted)


async def record_step(conn: AsyncConnection, step: Step) -> None:
    """Store one model call or tool call. A step is written once per run and step number."""
    await conn.execute(
        insert(StepRow)
        .values(
            id=step.id,
            space=step.space,
            run_id=step.run_id,
            step_no=step.step_no,
            kind=step.kind,
            name=step.name,
            model=step.model,
            prompt_version=step.prompt_version,
            input=step.input,
            output=step.output,
            input_tokens=step.input_tokens,
            output_tokens=step.output_tokens,
            cost_usd=step.cost_usd,
            latency_ms=step.latency_ms,
        )
        .on_conflict_do_nothing()
    )


@dataclass(frozen=True)
class UnderWay:
    """A run the database still shows as running."""

    run_id: UUID
    task_id: UUID
    transition_seq: int
    tainted: bool


@dataclass(frozen=True)
class Spent:
    """What the recorded steps of a run add up to."""

    llm_calls: int
    tool_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


async def runs_under_way(
    conn: AsyncConnection, space: Space, *, started_before: datetime, limit: int
) -> list[UnderWay]:
    """The runs of the space that began before `started_before` and have not ended, the
    oldest first."""
    rows = await conn.execute(
        select(RunRow.id, RunRow.task_id, RunRow.transition_seq, RunRow.tainted)
        .where(
            RunRow.space == space,
            RunRow.status == RunStatus.RUNNING,
            RunRow.started_at < started_before,
        )
        .order_by(RunRow.started_at, RunRow.id)
        .limit(limit)
    )
    return [UnderWay(*row) for row in rows]


async def spent_by(conn: AsyncConnection, space: Space, run_id: UUID) -> Spent:
    """What a run spent, from its recorded steps. For a run that ended without saying."""

    def count(kind: StepKind) -> Any:
        return func.coalesce(func.sum(case((StepRow.kind == kind, 1), else_=0)), 0)

    row = (
        await conn.execute(
            select(
                count(StepKind.LLM),
                count(StepKind.TOOL),
                func.coalesce(func.sum(StepRow.input_tokens), 0),
                func.coalesce(func.sum(StepRow.output_tokens), 0),
                func.coalesce(func.sum(StepRow.cost_usd), 0),
            ).where(StepRow.space == space, StepRow.run_id == run_id)
        )
    ).one()
    return Spent(int(row[0]), int(row[1]), int(row[2]), int(row[3]), Decimal(row[4]))


async def expire_approvals_of(conn: AsyncConnection, space: Space, run_id: UUID) -> int:
    """Let every approval a run still waits for expire: nobody is left to act on the
    owner's answer. The database's own function does it, and it can only turn pending
    into expired."""
    pending = (
        await conn.execute(
            select(ApprovalRow.id).where(
                ApprovalRow.space == space,
                ApprovalRow.run_id == run_id,
                ApprovalRow.status == ApprovalStatus.PENDING,
            )
        )
    ).scalars()
    expired = 0
    for approval_id in pending.all():
        await conn.execute(text("SELECT approval_expire(:id)"), {"id": approval_id})
        expired += 1
    return expired
