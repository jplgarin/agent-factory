"""The schedules of one space in Temporal (ADR 0001 decision 8).

A schedule per mailbox starts its sync every five minutes, and a second one its triage.
The worker sets them up when it starts, from its space's configuration: a mailbox added
there gets its schedules, and those of a mailbox no longer there are removed.
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import time, timedelta

import structlog
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleCalendarSpec,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleRange,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)

from apps.shared.facts import Facts
from apps.shared.markets import Markets
from apps.shared.messaging import ZONE, Messaging
from apps.shared.news import News
from apps.shared.space_config import ConfigFileError
from apps.worker.facts_messages import FACT_SPACES, FACT_WORKFLOW, MakeFact
from apps.worker.jobs_messages import JOBS_WORKFLOW, TRACKED_SPACES, TrackMailbox
from apps.worker.lost_runs_messages import LOST_RUNS_WORKFLOW, CloseLostRuns
from apps.worker.mail_messages import SYNC_WORKFLOW, SyncMailbox
from apps.worker.mail_sync import SYNCED_PROVIDERS, Mailboxes
from apps.worker.mail_triage_messages import TRIAGE_WORKFLOW, TriageMailbox
from apps.worker.markets_messages import MARKETS_SPACES, MARKETS_WORKFLOW, TellMarkets
from apps.worker.messaging_messages import BRIEF_WORKFLOW, SendBrief
from apps.worker.news_messages import NEWS_SPACES, NEWS_WORKFLOW, MakeNews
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


TRIAGE_SCHEDULE_PREFIX = "mail-triage-"
# The triage of a mailbox starts a little after its sync, so that it finds what the sync
# of the same five minutes brought.
TRIAGE_OFFSET = timedelta(minutes=2)
# A batch of messages, each one a run of the agent with its own time limit.
TRIAGE_WORKFLOW_TIMEOUT = timedelta(minutes=25)


def triage_schedule_id(mailbox_id: str) -> str:
    return f"{TRIAGE_SCHEDULE_PREFIX}{mailbox_id}"


def triage_schedule(space: Space, mailbox_id: str) -> Schedule:
    """Every mailbox that is synced has one, whether or not the owner switched sorting
    on: the workflow reads that from the configuration each time it starts, so the
    switch works without a restart, the same as shadow mode."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            TRIAGE_WORKFLOW,
            TriageMailbox(space=space, mailbox_id=mailbox_id),
            id=triage_schedule_id(mailbox_id),
            task_queue=space.task_queue,
            execution_timeout=TRIAGE_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=SYNC_EVERY, offset=TRIAGE_OFFSET)]),
        policy=SchedulePolicy(
            # One triage of a mailbox at a time: no message is given to the agent twice.
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=CATCHUP_WINDOW,
        ),
    )


JOBS_SCHEDULE_PREFIX = "job-tracker-"
# After the sync and the triage of the same five minutes.
JOBS_OFFSET = timedelta(minutes=3)


def jobs_schedule_id(mailbox_id: str) -> str:
    return f"{JOBS_SCHEDULE_PREFIX}{mailbox_id}"


def jobs_schedule(space: Space, mailbox_id: str) -> Schedule:
    """The job tracker of one mailbox. Like the triage's, it is there whether or not the
    owner switched the tracker on: the workflow reads that each time it starts."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            JOBS_WORKFLOW,
            TrackMailbox(space=space, mailbox_id=mailbox_id),
            id=jobs_schedule_id(mailbox_id),
            task_queue=space.task_queue,
            execution_timeout=TRIAGE_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=SYNC_EVERY, offset=JOBS_OFFSET)]),
        policy=SchedulePolicy(
            # One at a time for a mailbox: no message is given to the reader twice.
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=CATCHUP_WINDOW,
        ),
    )


async def reconcile_jobs_schedules(
    client: Client, space: Space, mailbox_ids: Collection[str]
) -> ScheduleChanges:
    """Make the space's job tracker schedules be exactly one per mailbox in
    `mailbox_ids`, or none at all in a space that has no tracker."""
    tracked = sorted(mailbox_ids) if space in TRACKED_SPACES else []
    wanted = {
        jobs_schedule_id(mailbox_id): jobs_schedule(space, mailbox_id) for mailbox_id in tracked
    }
    return await _reconcile(client, JOBS_SCHEDULE_PREFIX, wanted, first_at_once=False)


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


async def _reconcile(
    client: Client, prefix: str, wanted: Mapping[str, Schedule], *, first_at_once: bool
) -> ScheduleChanges:
    """Make the schedules whose ID begins with `prefix` be exactly `wanted`."""
    changes = ScheduleChanges()
    existing = {
        listed.id async for listed in await client.list_schedules() if listed.id.startswith(prefix)
    }
    for schedule_id in sorted(existing - set(wanted)):
        await client.get_schedule_handle(schedule_id).delete()
        changes.removed.append(schedule_id)
    for schedule_id, schedule in wanted.items():
        if schedule_id not in existing:
            try:
                await client.create_schedule(
                    schedule_id, schedule, trigger_immediately=first_at_once
                )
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


async def reconcile_sync_schedules(
    client: Client, space: Space, mailbox_ids: Collection[str]
) -> ScheduleChanges:
    """Make the space's sync schedules be exactly one per mailbox in `mailbox_ids`.

    `client` is connected to the space's namespace, so it sees no other space's schedules.
    A new schedule starts its first sync at once. An existing one is brought up to date and
    keeps whether it is paused."""
    wanted = {
        sync_schedule_id(mailbox_id): sync_schedule(space, mailbox_id)
        for mailbox_id in sorted(mailbox_ids)
    }
    return await _reconcile(client, SYNC_SCHEDULE_PREFIX, wanted, first_at_once=True)


async def reconcile_triage_schedules(
    client: Client, space: Space, mailbox_ids: Collection[str]
) -> ScheduleChanges:
    """Make the space's triage schedules be exactly one per mailbox in `mailbox_ids`. A
    new one waits for its first regular start, after the sync."""
    wanted = {
        triage_schedule_id(mailbox_id): triage_schedule(space, mailbox_id)
        for mailbox_id in sorted(mailbox_ids)
    }
    return await _reconcile(client, TRIAGE_SCHEDULE_PREFIX, wanted, first_at_once=False)


LOST_RUNS_SCHEDULE = "lost-runs"
LOST_RUNS_EVERY = timedelta(minutes=10)
LOST_RUNS_WORKFLOW_TIMEOUT = timedelta(minutes=5)


def lost_runs_schedule(space: Space) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            LOST_RUNS_WORKFLOW,
            CloseLostRuns(space=space),
            id=LOST_RUNS_SCHEDULE,
            task_queue=space.task_queue,
            execution_timeout=LOST_RUNS_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=LOST_RUNS_EVERY)]),
        policy=SchedulePolicy(
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=CATCHUP_WINDOW,
        ),
    )


async def set_up_lost_runs_schedule(client: Client, space: Space) -> ScheduleChanges:
    """The one schedule that has runs with no workflow closed (docs/DURABILITY.md). It
    depends on no file of the configuration, so it is there whatever state that is in.
    The first pass is made at once: a worker that starts is the moment after a restore
    or a crash."""
    changes = await _reconcile(
        client,
        LOST_RUNS_SCHEDULE,
        {LOST_RUNS_SCHEDULE: lost_runs_schedule(space)},
        first_at_once=True,
    )
    log.info("lost_runs_schedule_ready", created=changes.created, updated=changes.updated)
    return changes


BRIEF_SCHEDULE = "owner-brief"
# Reading the record and one call to a provider.
# Room for a worker that comes up some minutes after the schedule started this.
BRIEF_WORKFLOW_TIMEOUT = timedelta(minutes=15)
# A brief that was missed while the machine slept is made up for if it wakes within this
# long. Later than that it is no morning brief, and the owner can ask for it.
BRIEF_CATCHUP_WINDOW = timedelta(hours=4)


def brief_schedule(space: Space, messaging: Messaging) -> Schedule:
    """The owner's morning brief, once a day at the hour he set, on London's clock.

    The hour is the one thing of `messaging.yaml` that is read when the worker starts,
    because it is what the schedule is made of. Whether the channel is on, and whether it
    is in shadow mode, the activity reads each time it runs, so those work without a
    restart.
    """
    return Schedule(
        action=ScheduleActionStartWorkflow(
            BRIEF_WORKFLOW,
            SendBrief(space=space),
            id=BRIEF_SCHEDULE,
            task_queue=space.task_queue,
            execution_timeout=BRIEF_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    hour=[ScheduleRange(messaging.brief_at.hour)],
                    minute=[ScheduleRange(messaging.brief_at.minute)],
                )
            ],
            time_zone_name=ZONE,
        ),
        policy=SchedulePolicy(
            # One at a time. The record holds one brief per day, so one that is made up
            # for is never a second one.
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=BRIEF_CATCHUP_WINDOW,
        ),
    )


async def set_up_brief_schedule(
    client: Client, space: Space, messaging: Callable[[], Messaging]
) -> ScheduleChanges | None:
    """Set up the space's morning brief from its configuration.

    A space whose `messaging.yaml` is missing or switched off has no schedule at all, and
    one that cannot be read is left exactly as it is: a file with a mistake in it must
    not take away a schedule that works.
    """
    try:
        settings = messaging()
    except ConfigFileError as error:
        log.error("messaging_unreadable", problem=str(error))
        return None
    wanted = {BRIEF_SCHEDULE: brief_schedule(space, settings)} if settings.enabled else {}
    changes = await _reconcile(client, BRIEF_SCHEDULE, wanted, first_at_once=False)
    log.info(
        "brief_schedule_ready",
        created=changes.created,
        updated=changes.updated,
        removed=changes.removed,
    )
    return changes


FACTS_SCHEDULE_PREFIX = "owner-fact-"
# Three claims at most, each with a search that may be made twice and a run of the
# checker, after the run that proposed them.
FACT_WORKFLOW_TIMEOUT = timedelta(minutes=30)


def fact_schedule_id(slot: int) -> str:
    return f"{FACTS_SCHEDULE_PREFIX}{slot}"


def fact_schedule(space: Space, slot: int, at: time) -> Schedule:
    """One of the day's facts, at its hour on London's clock.

    Each hour is a schedule of its own, so that the work knows which of the day's facts it
    is and a day cannot be told the same one twice. The hours are read when the worker
    starts, because they are what the schedules are made of; everything else the activity
    reads each time.
    """
    return Schedule(
        action=ScheduleActionStartWorkflow(
            FACT_WORKFLOW,
            MakeFact(space=space, slot=slot),
            id=fact_schedule_id(slot),
            task_queue=space.task_queue,
            execution_timeout=FACT_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    hour=[ScheduleRange(at.hour)], minute=[ScheduleRange(at.minute)]
                )
            ],
            time_zone_name=ZONE,
        ),
        policy=SchedulePolicy(
            # An hour that was missed is not made up for: a morning's fact is not worth
            # having at midnight.
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=CATCHUP_WINDOW,
        ),
    )


async def set_up_fact_schedules(
    client: Client, space: Space, facts: Callable[[], Facts]
) -> ScheduleChanges | None:
    """Make the space's facts have one schedule for each hour of its configuration, and
    none where they are switched off. A file that cannot be read changes nothing."""
    if space not in FACT_SPACES:
        return None
    try:
        settings = facts()
    except ConfigFileError as error:
        log.error("facts_unreadable", problem=str(error))
        return None
    hours = settings.at if settings.enabled else ()
    wanted = {
        fact_schedule_id(slot): fact_schedule(space, slot, at) for slot, at in enumerate(hours)
    }
    changes = await _reconcile(client, FACTS_SCHEDULE_PREFIX, wanted, first_at_once=False)
    log.info(
        "fact_schedules_ready",
        created=changes.created,
        updated=changes.updated,
        removed=changes.removed,
    )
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
    jobs = await reconcile_jobs_schedules(client, space, synced)
    log.info(
        "job_tracker_schedules_ready",
        created=jobs.created,
        updated=jobs.updated,
        removed=jobs.removed,
    )
    triage = await reconcile_triage_schedules(client, space, synced)
    log.info(
        "triage_schedules_ready",
        created=triage.created,
        updated=triage.updated,
        removed=triage.removed,
    )
    return changes


NEWS_SCHEDULE_PREFIX = "owner-news-"
# The feeds have a minute and a half and the grouper its own three.
NEWS_WORKFLOW_TIMEOUT = timedelta(minutes=15)
# A telling that was missed while the machine was off is made up for if it comes back
# within this long: the morning's news is still worth having at noon. A fact is not made up
# for at all.
NEWS_CATCHUP_WINDOW = timedelta(hours=4)


def news_schedule_id(slot: int) -> str:
    return f"{NEWS_SCHEDULE_PREFIX}{slot}"


def news_schedule(space: Space, slot: int, at: time) -> Schedule:
    """One of the day's tellings of the news, at its hour on London's clock. Each hour is
    a schedule of its own, like a fact's, so that a day cannot be told the same one twice."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            NEWS_WORKFLOW,
            MakeNews(space=space, slot=slot),
            id=news_schedule_id(slot),
            task_queue=space.task_queue,
            execution_timeout=NEWS_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    hour=[ScheduleRange(at.hour)], minute=[ScheduleRange(at.minute)]
                )
            ],
            time_zone_name=ZONE,
        ),
        policy=SchedulePolicy(
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=NEWS_CATCHUP_WINDOW,
        ),
    )


async def set_up_news_schedules(
    client: Client, space: Space, news: Callable[[], News]
) -> ScheduleChanges | None:
    """Make the space's news have one schedule for each hour of its configuration, and
    none where it is switched off. A file that cannot be read changes nothing."""
    if space not in NEWS_SPACES:
        return None
    try:
        settings = news()
    except ConfigFileError as error:
        log.error("news_unreadable", problem=str(error))
        return None
    hours = settings.at if settings.enabled else ()
    wanted = {
        news_schedule_id(slot): news_schedule(space, slot, at) for slot, at in enumerate(hours)
    }
    changes = await _reconcile(client, NEWS_SCHEDULE_PREFIX, wanted, first_at_once=False)
    log.info(
        "news_schedules_ready",
        created=changes.created,
        updated=changes.updated,
        removed=changes.removed,
    )
    return changes


MARKETS_SCHEDULE_PREFIX = "owner-markets-"
MARKETS_SCHEDULE_ID = f"{MARKETS_SCHEDULE_PREFIX}0"
MARKETS_WORKFLOW_TIMEOUT = timedelta(minutes=10)
# Like the news: yesterday's close is as good at noon as at half past eight.
MARKETS_CATCHUP_WINDOW = timedelta(hours=4)
# From Tuesday to Saturday, Sunday being 0: the morning after each day the markets open.
MARKETS_DAYS = ScheduleRange(2, 6)


def markets_schedule(space: Space, at: time) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            MARKETS_WORKFLOW,
            TellMarkets(space=space, slot=0),
            id=MARKETS_SCHEDULE_ID,
            task_queue=space.task_queue,
            execution_timeout=MARKETS_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    hour=[ScheduleRange(at.hour)],
                    minute=[ScheduleRange(at.minute)],
                    day_of_week=[MARKETS_DAYS],
                )
            ],
            time_zone_name=ZONE,
        ),
        policy=SchedulePolicy(
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=MARKETS_CATCHUP_WINDOW,
        ),
    )


async def set_up_markets_schedule(
    client: Client, space: Space, markets: Callable[[], Markets]
) -> ScheduleChanges | None:
    """Make the space's markets have their schedule, or none where they are switched off.
    A file that cannot be read changes nothing."""
    if space not in MARKETS_SPACES:
        return None
    try:
        settings = markets()
    except ConfigFileError as error:
        log.error("markets_unreadable", problem=str(error))
        return None
    wanted = {MARKETS_SCHEDULE_ID: markets_schedule(space, settings.at)} if settings.enabled else {}
    changes = await _reconcile(client, MARKETS_SCHEDULE_PREFIX, wanted, first_at_once=False)
    log.info(
        "markets_schedule_ready",
        created=changes.created,
        updated=changes.updated,
        removed=changes.removed,
    )
    return changes
