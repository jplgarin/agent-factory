"""The schedules of one space in Temporal (ADR 0001 decision 8).

A schedule per mailbox starts its sync every five minutes. The worker sets them up when it
starts, from its space's configuration: a mailbox added there gets a schedule, and the
schedule of a mailbox no longer there is removed.
"""

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import timedelta

import structlog
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)

from apps.shared.space_config import ConfigFileError
from apps.worker.mail_messages import SYNC_WORKFLOW, SyncMailbox
from apps.worker.mail_sync import SYNCED_PROVIDERS, Mailboxes
from core.domain.space import Space

log = structlog.get_logger(__name__)

SYNC_EVERY = timedelta(minutes=5)
SYNC_SCHEDULE_PREFIX = "mail-sync-"
# A whole workflow of the sync: a few runs with pauses between them. Past this it is ended,
# so that a run that hangs cannot hold back every later start of the schedule.
SYNC_WORKFLOW_TIMEOUT = timedelta(minutes=20)
# After the server was away, at most the last start that was missed is made up for.
CATCHUP_WINDOW = timedelta(minutes=1)


@dataclass
class ScheduleChanges:
    created: list[str] = field(default_factory=list[str])
    updated: list[str] = field(default_factory=list[str])
    removed: list[str] = field(default_factory=list[str])


def sync_schedule_id(mailbox_id: str) -> str:
    return f"{SYNC_SCHEDULE_PREFIX}{mailbox_id}"


def sync_schedule(space: Space, mailbox_id: str) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            SYNC_WORKFLOW,
            SyncMailbox(space=space, mailbox_id=mailbox_id),
            # The server adds the time of the start to it.
            id=sync_schedule_id(mailbox_id),
            task_queue=space.task_queue,
            execution_timeout=SYNC_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=SYNC_EVERY)]),
        policy=SchedulePolicy(
            # While a sync of the mailbox is going, the next start is left out. Two syncs
            # of one mailbox never run at once.
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=CATCHUP_WINDOW,
        ),
    )


async def reconcile_sync_schedules(
    client: Client, space: Space, mailbox_ids: Collection[str]
) -> ScheduleChanges:
    """Make the space's sync schedules be exactly one per mailbox in `mailbox_ids`.

    `client` is connected to the space's namespace, so it sees no other space's schedules.
    A new schedule starts its first sync at once. An existing one is brought up to date and
    keeps whether it is paused."""
    changes = ScheduleChanges()
    wanted = {sync_schedule_id(mailbox_id): mailbox_id for mailbox_id in sorted(mailbox_ids)}
    existing = {
        listed.id
        async for listed in await client.list_schedules()
        if listed.id.startswith(SYNC_SCHEDULE_PREFIX)
    }
    for schedule_id in sorted(existing - set(wanted)):
        await client.get_schedule_handle(schedule_id).delete()
        changes.removed.append(schedule_id)
    for schedule_id, mailbox_id in wanted.items():
        schedule = sync_schedule(space, mailbox_id)
        if schedule_id not in existing:
            try:
                await client.create_schedule(schedule_id, schedule, trigger_immediately=True)
            except ScheduleAlreadyRunningError:
                # The list is behind what exists. It is there, so it is brought up to date.
                pass
            else:
                changes.created.append(schedule_id)
                continue

        def current(found: ScheduleUpdateInput, wanted: Schedule = schedule) -> ScheduleUpdate:
            wanted.state = found.description.schedule.state
            return ScheduleUpdate(schedule=wanted)

        await client.get_schedule_handle(schedule_id).update(current)
        changes.updated.append(schedule_id)
    return changes


async def set_up_sync_schedules(
    client: Client, space: Space, mailboxes: Mailboxes
) -> ScheduleChanges | None:
    """Set up the sync schedules of the space from its configuration. If the mailboxes file
    cannot be read, nothing is touched: a file with a mistake in it must not remove the
    schedules of mailboxes that are still there."""
    try:
        configured = mailboxes()
    except ConfigFileError as error:
        # The message names the file and the field, never a value from it.
        log.error("mailboxes_unreadable", problem=str(error))
        return None
    synced = [mailbox.id for mailbox in configured if mailbox.provider in SYNCED_PROVIDERS]
    changes = await reconcile_sync_schedules(client, space, synced)
    log.info(
        "sync_schedules_ready",
        created=changes.created,
        updated=changes.updated,
        removed=changes.removed,
    )
    return changes
