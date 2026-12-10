"""The workflows of the owner's send of a draft (SPEC 5.1, ADR 0001). Each is how the
gateway asks a space's worker for one thing: the drafts there are, one draft in full, and
the send of one."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.mail_send_messages import (
    DRAFTS_WORKFLOW,
    LIST_DRAFTS,
    SEND_DRAFT,
    SEND_WORKFLOW,
    SHOW_DRAFT,
    SHOW_WORKFLOW,
    DraftSent,
    DraftShown,
    DraftsListed,
    ListDrafts,
    SendDraft,
    ShowDraft,
)

# Both read the database and ask no provider.
READ_TIMEOUT = timedelta(seconds=15)
# Three questions to a provider, each with its own, shorter, time limit.
SEND_TIMEOUT = timedelta(seconds=75)


@workflow.defn(name=DRAFTS_WORKFLOW)
class MailDraftsWorkflow:
    @workflow.run
    async def run(self, request: ListDrafts) -> DraftsListed:
        return await workflow.execute_activity(
            LIST_DRAFTS,
            request,
            result_type=DraftsListed,
            start_to_close_timeout=READ_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=SHOW_WORKFLOW)
class MailDraftShownWorkflow:
    @workflow.run
    async def run(self, request: ShowDraft) -> DraftShown:
        return await workflow.execute_activity(
            SHOW_DRAFT,
            request,
            result_type=DraftShown,
            start_to_close_timeout=READ_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=SEND_WORKFLOW)
class MailDraftSendWorkflow:
    @workflow.run
    async def run(self, request: SendDraft) -> DraftSent:
        return await workflow.execute_activity(
            SEND_DRAFT,
            request,
            result_type=DraftSent,
            start_to_close_timeout=SEND_TIMEOUT,
            # Once, always. A send that failed is not tried again by anything but the
            # owner. If it were, the note that it was begun would stop it all the same.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
