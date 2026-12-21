"""The workflows of the channel to the owner (docs/MESSAGING.md).

The brief is started by the space's own schedule every morning, and by the owner's
command through the gateway. Both end in the same activity, so both obey the same four
things: the channel switched on, shadow mode, one brief a day, and the day's limit.

The activity is tried once. A send that is not known to have happened must not be made
again, and the activity itself is what decides that, from the record: a retry here would
be deciding it by counting, which is exactly what the record is for.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.messaging_messages import (
    BRIEF_WORKFLOW,
    RECENT_MESSAGES,
    RECENT_WORKFLOW,
    SEND_BRIEF,
    BriefSent,
    RecentMessages,
    SendBrief,
    WhatWasSaid,
)

# Reading the record and one call to a provider.
SEND_TIMEOUT = timedelta(seconds=60)
READ_TIMEOUT = timedelta(seconds=15)


@workflow.defn(name=BRIEF_WORKFLOW)
class MessagingBriefWorkflow:
    @workflow.run
    async def run(self, request: SendBrief) -> BriefSent:
        return await workflow.execute_activity(
            SEND_BRIEF,
            request,
            result_type=BriefSent,
            start_to_close_timeout=SEND_TIMEOUT,
            # Once. Whether a send happened is read from the record, never guessed at.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


@workflow.defn(name=RECENT_WORKFLOW)
class MessagingRecentWorkflow:
    @workflow.run
    async def run(self, request: RecentMessages) -> WhatWasSaid:
        return await workflow.execute_activity(
            RECENT_MESSAGES,
            request,
            result_type=WhatWasSaid,
            start_to_close_timeout=READ_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
