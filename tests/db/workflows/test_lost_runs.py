"""Runs whose workflow is no more are closed (PLAN M7, docs/DURABILITY.md), and no run
whose workflow is still going is touched."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from temporalio.client import Client, ScheduleDescription
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from apps.worker.lost_runs import MAX_PER_PASS, MIN_AGE, LostRunActivities
from apps.worker.lost_runs_messages import LOST_RUNS_WORKFLOW, CloseLostRuns, LostRunsClosed
from apps.worker.schedules import LOST_RUNS_SCHEDULE, set_up_lost_runs_schedule
from core.audit.chain import verify_chain
from core.domain.space import Space
from core.domain.task import RunStatus
from core.runtime.state import RunResult
from db.audit import load_chain
from tests.db.workflows.conftest import EMAIL, Harness, schedules_settle
from tests.unit.runtime_fakes import call, final, reply

LATER = timedelta(minutes=3)


def closer(harness: Harness, *, client: Any = None, later: timedelta = LATER) -> LostRunActivities:
    """The activity, with a clock that is already past the age a run must have."""
    return LostRunActivities(
        space=harness.space,
        engine=harness.engine,
        client=client or harness.client,
        now=lambda: datetime.now(UTC) + later,
    )


async def passes(activities: LostRunActivities, space: Space) -> LostRunsClosed:
    """Passes until one has looked at everything. The database is shared with the other
    tests, whose unfinished runs are lost to this test's Temporal as well and come first,
    being older; one pass looks at no more than MAX_PER_PASS."""
    closed = unknown = 0
    while True:
        one = await activities.close_lost_runs(CloseLostRuns(space=space))
        closed, unknown = closed + one.closed, unknown + one.unknown
        if one.looked < MAX_PER_PASS:
            return LostRunsClosed(looked=one.looked, closed=closed, unknown=unknown)


async def waiting_run(harness: Harness) -> uuid.UUID:
    """A run that has asked the owner for an approval and waits for it."""
    harness.llm.script(EMAIL, reply(call("c1", "mail.purge")))
    request = harness.request()
    await harness.start(request)
    await harness.pending_approval(request.task_id)
    return request.task_id


async def state(harness: Harness, task_id: uuid.UUID) -> tuple[str, str, str]:
    row = await harness.row(
        "SELECT r.status AS run, t.status AS task, a.status AS approval FROM runs r"
        " JOIN tasks t ON t.id = r.task_id JOIN approvals a ON a.run_id = r.id"
        " WHERE r.task_id = $1",
        task_id,
    )
    return row["run"], row["task"], row["approval"]


async def test_a_run_whose_workflow_was_terminated_is_closed_once(harness: Harness) -> None:
    lost, alive = await waiting_run(harness), await waiting_run(harness)
    await harness.client.get_workflow_handle(str(lost)).terminate("the owner ended it")
    # Nothing in the database knows: it waits for an approval that can no longer matter.
    assert await state(harness, lost) == ("running", "waiting_approval", "pending")

    passed = await passes(closer(harness), harness.space)
    assert passed.closed >= 1
    assert passed.unknown == 0
    assert await state(harness, lost) == ("failed", "failed", "expired")
    # The other one's workflow is going, and it is as it was.
    assert await state(harness, alive) == ("running", "waiting_approval", "pending")

    run = await harness.row(
        "SELECT id, result, finished_at, transition_seq, tainted FROM runs WHERE task_id = $1",
        lost,
    )
    result = RunResult.model_validate_json(run["result"])
    assert (result.status, result.reason, result.output) == (
        RunStatus.FAILED,
        "workflow_lost",
        None,
    )
    # What it spent before it was lost is what its steps add up to: one model call.
    spent = await harness.row(
        "SELECT sum(cost_usd) AS cost, sum(input_tokens) AS tokens FROM steps WHERE run_id = $1",
        run["id"],
    )
    assert (result.usage.llm_calls, result.usage.tool_calls) == (1, 0)
    assert (result.usage.cost_usd, result.usage.input_tokens) == (spent["cost"], spent["tokens"])
    assert result.usage.cost_usd > 0
    assert result.tainted is run["tainted"]
    events = await harness.events_of_run(run["id"])
    assert events[-1] == (
        "result",
        {"status": "failed", "reason": "workflow_lost", "tainted": run["tainted"]},
    )
    actor = await harness.row(
        "SELECT actor FROM audit_events WHERE run_id = $1 ORDER BY seq DESC LIMIT 1", run["id"]
    )
    assert actor["actor"] == "lost_runs"

    # A second pass finds nothing left to do to it, and writes nothing more.
    await closer(harness).close_lost_runs(CloseLostRuns(space=harness.space))
    again = await harness.row(
        "SELECT transition_seq, finished_at FROM runs WHERE task_id = $1", lost
    )
    assert (again["transition_seq"], again["finished_at"]) == (
        run["transition_seq"],
        run["finished_at"],
    )
    assert len(await harness.events_of_run(run["id"])) == len(events)
    async with harness.engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        chain, head = await load_chain(conn, harness.space)
    assert verify_chain(harness.space, chain, head).valid

    # The one that is alive still ends the ordinary way.
    harness.llm.script(EMAIL, final())
    approval = await harness.pending_approval(alive)
    await harness.decide(alive, approval, approved=False)
    handle = harness.client.get_workflow_handle(str(alive), result_type=RunResult)
    assert (await asyncio.wait_for(handle.result(), timeout=60)).status is RunStatus.DONE


async def test_a_run_too_young_or_one_temporal_cannot_be_asked_about_is_left_alone(
    harness: Harness,
) -> None:
    lost = await waiting_run(harness)
    await harness.client.get_workflow_handle(str(lost)).terminate()
    ask = CloseLostRuns(space=harness.space)
    assert timedelta(minutes=2) == MIN_AGE
    # Begun a moment ago: it may be a run whose workflow is only just starting.
    young = await closer(harness, later=timedelta(0)).close_lost_runs(ask)
    assert young == LostRunsClosed()
    assert (await state(harness, lost))[0] == "running"

    class Unreachable:
        """A Temporal that does not answer, or answers without saying how the workflow is."""

        def __init__(self, answer: Any) -> None:
            self._answer = answer

        def get_workflow_handle(self, workflow_id: str) -> Any:
            return self

        async def describe(self) -> Any:
            if isinstance(self._answer, Exception):
                raise self._answer
            return self._answer

    class NoStatus:
        status = None

    for answer in (
        RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b""),
        RPCError("too slow", RPCStatusCode.DEADLINE_EXCEEDED, b""),
        NoStatus(),
    ):
        passed = await closer(harness, client=Unreachable(answer)).close_lost_runs(ask)
        # Not knowing is no reason to close anything.
        assert (passed.closed, passed.unknown) == (0, passed.looked)
        assert passed.looked >= 1
        assert (await state(harness, lost))[0] == "running"

    # A workflow Temporal has never heard of, or no longer keeps, is gone.
    gone = Unreachable(RPCError("no such workflow", RPCStatusCode.NOT_FOUND, b""))
    assert (await passes(closer(harness, client=gone), harness.space)).closed >= 1
    assert await state(harness, lost) == ("failed", "failed", "expired")


async def test_the_closer_of_one_space_does_not_work_for_another(harness: Harness) -> None:
    other = next(space for space in Space if space is not harness.space)
    with pytest.raises(ApplicationError, match="wrong_space"):
        await closer(harness).close_lost_runs(CloseLostRuns(space=other))


async def test_a_worker_that_starts_sets_the_schedule_up_and_a_pass_runs_at_once(
    harness: Harness,
) -> None:
    lost = await waiting_run(harness)
    await harness.client.get_workflow_handle(str(lost)).terminate()
    client: Client = harness.client
    changes = await set_up_lost_runs_schedule(client, harness.space)
    assert changes.created == [LOST_RUNS_SCHEDULE]
    described: ScheduleDescription = await client.get_schedule_handle(LOST_RUNS_SCHEDULE).describe()
    action: Any = described.schedule.action
    assert (action.workflow, action.task_queue) == (LOST_RUNS_WORKFLOW, harness.space.task_queue)
    assert described.schedule.spec.intervals[0].every == timedelta(minutes=10)
    # The first pass is not ten minutes away: a worker starting is the moment after a
    # crash or a restore. The run of this test is too young for it, so it is left.
    await harness.until("SELECT 1 FROM runs WHERE task_id = $1 AND status = 'running'", lost)
    # Set up again, as at every start, it is the same one schedule.
    again = await set_up_lost_runs_schedule(client, harness.space)
    assert (again.created, again.updated) == ([], [LOST_RUNS_SCHEDULE])
    ids = await schedules_settle(client, lambda ids: ids.count(LOST_RUNS_SCHEDULE) == 1)
    assert ids.count(LOST_RUNS_SCHEDULE) == 1
