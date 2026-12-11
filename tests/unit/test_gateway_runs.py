"""How the gateway talks to Temporal about one space's runs (apps/gateway/runs.py)."""

import uuid
from typing import Any, cast

import pytest
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from apps.cli.__main__ import SEND_TIMEOUT_S
from apps.gateway.runs import (
    MAIL_DRAFTS_TIMEOUT,
    MAIL_SEND_TIMEOUT,
    MAILBOX_AUTH_BEGIN_TIMEOUT,
    MAILBOX_AUTH_COMPLETE_TIMEOUT,
    MAILBOX_CHECK_TIMEOUT,
    MAILBOX_STATUS_TIMEOUT,
    TemporalRuns,
)
from apps.worker.jobs_messages import (
    JOBS_LIST_WORKFLOW,
    JOBS_REPORT_WORKFLOW,
    JobsListed,
    ListJobs,
    ReportOutcome,
    ReportWritten,
)
from apps.worker.mail_digest_messages import (
    DIGEST_WORKFLOW,
    SHADOW_WORKFLOW,
    DigestRequest,
    MailDigest,
    ShadowRecord,
    ShadowRequest,
)
from apps.worker.mail_digest_workflows import READ_TIMEOUT as DIGEST_READ_TIMEOUT
from apps.worker.mail_messages import (
    CHECK_WORKFLOW,
    STATUS_WORKFLOW,
    CheckMailbox,
    MailboxChecked,
    MailboxStates,
    MailboxStatusRequest,
    SyncOutcome,
)
from apps.worker.mail_send_messages import (
    DRAFTS_WORKFLOW,
    SEND_WORKFLOW,
    SHOW_WORKFLOW,
    DraftSent,
    DraftShown,
    DraftsListed,
    ListDrafts,
    SendDraft,
    SendOutcome,
    ShowDraft,
)
from apps.worker.mail_send_workflows import READ_TIMEOUT, SEND_TIMEOUT
from apps.worker.mail_sending import PROVIDER_BUDGET_S
from apps.worker.mail_sync import CHECK_BUDGET_S
from apps.worker.mail_triage_messages import TRIAGE_LIST_WORKFLOW, ListTriage, TriageListed
from apps.worker.mail_workflows import CHECK_TIMEOUT
from apps.worker.mailbox_messages import (
    BEGIN_WORKFLOW,
    COMPLETE_WORKFLOW,
    AuthOutcome,
    BeginMailboxAuth,
    CompleteMailboxAuth,
    MailboxAuthBegun,
    MailboxAuthResult,
)
from apps.worker.messages import APPROVAL_SIGNAL, WORKFLOW, ApprovalDecision, RunRequest
from core.domain.space import Space
from core.domain.task import TaskOrigin
from core.orchestration.brief import TaskBrief
from tests.unit.runtime_fakes import SPEC


class FakeHandle:
    def __init__(self, client: "FakeClient") -> None:
        self._client = client

    async def signal(self, name: str, arg: Any) -> None:
        if self._client.signal_error is not None:
            raise self._client.signal_error
        self._client.signals.append((name, arg))


class FakeClient:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.signals: list[tuple[str, Any]] = []
        self.handles: list[str] = []
        self.start_error: Exception | None = None
        self.answer: Any = None
        self.signal_error: Exception | None = None

    async def start_workflow(self, workflow: str, arg: Any, **options: Any) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started.append({"workflow": workflow, "arg": arg, **options})

    async def execute_workflow(self, workflow: str, arg: Any, **options: Any) -> Any:
        if self.start_error is not None:
            raise self.start_error
        self.started.append({"workflow": workflow, "arg": arg, **options})
        return self.answer

    def get_workflow_handle(self, workflow_id: str) -> FakeHandle:
        self.handles.append(workflow_id)
        return FakeHandle(self)


def runs(client: FakeClient, space: Space = Space.PERSONAL) -> TemporalRuns:
    return TemporalRuns(cast(Client, client), space)


def request(space: Space = Space.PERSONAL) -> RunRequest:
    return RunRequest(
        space=space,
        task_id=uuid.uuid4(),
        agent_id=f"email.{space.value}",
        brief=TaskBrief(objective="Triage the newest message."),
        budget=SPEC.budgets,
        origin=TaskOrigin.API,
        requested_by="owner",
    )


async def test_a_task_starts_as_a_workflow_named_after_it_on_its_spaces_queue() -> None:
    client = FakeClient()
    task = request()
    await runs(client).start(task)
    (started,) = client.started
    assert started == {
        "workflow": WORKFLOW,
        "arg": task,
        "id": str(task.task_id),
        "task_queue": Space.PERSONAL.task_queue,
        # A task ID is never run a second time, also not after its run has ended.
        "id_reuse_policy": WorkflowIDReusePolicy.REJECT_DUPLICATE,
    }


async def test_starting_a_task_that_has_started_already_changes_nothing() -> None:
    client = FakeClient()
    client.start_error = WorkflowAlreadyStartedError("id", WORKFLOW)
    await runs(client).start(request())


async def test_a_start_that_fails_is_not_hidden() -> None:
    client = FakeClient()
    client.start_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    with pytest.raises(RPCError):
        await runs(client).start(request())


async def test_a_task_of_the_other_space_is_never_started() -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="its own space"):
        await runs(client, Space.SYNAPTION).start(request(Space.PERSONAL))
    assert client.started == []


async def test_a_decision_is_signalled_to_the_tasks_workflow() -> None:
    client = FakeClient()
    task_id = uuid.uuid4()
    decision = ApprovalDecision(approval_id=uuid.uuid4(), approved=True)
    assert await runs(client).decide(task_id, decision) is True
    assert client.handles == [str(task_id)]
    assert client.signals == [(APPROVAL_SIGNAL, decision)]


async def test_a_decision_for_a_run_that_has_ended_is_reported_as_not_delivered() -> None:
    client = FakeClient()
    client.signal_error = RPCError("gone", RPCStatusCode.NOT_FOUND, b"")
    decision = ApprovalDecision(approval_id=uuid.uuid4(), approved=False)
    assert await runs(client).decide(uuid.uuid4(), decision) is False


async def test_a_decision_that_could_not_be_sent_is_not_reported_as_delivered() -> None:
    client = FakeClient()
    client.signal_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    decision = ApprovalDecision(approval_id=uuid.uuid4(), approved=True)
    with pytest.raises(RPCError):
        await runs(client).decide(uuid.uuid4(), decision)


def _begin(space: Space = Space.PERSONAL) -> BeginMailboxAuth:
    return BeginMailboxAuth(
        space=space,
        mailbox_id="personal_gmail",
        redirect_uri="http://127.0.0.1:53682",
        requested_by="owner",
    )


def _complete(space: Space = Space.PERSONAL) -> CompleteMailboxAuth:
    return CompleteMailboxAuth(space=space, state="s" * 43, code="code", requested_by="owner")


async def test_an_authorisation_is_asked_of_the_spaces_worker_and_waited_for_briefly() -> None:
    client = FakeClient()
    client.answer = MailboxAuthBegun(refused=AuthOutcome.UNKNOWN_MAILBOX)
    assert await runs(client).begin_mailbox_auth(_begin()) == client.answer
    client.answer = MailboxAuthResult(outcome=AuthOutcome.AUTHORISED, mailbox_id="personal_gmail")
    assert await runs(client).complete_mailbox_auth(_complete()) == client.answer
    begun, completed = client.started
    assert (begun["workflow"], begun["arg"], begun["result_type"]) == (
        BEGIN_WORKFLOW,
        _begin(),
        MailboxAuthBegun,
    )
    assert (completed["workflow"], completed["arg"], completed["result_type"]) == (
        COMPLETE_WORKFLOW,
        _complete(),
        MailboxAuthResult,
    )
    for started, limit in (
        (begun, MAILBOX_AUTH_BEGIN_TIMEOUT),
        (completed, MAILBOX_AUTH_COMPLETE_TIMEOUT),
    ):
        assert started["task_queue"] == Space.PERSONAL.task_queue
        # A worker that is down must not leave the owner waiting.
        assert started["execution_timeout"] == limit
        assert limit.total_seconds() <= 60
    assert begun["id"] != completed["id"]


async def test_a_mailbox_of_the_other_space_is_never_asked_for() -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="its own space"):
        await runs(client, Space.SYNAPTION).begin_mailbox_auth(_begin(Space.PERSONAL))
    with pytest.raises(ValueError, match="its own space"):
        await runs(client, Space.SYNAPTION).complete_mailbox_auth(_complete(Space.PERSONAL))
    assert client.started == []


async def test_a_worker_that_does_not_answer_is_not_hidden() -> None:
    client = FakeClient()
    client.start_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    with pytest.raises(RPCError):
        await runs(client).begin_mailbox_auth(_begin())
    with pytest.raises(RPCError):
        await runs(client).complete_mailbox_auth(_complete())


async def test_the_spaces_worker_is_asked_how_its_mailboxes_are_doing() -> None:
    client = FakeClient()
    client.answer = MailboxStates(configured=False)
    request = MailboxStatusRequest(space=Space.PERSONAL)
    assert await runs(client).mailbox_status(request) == client.answer
    (asked,) = client.started
    assert (asked["workflow"], asked["arg"], asked["result_type"]) == (
        STATUS_WORKFLOW,
        request,
        MailboxStates,
    )
    assert asked["task_queue"] == Space.PERSONAL.task_queue
    # A worker that is down must not leave the owner waiting.
    assert asked["execution_timeout"] == MAILBOX_STATUS_TIMEOUT
    assert MAILBOX_STATUS_TIMEOUT.total_seconds() <= 30
    await runs(client).mailbox_status(request)
    assert client.started[0]["id"] != client.started[1]["id"]


async def test_the_spaces_worker_is_asked_to_check_a_mailbox_and_given_time_to_log_in() -> None:
    client = FakeClient()
    client.answer = MailboxChecked(outcome=SyncOutcome.OK, sent="marked")
    request = CheckMailbox(space=Space.PERSONAL, mailbox_id="personal_icloud", requested_by="owner")
    assert await runs(client).check_mailbox(request) == client.answer
    (asked,) = client.started
    assert (asked["workflow"], asked["arg"], asked["result_type"]) == (
        CHECK_WORKFLOW,
        request,
        MailboxChecked,
    )
    assert asked["task_queue"] == Space.PERSONAL.task_queue
    assert asked["id"].startswith("mailbox-check-")
    # Longer than the worker gives the check itself, and still an end.
    assert asked["execution_timeout"] == MAILBOX_CHECK_TIMEOUT
    assert CHECK_BUDGET_S < CHECK_TIMEOUT.total_seconds() < MAILBOX_CHECK_TIMEOUT.total_seconds()
    assert MAILBOX_CHECK_TIMEOUT.total_seconds() <= 90
    with pytest.raises(ValueError, match="in its own space"):
        await runs(client, Space.SYNAPTION).check_mailbox(request)
    assert len(client.started) == 1
    client.start_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    with pytest.raises(RPCError):
        await runs(client).check_mailbox(request)


async def test_the_mailboxes_of_the_other_space_are_never_asked_about() -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="in that space"):
        await runs(client, Space.SYNAPTION).mailbox_status(
            MailboxStatusRequest(space=Space.PERSONAL)
        )
    assert client.started == []
    client.start_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    with pytest.raises(RPCError):
        await runs(client).mailbox_status(MailboxStatusRequest(space=Space.PERSONAL))


async def test_the_spaces_worker_is_asked_what_the_agent_said_about_its_mail() -> None:
    client = FakeClient()
    client.answer = TriageListed()
    listing = ListTriage(space=Space.PERSONAL, limit=7)
    assert await runs(client).list_triage(listing) == client.answer
    (asked,) = client.started
    assert (asked["workflow"], asked["arg"], asked["result_type"]) == (
        TRIAGE_LIST_WORKFLOW,
        listing,
        TriageListed,
    )
    assert asked["task_queue"] == Space.PERSONAL.task_queue
    assert asked["id"].startswith("mail-triage-listed-")
    assert asked["execution_timeout"] == MAIL_DRAFTS_TIMEOUT
    with pytest.raises(ValueError, match="in that space"):
        await runs(client, Space.SYNAPTION).list_triage(listing)
    assert len(client.started) == 1


async def test_the_spaces_worker_is_asked_for_its_job_applications() -> None:
    client = FakeClient()
    client.answer = JobsListed(enabled=True)
    asking = ListJobs(space=Space.PERSONAL)
    assert await runs(client).list_jobs(asking) == client.answer
    (asked,) = client.started
    assert (asked["workflow"], asked["arg"], asked["result_type"]) == (
        JOBS_LIST_WORKFLOW,
        asking,
        JobsListed,
    )
    assert asked["task_queue"] == Space.PERSONAL.task_queue
    assert asked["id"].startswith("job-tracker-listed-")
    with pytest.raises(ValueError, match="in that space"):
        await runs(client, Space.SYNAPTION).list_jobs(asking)
    assert len(client.started) == 1


async def test_the_spaces_worker_is_asked_to_write_the_report_of_the_applications() -> None:
    client = FakeClient()
    client.answer = ReportWritten(outcome=ReportOutcome.WRITTEN, applications=3)
    asking = ListJobs(space=Space.PERSONAL)
    assert await runs(client).write_job_report(asking) == client.answer
    (asked,) = client.started
    assert (asked["workflow"], asked["arg"], asked["result_type"]) == (
        JOBS_REPORT_WORKFLOW,
        asking,
        ReportWritten,
    )
    assert asked["task_queue"] == Space.PERSONAL.task_queue
    assert asked["id"].startswith("job-tracker-reported-")
    with pytest.raises(ValueError, match="that space's worker"):
        await runs(client, Space.SYNAPTION).write_job_report(asking)
    assert len(client.started) == 1


async def test_the_spaces_worker_is_asked_for_its_digest_and_its_shadow_record() -> None:
    client = FakeClient()
    client.answer = ShadowRecord()
    day, record = (
        DigestRequest(space=Space.PERSONAL, until_now=True),
        ShadowRequest(space=Space.PERSONAL, limit=7),
    )
    assert await runs(client).mail_shadow(record) == client.answer
    await runs(client).mail_digest(day)
    shadow, digest = client.started
    assert (shadow["workflow"], shadow["arg"], shadow["result_type"]) == (
        SHADOW_WORKFLOW,
        record,
        ShadowRecord,
    )
    assert (digest["workflow"], digest["arg"], digest["result_type"]) == (
        DIGEST_WORKFLOW,
        day,
        MailDigest,
    )
    for asked, name in ((shadow, "mail-shadow-"), (digest, "mail-digest-")):
        assert asked["task_queue"] == Space.PERSONAL.task_queue
        assert asked["id"].startswith(name)
        assert asked["execution_timeout"] == MAIL_DRAFTS_TIMEOUT
    assert DIGEST_READ_TIMEOUT < MAIL_DRAFTS_TIMEOUT
    with pytest.raises(ValueError, match="in that space"):
        await runs(client, Space.SYNAPTION).mail_digest(day)
    with pytest.raises(ValueError, match="in that space"):
        await runs(client, Space.SYNAPTION).mail_shadow(record)
    assert len(client.started) == 2


DRAFT, SEAL = "3fa9c2d1e0b4" + "a" * 52, "5ea1" + "0" * 60


async def test_the_spaces_worker_is_asked_for_its_drafts_and_for_one_of_them() -> None:
    client = FakeClient()
    client.answer = DraftsListed()
    listing = ListDrafts(space=Space.PERSONAL)
    assert await runs(client).list_drafts(listing) == client.answer
    client.answer = DraftShown(outcome=SendOutcome.NO_SUCH_DRAFT)
    showing = ShowDraft(space=Space.PERSONAL, draft_id=DRAFT[:12])
    assert await runs(client).show_draft(showing) == client.answer
    listed, shown = client.started
    assert (listed["workflow"], listed["arg"], listed["result_type"]) == (
        DRAFTS_WORKFLOW,
        listing,
        DraftsListed,
    )
    assert (shown["workflow"], shown["arg"], shown["result_type"]) == (
        SHOW_WORKFLOW,
        showing,
        DraftShown,
    )
    for asked, name in ((listed, "mail-drafts-"), (shown, "mail-draft-shown-")):
        assert asked["task_queue"] == Space.PERSONAL.task_queue
        assert asked["id"].startswith(name)
        assert asked["execution_timeout"] == MAIL_DRAFTS_TIMEOUT
    assert READ_TIMEOUT < MAIL_DRAFTS_TIMEOUT
    with pytest.raises(ValueError, match="in that space"):
        await runs(client, Space.SYNAPTION).list_drafts(listing)
    with pytest.raises(ValueError, match="in its own space"):
        await runs(client, Space.SYNAPTION).show_draft(showing)
    assert len(client.started) == 2
    client.start_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    with pytest.raises(RPCError):
        await runs(client).list_drafts(listing)
    with pytest.raises(RPCError):
        await runs(client).show_draft(showing)


async def test_the_spaces_worker_is_asked_to_send_a_draft_and_given_time_to_do_it() -> None:
    client = FakeClient()
    client.answer = DraftSent(outcome=SendOutcome.SENT, mailbox_id="personal_gmail")
    request = SendDraft(space=Space.PERSONAL, draft_id=DRAFT, seal=SEAL, requested_by="owner")
    assert await runs(client).send_draft(request) == client.answer
    (asked,) = client.started
    assert (asked["workflow"], asked["arg"], asked["result_type"]) == (
        SEND_WORKFLOW,
        request,
        DraftSent,
    )
    assert asked["task_queue"] == Space.PERSONAL.task_queue
    assert asked["id"].startswith("mail-draft-send-")
    assert asked["execution_timeout"] == MAIL_SEND_TIMEOUT
    # Each waits a little longer than the one it asks: the worker for the mailbox, three
    # times, the gateway for the worker, and the command for the gateway.
    assert SEND_TIMEOUT.total_seconds() > 3 * PROVIDER_BUDGET_S
    assert SEND_TIMEOUT < MAIL_SEND_TIMEOUT
    assert MAIL_SEND_TIMEOUT.total_seconds() < SEND_TIMEOUT_S
    with pytest.raises(ValueError, match="in its own space"):
        await runs(client, Space.SYNAPTION).send_draft(request)
    assert len(client.started) == 1
    client.start_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    with pytest.raises(RPCError):
        await runs(client).send_draft(request)


async def test_asking_twice_for_a_send_is_two_requests_to_the_worker() -> None:
    """The gateway does not decide whether a draft was sent already. The worker does, from
    what it wrote down before it asked the mailbox."""
    client = FakeClient()
    client.answer = DraftSent(outcome=SendOutcome.ALREADY_SENT)
    request = SendDraft(space=Space.PERSONAL, draft_id=DRAFT, seal=SEAL, requested_by="owner")
    await runs(client).send_draft(request)
    await runs(client).send_draft(request)
    first, second = client.started
    assert first["id"] != second["id"]
