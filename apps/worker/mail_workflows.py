"""The workflows of the mail sync (SPEC 5.2, ADR 0001 decision 8).

`MailSync` is started by a schedule, one per mailbox, every five minutes. A schedule skips
a start while the run before it is still going, so one mailbox is never synced twice at
once. `MailboxStatus` is how the gateway asks a space's worker how its mailboxes are doing,
and `MailboxCheck` how it asks for one login to a mailbox's server.
"""

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.mail_messages import (
    CHECK_MAILBOX,
    CHECK_WORKFLOW,
    MAILBOX_STATUS,
    STATUS_WORKFLOW,
    SYNC_MAILBOX,
    SYNC_WORKFLOW,
    CheckMailbox,
    MailboxChecked,
    MailboxStates,
    MailboxStatusRequest,
    MailboxSynced,
    SyncMailbox,
    SyncOutcome,
)

# One run of the sync is bounded in work and in time (apps/worker/mail_sync.py). This is a
# little more than its own limit, for the case that it does not come back at all.
SYNC_TIMEOUT = timedelta(minutes=4)
STATUS_TIMEOUT = timedelta(seconds=15)
# One login and a listing of folders, each with its own, shorter, time limit.
CHECK_TIMEOUT = timedelta(seconds=60)
# The marker of the change that bounded a start's runs by time (Temporal's patching).
BOUNDED_BY_TIME = "sync-runs-bounded-by-time"


@workflow.defn(name=SYNC_WORKFLOW)
class MailSyncWorkflow:
    @workflow.run
    async def run(self, request: SyncMailbox) -> MailboxSynced:
        fetched = stored = gone = 0
        resynced = widened = False
        outcome, detail = SyncOutcome.MORE, None
        started = workflow.time()
        # A sync that was started before runs were bounded by time goes on as it began.
        bounded = workflow.patched(BOUNDED_BY_TIME)
        for run in range(request.max_runs):
            if run:
                elapsed = workflow.time() - started
                if bounded and elapsed + request.pause_s >= request.runs_within_s:
                    # The next start of the schedule is near. It continues from here.
                    break
                await asyncio.sleep(request.pause_s)
            synced = await workflow.execute_activity(
                SYNC_MAILBOX,
                request,
                result_type=MailboxSynced,
                start_to_close_timeout=SYNC_TIMEOUT,
                # Once. A run that failed is not repeated at once: the next one comes with
                # the pause or with the schedule, and continues where this one stood.
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            fetched, stored, gone = (
                fetched + synced.fetched,
                stored + synced.stored,
                gone + synced.gone,
            )
            resynced = resynced or synced.resynced
            widened = widened or synced.widened
            outcome, detail = synced.outcome, synced.detail
            if outcome is not SyncOutcome.MORE:
                break
        return MailboxSynced(
            outcome=outcome,
            fetched=fetched,
            stored=stored,
            gone=gone,
            resynced=resynced,
            widened=widened,
            detail=detail,
        )


@workflow.defn(name=STATUS_WORKFLOW)
class MailboxStatusWorkflow:
    @workflow.run
    async def run(self, request: MailboxStatusRequest) -> MailboxStates:
        return await workflow.execute_activity(
            MAILBOX_STATUS,
            request,
            result_type=MailboxStates,
            start_to_close_timeout=STATUS_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=CHECK_WORKFLOW)
class MailboxCheckWorkflow:
    @workflow.run
    async def run(self, request: CheckMailbox) -> MailboxChecked:
        return await workflow.execute_activity(
            CHECK_MAILBOX,
            request,
            result_type=MailboxChecked,
            start_to_close_timeout=CHECK_TIMEOUT,
            # Once. Each try is a login, and a server counts the ones it refuses.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
