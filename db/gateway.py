"""What the gateway reads and writes for the owner (SPEC 4.6, 4.7, PLAN M4b).

Every function runs on a connection of one space's gateway role. That role sees only its own
space, may insert a pending task of the owner, may append to the audit log, and is the only
role that can record a decision on an approval (docs/DATABASE.md).
"""

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from core.audit.chain import AuditEventDraft, AuditEventType
from core.domain.approval import ApprovalStatus
from core.domain.space import Space
from core.domain.step import StepKind
from core.domain.task import RunStatus, Task, TaskOrigin, TaskStatus
from db import approvals
from db.approvals import ApprovalNotFoundError, ApprovalRecord, decide_approval, get_approval
from db.audit import append_event
from db.models import ApprovalRow, AuditEventRow, RunRow, StepRow, TaskRow
from db.pauses import ALL_AGENTS, pause_states, set_pause

OWNER = "owner"
MAX_LISTED = 200


class _View(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RunView(_View):
    run_id: UUID
    status: RunStatus
    tainted: bool
    started_at: datetime
    finished_at: datetime | None
    result: dict[str, JsonValue] | None


class TaskView(_View):
    task_id: UUID
    space: Space
    agent_id: str
    origin: TaskOrigin
    requested_by: str
    status: TaskStatus
    created_at: datetime
    brief: dict[str, JsonValue]
    parent_task_id: UUID | None
    run: RunView | None


class ApprovalView(_View):
    approval_id: UUID
    task_id: UUID
    run_id: UUID
    tool: str
    # Exactly what the agent asked to do: the agent, the tool and its arguments.
    payload: dict[str, JsonValue]
    status: ApprovalStatus
    requested_at: datetime
    expires_at: datetime
    decided_by: str | None
    decided_at: datetime | None


class TimelineEvent(_View):
    seq: int
    occurred_at: datetime
    event_type: str
    actor: str
    payload: dict[str, JsonValue]


class StepView(_View):
    step_no: int
    kind: StepKind
    name: str
    model: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    latency_ms: int
    created_at: datetime
    input: dict[str, JsonValue]
    output: dict[str, JsonValue] | None


class Timeline(_View):
    """Everything on record about one run, oldest first (SPEC 4.7)."""

    task_id: UUID
    agent_id: str
    run: RunView
    events: tuple[TimelineEvent, ...]
    steps: tuple[StepView, ...]


class PauseView(_View):
    space: Space
    # True when every agent of the space is paused.
    space_paused: bool
    # Agents that are paused by name. An agent is also paused while its space is.
    agents: tuple[str, ...]


class TaskConflictError(Exception):
    """A task with this ID exists already, for another agent."""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _approval_view(record: ApprovalRecord) -> ApprovalView:
    approval = record.approval
    return ApprovalView(
        approval_id=approval.id,
        task_id=approval.task_id,
        run_id=approval.run_id,
        tool=record.tool,
        payload=approval.payload,
        status=approval.status,
        requested_at=approval.requested_at,
        expires_at=approval.expires_at,
        decided_by=approval.decided_by,
        decided_at=approval.decided_at,
    )


async def take_in_task(conn: AsyncConnection, task: Task) -> bool:
    """Store a task of the owner and its `task_created` event. Taking in the same task again
    changes nothing and returns False, so a caller may repeat a request that got no answer."""
    inserted = await conn.execute(
        insert(TaskRow)
        .values(
            id=task.id,
            space=task.space,
            origin=TaskOrigin.API,
            requested_by=task.requested_by,
            agent_id=task.agent_id,
            input=task.input,
            priority=task.priority,
            budget=json.loads(task.budget.model_dump_json()),
            status=TaskStatus.PENDING,
        )
        .on_conflict_do_nothing()
        .returning(TaskRow.id)
    )
    if inserted.one_or_none() is None:
        stored = (
            await conn.execute(
                select(TaskRow.agent_id).where(TaskRow.space == task.space, TaskRow.id == task.id)
            )
        ).scalar_one_or_none()
        if stored != task.agent_id:
            raise TaskConflictError(str(task.id))
        return False
    await append_event(
        conn,
        AuditEventDraft(
            space=task.space,
            event_type=AuditEventType.TASK_CREATED,
            actor=task.requested_by,
            task_id=task.id,
            run_id=None,
            payload={
                "agent_id": task.agent_id,
                "origin": TaskOrigin.API.value,
                "parent_task_id": None,
                "depth": 0,
                "tainted_brief": False,
                "brief_sha256": _sha256(json.dumps(task.input, sort_keys=True)),
            },
        ),
    )
    return True


def _run_view(row: Any) -> RunView | None:
    if row.run_id is None:
        return None
    return RunView(
        run_id=row.run_id,
        status=row.run_status,
        tainted=row.tainted,
        started_at=row.started_at,
        finished_at=row.finished_at,
        result=row.result,
    )


_RUN_COLUMNS = (
    RunRow.id.label("run_id"),
    RunRow.status.label("run_status"),
    RunRow.tainted,
    RunRow.started_at,
    RunRow.finished_at,
    RunRow.result,
)


async def get_task(conn: AsyncConnection, space: Space, task_id: UUID) -> TaskView | None:
    """A task of the space with its latest run, if it has started one."""
    row = (
        await conn.execute(
            select(
                TaskRow.id.label("task_id"),
                TaskRow.agent_id,
                TaskRow.origin,
                TaskRow.requested_by,
                TaskRow.status,
                TaskRow.created_at,
                TaskRow.input,
                TaskRow.parent_task_id,
                *_RUN_COLUMNS,
            )
            .outerjoin(RunRow, (RunRow.space == TaskRow.space) & (RunRow.task_id == TaskRow.id))
            .where(TaskRow.space == space, TaskRow.id == task_id)
            .order_by(RunRow.started_at.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return TaskView(
        task_id=row.task_id,
        space=space,
        agent_id=row.agent_id,
        origin=row.origin,
        requested_by=row.requested_by,
        status=row.status,
        created_at=row.created_at,
        brief=row.input,
        parent_task_id=row.parent_task_id,
        run=_run_view(row),
    )


async def list_approvals(
    conn: AsyncConnection, space: Space, *, pending_only: bool = True
) -> list[ApprovalView]:
    """Approvals of the space, newest first. By default only those still waiting."""
    records = await approvals.list_approvals(
        conn, space, pending_only=pending_only, limit=MAX_LISTED
    )
    return [_approval_view(record) for record in records]


async def record_decision(
    conn: AsyncConnection, space: Space, approval_id: UUID, *, approved: bool, decided_by: str
) -> ApprovalView:
    """Record the owner's decision and, the first time, who made it in the audit log.

    Raises `ApprovalNotFoundError` for an approval that is not in this space, and
    `ApprovalConflictError` for one that was decided the other way or has expired. Deciding
    the same way again returns the stored decision and logs nothing."""
    before = await get_approval(conn, space, approval_id)
    if before is None:
        raise ApprovalNotFoundError(str(approval_id))
    status = await decide_approval(conn, approval_id, approved=approved, decided_by=decided_by)
    if before.approval.status is ApprovalStatus.PENDING:
        await append_event(
            conn,
            AuditEventDraft(
                space=space,
                event_type=AuditEventType.APPROVAL,
                actor=decided_by,
                task_id=before.approval.task_id,
                run_id=before.approval.run_id,
                payload={
                    "approval_id": str(approval_id),
                    "call_id": before.call_id,
                    "tool": before.tool,
                    "status": status.value,
                    "decided_by": decided_by,
                    "stage": "gateway",
                },
            ),
        )
    after = await get_approval(conn, space, approval_id)
    if after is None:  # pragma: no cover - the row was read a moment ago in this transaction
        raise ApprovalNotFoundError(str(approval_id))
    return _approval_view(after)


async def run_timeline(conn: AsyncConnection, space: Space, run_id: UUID) -> Timeline | None:
    run = (
        await conn.execute(
            select(RunRow.task_id, RunRow.agent_id, *_RUN_COLUMNS).where(
                RunRow.space == space, RunRow.id == run_id
            )
        )
    ).one_or_none()
    view = None if run is None else _run_view(run)
    if run is None or view is None:
        return None
    events = await conn.execute(
        select(
            AuditEventRow.seq,
            AuditEventRow.occurred_at,
            AuditEventRow.event_type,
            AuditEventRow.actor,
            AuditEventRow.payload,
        )
        .where(
            AuditEventRow.space == space,
            or_(
                AuditEventRow.run_id == run_id,
                # What happened to the task before it had a run: it was created.
                (AuditEventRow.task_id == run.task_id) & AuditEventRow.run_id.is_(None),
            ),
        )
        .order_by(AuditEventRow.seq)
    )
    steps = await conn.execute(
        select(
            StepRow.step_no,
            StepRow.kind,
            StepRow.name,
            StepRow.model,
            StepRow.input_tokens,
            StepRow.output_tokens,
            StepRow.cost_usd,
            StepRow.latency_ms,
            StepRow.created_at,
            StepRow.input,
            StepRow.output,
        )
        .where(StepRow.space == space, StepRow.run_id == run_id)
        .order_by(StepRow.step_no)
    )
    return Timeline(
        task_id=run.task_id,
        agent_id=run.agent_id,
        run=view,
        events=tuple(
            TimelineEvent(
                seq=event.seq,
                occurred_at=event.occurred_at,
                event_type=event.event_type,
                actor=event.actor,
                payload=json.loads(event.payload),
            )
            for event in events
        ),
        steps=tuple(StepView.model_validate(step._asdict()) for step in steps),
    )


async def change_pause(
    conn: AsyncConnection, space: Space, *, scope: str, paused: bool, changed_by: str
) -> PauseView:
    """Pause or resume one agent, or the whole space with `ALL_AGENTS`, and log it."""
    await set_pause(conn, space=space, scope=scope, paused=paused, changed_by=changed_by)
    await append_event(
        conn,
        AuditEventDraft(
            space=space,
            event_type=AuditEventType.PAUSE,
            actor=changed_by,
            task_id=None,
            run_id=None,
            payload={"scope": scope, "paused": paused},
        ),
    )
    return await get_pauses(conn, space)


async def get_pauses(conn: AsyncConnection, space: Space) -> PauseView:
    states = await pause_states(conn, space)
    return PauseView(
        space=space,
        space_paused=states.get(ALL_AGENTS, False),
        agents=tuple(sorted(scope for scope, on in states.items() if on and scope != ALL_AGENTS)),
    )


class Reason(_View):
    reason: str
    runs: int


class SpaceStatus(_View):
    """How a space has been doing since `since`, in numbers. Nothing in it comes out of a
    message, a brief or a model's answer."""

    since: datetime
    # Runs that ended in the period, by how they ended.
    ended: dict[str, int]
    # Why the ones that did not end well ended, the most frequent first.
    reasons: list[Reason]
    under_way: int
    # The oldest run still under way, if any: a run that has been so for long is worth a look.
    oldest_under_way: datetime | None
    pending_approvals: int
    llm_calls: int
    tool_calls: int
    cost_usd: Decimal


# A reason is a word the code chose (`paused`, `workflow_lost`, `llm_timeout`). Anything
# that does not look like one is not shown.
_REASON = re.compile(r"[a-z0-9_.:-]{1,60}")
OTHER_REASON = "other"
MAX_REASONS = 20


async def space_status(conn: AsyncConnection, space: Space, since: datetime) -> SpaceStatus:
    ended_rows = await conn.execute(
        select(RunRow.status, RunRow.result["reason"].as_string().label("reason"), func.count())
        .where(RunRow.space == space, RunRow.finished_at >= since)
        # By the column's label: written out twice, the expression is two parameters to
        # Postgres and not the same thing.
        .group_by(RunRow.status, "reason")
    )
    ended: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for status, reason, count in ended_rows:
        ended[status.value] = ended.get(status.value, 0) + count
        if status is not RunStatus.DONE:
            word = reason if reason and _REASON.fullmatch(reason) else OTHER_REASON
            reasons[word] = reasons.get(word, 0) + count
    under_way, oldest = (
        await conn.execute(
            select(func.count(), func.min(RunRow.started_at)).where(
                RunRow.space == space, RunRow.status == RunStatus.RUNNING
            )
        )
    ).one()
    pending = await conn.scalar(
        select(func.count())
        .select_from(ApprovalRow)
        .where(ApprovalRow.space == space, ApprovalRow.status == ApprovalStatus.PENDING)
    )
    spent = {
        kind: (count, cost)
        for kind, count, cost in await conn.execute(
            select(StepRow.kind, func.count(), func.coalesce(func.sum(StepRow.cost_usd), 0))
            .where(StepRow.space == space, StepRow.created_at >= since)
            .group_by(StepRow.kind)
        )
    }
    ordered = sorted(reasons.items(), key=lambda item: (-item[1], item[0]))[:MAX_REASONS]
    return SpaceStatus(
        since=since,
        ended=ended,
        reasons=[Reason(reason=reason, runs=runs) for reason, runs in ordered],
        under_way=under_way,
        oldest_under_way=oldest,
        pending_approvals=pending or 0,
        llm_calls=spent.get(StepKind.LLM, (0, 0))[0],
        tool_calls=spent.get(StepKind.TOOL, (0, 0))[0],
        cost_usd=Decimal(sum((cost for _, cost in spent.values()), Decimal(0))),
    )
