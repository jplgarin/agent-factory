"""The mail sync on a Temporal server (SPEC 5.2, ADR 0001 decision 8): a schedule per mailbox
starts the sync, the workflow makes a few bounded runs, and the gateway asks the space's
worker how the mailboxes are doing. Google and Gmail are played by fakes."""

import asyncio
import base64
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import httpx
import pytest
from temporalio.client import (
    ScheduleActionStartWorkflow,
    ScheduleOverlapPolicy,
    WorkflowHandle,
)
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from apps.shared.space_config import ConfigFileError
from apps.worker.mail_messages import (
    CHECK_WORKFLOW,
    STATUS_WORKFLOW,
    SYNC_WORKFLOW,
    MailboxSynced,
    SyncMailbox,
    SyncOutcome,
)
from apps.worker.mail_workflows import MailSyncWorkflow
from apps.worker.schedules import (
    reconcile_sync_schedules,
    set_up_sync_schedules,
    sync_schedule_id,
)
from apps.worker.worker import DATA_CONVERTER, workflow_runner
from core.domain.mail import Mailbox, MailProviderKind
from tests.db.workflows.conftest import Harness, MailAuth
from tests.db.workflows.sync_before_time_bound import MailSyncBeforeTimeBound
from tests.fixtures.gmail_fake import ADDRESS
from tests.fixtures.google_fake import CLIENT_SECRET, REFRESH_TOKEN
from tests.fixtures.imap_fake import AFTER_LOGIN, PASSWORD, READING, SENT

SUBJECT = "A synthetic subject nobody should store twice"


@pytest.fixture
def box(mail_auth: MailAuth) -> str:
    """The only mailbox of the space's configuration, and one no other test has touched."""
    mail_auth.mailboxes.clear()
    return mail_auth.add_mailbox()


async def start_sync(harness: Harness, box: str, **cadence: Any) -> WorkflowHandle[Any, Any]:
    request = SyncMailbox(space=harness.space, mailbox_id=box, **({"pause_s": 0} | cadence))
    return await harness.client.start_workflow(
        SYNC_WORKFLOW,
        request,
        id=f"test-sync-{box}-{uuid.uuid4().hex[:8]}",
        task_queue=harness.space.task_queue,
        result_type=MailboxSynced,
    )


async def run_sync(harness: Harness, box: str, **cadence: Any) -> MailboxSynced:
    handle = await start_sync(harness, box, **cadence)
    return await asyncio.wait_for(handle.result(), timeout=60)


async def _runs(harness: Harness, workflow_type: str) -> list[tuple[str, str]]:
    return [
        (execution.id, execution.run_id or "")
        async for execution in harness.client.list_workflows(f"WorkflowType = '{workflow_type}'")
    ]


async def _schedules(harness: Harness) -> list[str]:
    return sorted([listed.id async for listed in await harness.client.list_schedules()])


async def _schedules_become(harness: Harness, expected: Sequence[str]) -> None:
    """The list of schedules follows what exists with a small delay."""
    async with asyncio.timeout(30):
        while True:
            if await _schedules(harness) == sorted(expected):
                return
            await asyncio.sleep(0.1)


def _payloads(value: Any) -> list[str]:
    """Every payload in a workflow history, decoded: what Temporal stores of a workflow."""
    found: list[str] = []
    if isinstance(value, dict):
        data = value.get("data")
        if isinstance(data, str) and "metadata" in value:
            found.append(base64.b64decode(data).decode(errors="replace"))
        for inner in value.values():
            found += _payloads(inner)
    elif isinstance(value, list):
        for inner in value:
            found += _payloads(inner)
    return found


async def _stored(harness: Harness, workflow_type: str) -> str:
    """What Temporal keeps of every workflow of that type."""
    async with asyncio.timeout(30):
        while True:
            runs = await _runs(harness, workflow_type)
            if runs:
                break
            await asyncio.sleep(0.2)
    stored: list[str] = []
    for workflow_id, run_id in runs:
        history = await harness.client.get_workflow_handle(
            workflow_id, run_id=run_id
        ).fetch_history()
        stored += _payloads(history.to_json_dict())
    return "\n".join(stored)


# Schedules


async def test_a_schedule_per_mailbox_starts_its_sync_at_once_and_every_five_minutes(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    icloud = mail_auth.add_mailbox(MailProviderKind.ICLOUD)
    await mail_auth.authorise(box)
    for n in range(3):
        mail_auth.gmail.deliver(f"m{n}", subject=SUBJECT)
    mail_auth.imap.deliver(subject=SUBJECT)
    mail_auth.imap.deliver(SENT, subject=SUBJECT)
    changes = await set_up_sync_schedules(
        harness.client, harness.space, lambda: mail_auth.mailboxes
    )
    assert changes is not None
    # One for the Google mailbox and one for the iCloud one.
    assert (sorted(changes.created), changes.updated, changes.removed) == (
        sorted([sync_schedule_id(box), sync_schedule_id(icloud)]),
        [],
        [],
    )

    # The iCloud mailbox is copied too, by the same workflow, and only read.
    await harness.until(
        "SELECT 1 FROM mail_sync_state WHERE mailbox_id = $1 AND last_outcome = 'ok'", icloud
    )
    copied = await harness.conn.fetchval(
        "SELECT count(*) FROM mail_messages WHERE mailbox_id = $1 AND gone_at IS NULL", icloud
    )
    assert copied == 2
    assert mail_auth.imap.verbs() <= READING

    # The first sync does not wait for the first five minutes to pass.
    await harness.until(
        "SELECT 1 FROM mail_sync_state WHERE mailbox_id = $1 AND last_outcome = 'ok'", box
    )
    rows = await harness.conn.fetch(
        "SELECT provider_id FROM mail_messages WHERE mailbox_id = $1 AND gone_at IS NULL", box
    )
    assert {row["provider_id"] for row in rows} == {"m0", "m1", "m2"}

    described = await harness.client.get_schedule_handle(sync_schedule_id(box)).describe()
    schedule = described.schedule
    assert [interval.every for interval in schedule.spec.intervals] == [timedelta(minutes=5)]
    # Two syncs of one mailbox never run at once.
    assert schedule.policy.overlap is ScheduleOverlapPolicy.SKIP
    assert schedule.policy.catchup_window == timedelta(minutes=1)
    action = schedule.action
    assert isinstance(action, ScheduleActionStartWorkflow)
    assert (action.workflow, action.task_queue) == (SYNC_WORKFLOW, harness.space.task_queue)
    assert action.execution_timeout == timedelta(minutes=20)

    # Nothing private is kept by Temporal: not in the schedule and not in the workflow.
    stored = await _stored(harness, SYNC_WORKFLOW)
    assert f'"mailbox_id":"{box}"' in stored
    assert f'"mailbox_id":"{icloud}"' in stored
    tokens = (REFRESH_TOKEN, CLIENT_SECRET, PASSWORD, *mail_auth.google.live_access_tokens)
    for private in (*tokens, ADDRESS, "@example.com", SUBJECT, "Sam Sender"):
        assert private not in stored, private


async def test_the_schedules_follow_the_configuration(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    space, client = harness.space, harness.client
    first = await reconcile_sync_schedules(client, space, [box])
    assert first.created == [sync_schedule_id(box)]
    await _schedules_become(harness, [sync_schedule_id(box)])

    # Set up again, as at every start of the worker: nothing is made twice.
    again = await reconcile_sync_schedules(client, space, [box])
    assert (again.created, again.updated, again.removed) == ([], [sync_schedule_id(box)], [])

    # A mailbox is added and another is taken out of the configuration.
    added = mail_auth.add_mailbox()
    changed = await reconcile_sync_schedules(client, space, [added])
    assert (changed.created, changed.removed) == (
        [sync_schedule_id(added)],
        [sync_schedule_id(box)],
    )
    await _schedules_become(harness, [sync_schedule_id(added)])

    # No mailbox at all: no schedule at all.
    emptied = await reconcile_sync_schedules(client, space, [])
    assert emptied.removed == [sync_schedule_id(added)]
    await _schedules_become(harness, [])


async def test_a_schedule_the_list_does_not_show_yet_is_updated_and_not_made_twice(
    harness: Harness, box: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Right after a schedule is created the list may not show it. Setting up again then
    finds it exists, and brings it up to date."""
    await reconcile_sync_schedules(harness.client, harness.space, [box])

    async def nothing_listed() -> Any:
        async def empty() -> Any:
            return
            yield

        return empty()

    monkeypatch.setattr(harness.client, "list_schedules", nothing_listed)
    again = await reconcile_sync_schedules(harness.client, harness.space, [box])
    assert (again.created, again.updated) == ([], [sync_schedule_id(box)])


async def test_a_schedule_the_owner_paused_stays_paused(harness: Harness, box: str) -> None:
    await reconcile_sync_schedules(harness.client, harness.space, [box])
    handle = harness.client.get_schedule_handle(sync_schedule_id(box))
    await handle.pause(note="paused by the owner")
    await reconcile_sync_schedules(harness.client, harness.space, [box])
    state = (await handle.describe()).schedule.state
    assert (state.paused, state.note) == (True, "paused by the owner")


async def test_a_mailboxes_file_with_a_mistake_removes_no_schedule(
    harness: Harness, box: str
) -> None:
    await reconcile_sync_schedules(harness.client, harness.space, [box])
    await _schedules_become(harness, [sync_schedule_id(box)])

    def unreadable() -> Sequence[Mailbox]:
        raise ConfigFileError("spaces/personal/mailboxes.yaml: not valid YAML")

    assert await set_up_sync_schedules(harness.client, harness.space, unreadable) is None
    assert await _schedules(harness) == [sync_schedule_id(box)]


# The workflow


async def test_a_large_first_sync_is_made_in_several_runs_and_adds_them_up(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    total = 250
    for n in range(total):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    # One start of the schedule may make two runs, of at most a hundred messages each,
    # with a pause between them.
    handle = await start_sync(harness, box, max_runs=2, pause_s=1)
    first = await asyncio.wait_for(handle.result(), timeout=60)
    assert first == MailboxSynced(outcome=SyncOutcome.MORE, fetched=200, stored=200)
    history = await handle.fetch_history()
    pauses = [
        event.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta()
        for event in history.events
        if event.HasField("timer_started_event_attributes")
    ]
    assert pauses == [timedelta(seconds=1)]
    # The next start continues, and ends as soon as the copy is up to date.
    second = await run_sync(harness, box)
    assert second == MailboxSynced(outcome=SyncOutcome.OK, fetched=50, stored=50)
    count = await harness.conn.fetchval(
        "SELECT count(*) FROM mail_messages WHERE mailbox_id = $1 AND gone_at IS NULL", box
    )
    assert count == total
    assert mail_auth.gmail.count("messages.get") == total


async def test_a_start_begins_no_new_run_when_the_next_start_is_near(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    """The schedule leaves a start out while the one before is still going. A start that
    ran into the next one would halve the pace, as the first real sync showed: six runs took
    5 min 6 s, and the start at five minutes was skipped. So a start stops making runs in
    time, and says there is more."""
    await mail_auth.authorise(box)
    for n in range(250):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    # Six runs allowed, but a new one may only begin within thirty seconds of the start,
    # and the pause before it is thirty seconds: the pause alone would take it past that.
    handle = await start_sync(harness, box, max_runs=6, pause_s=30, runs_within_s=30)
    result = await asyncio.wait_for(handle.result(), timeout=60)
    assert result == MailboxSynced(outcome=SyncOutcome.MORE, fetched=100, stored=100)
    history = await handle.fetch_history()
    assert not [e for e in history.events if e.HasField("timer_started_event_attributes")]
    # With time left, the same start goes on.
    assert (await run_sync(harness, box, runs_within_s=60)).outcome is SyncOutcome.OK


async def test_a_sync_started_before_runs_were_bounded_by_time_goes_on_as_it_began(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    """A workflow that is under way when the worker is updated is replayed by the new
    code. It must take the same steps as the code that started it, or Temporal stops it.
    The history here is recorded by the workflow as it was, with an input under which the
    workflow of today would stop after one run."""
    await mail_auth.authorise(box)
    for n in range(250):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    old_queue = f"before-time-bound-{uuid.uuid4().hex[:8]}"
    before = Worker(
        harness.client,
        task_queue=old_queue,
        workflows=[MailSyncBeforeTimeBound],
        activities=list(mail_auth.sync.all()),
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    request = SyncMailbox(
        space=harness.space, mailbox_id=box, max_runs=3, pause_s=1, runs_within_s=0
    )
    async with before:
        handle = await harness.client.start_workflow(
            SYNC_WORKFLOW,
            request,
            id=f"test-sync-old-{box}",
            task_queue=old_queue,
            result_type=MailboxSynced,
        )
        recorded = await asyncio.wait_for(handle.result(), timeout=60)
    assert recorded == MailboxSynced(outcome=SyncOutcome.OK, fetched=250, stored=250)
    replayer = Replayer(
        workflows=[MailSyncWorkflow],
        workflow_runner=workflow_runner(),
        data_converter=DATA_CONVERTER,
    )
    await replayer.replay_workflow(await handle.fetch_history())


async def test_a_run_that_did_not_do_its_work_is_not_repeated_at_once(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    """Nobody authorised the mailbox. The workflow makes one run, says so and ends: the
    next try comes with the schedule, not in a loop."""
    handle = await start_sync(harness, box)
    result = await asyncio.wait_for(handle.result(), timeout=60)
    assert result == MailboxSynced(outcome=SyncOutcome.NOT_AUTHORISED)
    history = await handle.fetch_history()
    scheduled = [
        e for e in history.events if e.HasField("activity_task_scheduled_event_attributes")
    ]
    assert len(scheduled) == 1
    # One attempt: the activity itself is not retried by Temporal either.
    attributes = scheduled[0].activity_task_scheduled_event_attributes
    assert attributes.retry_policy.maximum_attempts == 1


async def test_a_recorded_sync_replays_against_the_current_code(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    for n in range(120):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    handle = await start_sync(harness, box)
    assert (await asyncio.wait_for(handle.result(), timeout=60)).outcome is SyncOutcome.OK
    replayer = Replayer(
        workflows=[MailSyncWorkflow],
        workflow_runner=workflow_runner(),
        data_converter=DATA_CONVERTER,
    )
    await replayer.replay_workflow(await handle.fetch_history())


# What the owner is told, through the gateway


async def test_the_gateway_asks_the_worker_how_the_mailboxes_are_doing(
    harness: Harness, mail_auth: MailAuth, gateway: httpx.AsyncClient, box: str
) -> None:
    icloud = mail_auth.add_mailbox(MailProviderKind.ICLOUD)
    before = (await gateway.get("/mailboxes")).json()["mailboxes"]
    # Nothing is stored for the Google mailbox yet. The iCloud one needs nothing stored:
    # its worker was given the password.
    assert [(m["mailbox_id"], m["authorised"], m["last_run_at"]) for m in before] == [
        (box, False, None),
        (icloud, True, None),
    ]
    await mail_auth.authorise(box)
    for n in range(3):
        mail_auth.gmail.deliver(f"m{n}", subject=SUBJECT)
    assert (await run_sync(harness, box)).outcome is SyncOutcome.OK

    response = await gateway.get("/mailboxes")
    assert response.status_code == 200
    synced, other = response.json()["mailboxes"]
    assert (synced["mailbox_id"], synced["provider"], synced["authorised"]) == (box, "gmail", True)
    assert (synced["phase"], synced["last_outcome"], synced["messages"]) == ("incremental", "ok", 3)
    assert synced["needs_authorisation"] is False
    assert synced["last_ok_at"] == synced["last_run_at"] is not None
    assert (other["mailbox_id"], other["provider"], other["authorised"]) == (
        icloud,
        "icloud",
        True,
    )

    # The answer, and what Temporal keeps of the question, hold nothing private.
    stored = await _stored(harness, STATUS_WORKFLOW)
    tokens = (REFRESH_TOKEN, CLIENT_SECRET, *mail_auth.google.live_access_tokens)
    for private in (*tokens, "@example.com", SUBJECT, "Sam Sender"):
        assert private not in response.text, private
        assert private not in stored, private


async def test_the_gateway_has_the_worker_check_an_icloud_password_once(
    harness: Harness, mail_auth: MailAuth, gateway: httpx.AsyncClient
) -> None:
    """`af mailbox check`, from the gateway's route to the mail server and back."""
    mail_auth.mailboxes.clear()
    icloud = mail_auth.add_mailbox(MailProviderKind.ICLOUD)
    response = await gateway.post(f"/mailboxes/{icloud}/check")
    assert response.status_code == 200
    assert response.json() == {
        "outcome": "ok",
        "detail": None,
        "capabilities": [name.upper() for name in AFTER_LOGIN],
        "sent": "marked",
        "folders": [],
        "follows_changes": True,
        "drafts": "marked",
    }
    assert (mail_auth.imap.logins, mail_auth.imap.count("LOGOUT")) == (1, 1)

    # A server that refuses: an answer like any other, and still one login per check.
    mail_auth.imap.login_refusal = "[AUTHENTICATIONFAILED] Authentication failed."
    refused = await gateway.post(f"/mailboxes/{icloud}/check")
    assert (refused.status_code, refused.json()["outcome"]) == (200, "credential_refused")
    assert mail_auth.imap.logins == 2
    listed = (await gateway.get("/mailboxes")).json()["mailboxes"]
    assert [(m["mailbox_id"], m["needs_authorisation"]) for m in listed] == [(icloud, True)]
    # The sync leaves the mailbox alone now.
    assert (await run_sync(harness, icloud)).outcome is SyncOutcome.CREDENTIAL_REFUSED
    assert mail_auth.imap.logins == 2

    missing = await gateway.post("/mailboxes/nobody_configured/check")
    assert missing.status_code == 404

    # Temporal does not repeat a check that failed: each try is a login.
    runs = await _runs(harness, CHECK_WORKFLOW)
    assert len(runs) == 3
    for workflow_id, run_id in runs:
        history = await harness.client.get_workflow_handle(
            workflow_id, run_id=run_id
        ).fetch_history()
        (scheduled,) = [
            e for e in history.events if e.HasField("activity_task_scheduled_event_attributes")
        ]
        attributes = scheduled.activity_task_scheduled_event_attributes
        assert attributes.retry_policy.maximum_attempts == 1
    # And it keeps nothing private of the question or of the answer.
    stored = await _stored(harness, CHECK_WORKFLOW)
    assert f'"mailbox_id":"{icloud}"' in stored
    for private in (PASSWORD, "@example.com", "alex.example"):
        assert private not in stored, private
        assert private not in response.text, private
