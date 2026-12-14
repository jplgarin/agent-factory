"""The workflow a schedule starts to close lost runs (apps/worker/lost_runs.py)."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.lost_runs_messages import (
    CLOSE_LOST_RUNS,
    LOST_RUNS_WORKFLOW,
    CloseLostRuns,
    LostRunsClosed,
)

PASS_TIMEOUT = timedelta(minutes=3)
# The next start of the schedule tries again anyway.
ONCE = RetryPolicy(maximum_attempts=1)


@workflow.defn(name=LOST_RUNS_WORKFLOW)
class LostRunsClosedWorkflow:
    @workflow.run
    async def run(self, request: CloseLostRuns) -> LostRunsClosed:
        return await workflow.execute_activity(
            CLOSE_LOST_RUNS,
            request,
            result_type=LostRunsClosed,
            start_to_close_timeout=PASS_TIMEOUT,
            retry_policy=ONCE,
        )
