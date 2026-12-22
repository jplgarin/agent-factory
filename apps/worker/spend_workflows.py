"""The workflow that reads a space's bill (docs/SPEND.md).

It reads and changes nothing, so unlike the brief it is safe to try again: a second
attempt asks the same question of the same rows.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.spend_messages import SPEND, SPEND_WORKFLOW, SpendRead, SpendRequest

# Four groupings over one space's steps.
READ_TIMEOUT = timedelta(seconds=30)


@workflow.defn(name=SPEND_WORKFLOW)
class SpendWorkflow:
    @workflow.run
    async def run(self, request: SpendRequest) -> SpendRead:
        return await workflow.execute_activity(
            SPEND,
            request,
            result_type=SpendRead,
            start_to_close_timeout=READ_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
