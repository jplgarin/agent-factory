"""The sync workflow as it was before a start's runs were bounded by time (the first real
sync, 2026-12-08). It is kept only to record a history the way that code would, so that a
test can show that a sync started then still replays with the workflow of today."""

import asyncio

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.mail_messages import (
    SYNC_MAILBOX,
    SYNC_WORKFLOW,
    MailboxSynced,
    SyncMailbox,
    SyncOutcome,
)
from apps.worker.mail_workflows import SYNC_TIMEOUT


@workflow.defn(name=SYNC_WORKFLOW)
class MailSyncBeforeTimeBound:
    @workflow.run
    async def run(self, request: SyncMailbox) -> MailboxSynced:
        fetched = stored = gone = 0
        resynced = False
        outcome, detail = SyncOutcome.MORE, None
        for run in range(request.max_runs):
            if run:
                await asyncio.sleep(request.pause_s)
            synced = await workflow.execute_activity(
                SYNC_MAILBOX,
                request,
                result_type=MailboxSynced,
                start_to_close_timeout=SYNC_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            fetched, stored, gone = (
                fetched + synced.fetched,
                stored + synced.stored,
                gone + synced.gone,
            )
            resynced = resynced or synced.resynced
            outcome, detail = synced.outcome, synced.detail
            if outcome is not SyncOutcome.MORE:
                break
        return MailboxSynced(
            outcome=outcome,
            fetched=fetched,
            stored=stored,
            gone=gone,
            resynced=resynced,
            detail=detail,
        )
