"""Closing runs whose workflow is no more (PLAN M7, docs/DURABILITY.md).

A run is recorded as ended by its own workflow. A workflow that is ended from outside
never gets to: one terminated by hand, one whose parent ran out of time, one that was
under way when the database was put back from a backup. Its run stayed `running` for
good. This looks at every run the database shows as under way, asks Temporal about its
workflow, and closes the ones whose workflow is gone or over.

Only a definite answer closes a run. While Temporal says the workflow is running, or
cannot be asked, the run is left alone: closing a run that is still going would let it
go on acting with nothing recorded.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from apps.worker.lost_runs_messages import (
    CLOSE_LOST_RUNS,
    LOST_REASON,
    CloseLostRuns,
    LostRunsClosed,
)
from core.audit.chain import AuditEventDraft, AuditEventType
from core.domain.space import Space
from core.domain.task import RunStatus, TaskStatus
from core.runtime.budget import RunUsage
from core.runtime.state import RunResult
from db.audit import append_event
from db.runs import (
    UnderWay,
    advance_run,
    expire_approvals_of,
    runs_under_way,
    set_task_status,
    spent_by,
)

log = structlog.get_logger(__name__)

ACTOR = "lost_runs"
# A run this young may be one whose workflow has only just begun.
MIN_AGE = timedelta(minutes=2)
MAX_PER_PASS = 200


def _now() -> datetime:
    return datetime.now(UTC)


class LostRunActivities:
    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        client: Client,
        now: Callable[[], datetime] = _now,
    ) -> None:
        self._space = space
        self._engine = engine
        self._client = client
        self._now = now

    def all(self) -> list[Callable[..., object]]:
        return [self.close_lost_runs]

    async def _is_lost(self, run: UnderWay) -> bool | None:
        """Whether the run's workflow is gone or over. None if Temporal did not say."""
        try:
            # A run's workflow has its task's ID (ADR 0001).
            described = await self._client.get_workflow_handle(str(run.task_id)).describe()
        except RPCError as error:
            return True if error.status is RPCStatusCode.NOT_FOUND else None
        if described.status is None:
            return None
        return described.status not in (
            WorkflowExecutionStatus.RUNNING,
            WorkflowExecutionStatus.CONTINUED_AS_NEW,
        )

    async def _close(self, run: UnderWay, at: datetime) -> bool:
        """Record the run as failed, once. False if it moved on meanwhile: then it was
        not lost after all, or another pass closed it."""
        async with self._engine.begin() as conn:
            spent = await spent_by(conn, self._space, run.run_id)
            result = RunResult(
                status=RunStatus.FAILED,
                reason=LOST_REASON,
                usage=RunUsage(
                    llm_calls=spent.llm_calls,
                    tool_calls=spent.tool_calls,
                    input_tokens=spent.input_tokens,
                    output_tokens=spent.output_tokens,
                    cost_usd=spent.cost_usd,
                ),
                tainted=run.tainted,
            )
            if not await advance_run(
                conn,
                space=self._space,
                run_id=run.run_id,
                seq=run.transition_seq + 1,
                tainted=run.tainted,
                finished=(RunStatus.FAILED, at, result.model_dump(mode="json")),
            ):
                return False
            await append_event(
                conn,
                AuditEventDraft(
                    space=self._space,
                    event_type=AuditEventType.RESULT,
                    actor=ACTOR,
                    task_id=run.task_id,
                    run_id=run.run_id,
                    payload={
                        "status": RunStatus.FAILED.value,
                        "reason": LOST_REASON,
                        "tainted": run.tainted,
                    },
                ),
            )
            await set_task_status(conn, self._space, run.task_id, TaskStatus.FAILED)
            await expire_approvals_of(conn, self._space, run.run_id)
        return True

    @activity.defn(name=CLOSE_LOST_RUNS)
    async def close_lost_runs(self, request: CloseLostRuns) -> LostRunsClosed:
        if request.space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)
        now = self._now()
        async with self._engine.connect() as conn:
            under_way = await runs_under_way(
                conn, self._space, started_before=now - MIN_AGE, limit=MAX_PER_PASS
            )
        closed = unknown = 0
        for run in under_way:
            lost = await self._is_lost(run)
            if lost is None:
                unknown += 1
            elif lost and await self._close(run, now):
                closed += 1
        if closed or unknown:
            # Counts. Which runs they were is in the audit log.
            log.info("lost_runs", looked=len(under_way), closed=closed, unknown=unknown)
        return LostRunsClosed(looked=len(under_way), closed=closed, unknown=unknown)
