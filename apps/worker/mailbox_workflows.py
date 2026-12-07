"""The two short workflows that authorise a mailbox (ADR 0007).

A workflow is how the gateway asks a space's worker to do something: there is no other
connection between them. Each of these runs one activity and returns its answer. What ties
the two halves of an authorisation together is a row in the space's database, not a waiting
workflow.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.mailbox_messages import (
    BEGIN_MAILBOX_AUTH,
    BEGIN_WORKFLOW,
    COMPLETE_MAILBOX_AUTH,
    COMPLETE_WORKFLOW,
    BeginMailboxAuth,
    CompleteMailboxAuth,
    MailboxAuthBegun,
    MailboxAuthResult,
)

BEGIN_TIMEOUT = timedelta(seconds=15)
COMPLETE_TIMEOUT = timedelta(seconds=40)


@workflow.defn(name=BEGIN_WORKFLOW)
class MailboxAuthBeginWorkflow:
    @workflow.run
    async def run(self, request: BeginMailboxAuth) -> MailboxAuthBegun:
        return await workflow.execute_activity(
            BEGIN_MAILBOX_AUTH,
            request,
            result_type=MailboxAuthBegun,
            start_to_close_timeout=BEGIN_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=COMPLETE_WORKFLOW)
class MailboxAuthCompleteWorkflow:
    @workflow.run
    async def run(self, request: CompleteMailboxAuth) -> MailboxAuthResult:
        return await workflow.execute_activity(
            COMPLETE_MAILBOX_AUTH,
            request,
            result_type=MailboxAuthResult,
            start_to_close_timeout=COMPLETE_TIMEOUT,
            # Once. Google's code can be exchanged a single time, and the authorisation is
            # used up before the exchange, so a second attempt could only fail.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
