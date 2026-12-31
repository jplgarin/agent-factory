"""How the gateway reaches the runs of one space in Temporal (ADR 0001)."""

from datetime import timedelta
from typing import Protocol
from uuid import UUID, uuid4

from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from apps.worker.brain_messages import (
    BRAIN_FORGET_WORKFLOW,
    BRAIN_KEEP_WORKFLOW,
    BRAIN_SHOW_WORKFLOW,
    BrainShown,
    EntryForgotten,
    EntryKept,
    ForgetEntry,
    KeepEntry,
    ShowBrain,
)
from apps.worker.facts_messages import (
    FACT_WORKFLOW,
    FACTS_LIST_WORKFLOW,
    FactsListed,
    ListFacts,
    MakeFact,
)
from apps.worker.jobs_messages import (
    JOBS_LIST_WORKFLOW,
    JOBS_MERGE_WORKFLOW,
    JOBS_REPORT_WORKFLOW,
    JOBS_SET_STATUS_WORKFLOW,
    ApplicationsMerged,
    JobsListed,
    JobStatusSet,
    ListJobs,
    MergeApplications,
    ReportWritten,
    SetJobStatus,
)
from apps.worker.mail_digest_messages import (
    DIGEST_WORKFLOW,
    SHADOW_WORKFLOW,
    DigestRequest,
    MailDigest,
    ShadowRecord,
    ShadowRequest,
)
from apps.worker.mail_messages import (
    CHECK_WORKFLOW,
    STATUS_WORKFLOW,
    CheckMailbox,
    MailboxChecked,
    MailboxStates,
    MailboxStatusRequest,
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
    ShowDraft,
)
from apps.worker.mail_triage_messages import TRIAGE_LIST_WORKFLOW, ListTriage, TriageListed
from apps.worker.mailbox_messages import (
    BEGIN_WORKFLOW,
    COMPLETE_WORKFLOW,
    BeginMailboxAuth,
    CompleteMailboxAuth,
    MailboxAuthBegun,
    MailboxAuthResult,
)
from apps.worker.markets_messages import (
    MARKETS_LIST_WORKFLOW,
    MARKETS_WORKFLOW,
    ListMarkets,
    MarketsListed,
    TellMarkets,
)
from apps.worker.messages import APPROVAL_SIGNAL, WORKFLOW, ApprovalDecision, RunRequest
from apps.worker.messaging_messages import (
    BRIEF_WORKFLOW,
    RECENT_WORKFLOW,
    BriefSent,
    RecentMessages,
    SendBrief,
    WhatWasSaid,
)
from apps.worker.news_messages import (
    NEWS_FEEDS_WORKFLOW,
    NEWS_LIST_WORKFLOW,
    NEWS_WORKFLOW,
    FeedsRead,
    ListNews,
    MakeNews,
    NewsListed,
    ReadFeeds,
)
from apps.worker.spend_messages import SPEND_WORKFLOW, SpendRead, SpendRequest
from core.domain.space import Space

# How long the gateway waits for the space's worker to answer. A worker that is down does
# not answer, and the owner should hear that soon.
MAILBOX_AUTH_BEGIN_TIMEOUT = timedelta(seconds=20)
MAILBOX_AUTH_COMPLETE_TIMEOUT = timedelta(seconds=45)
MAILBOX_STATUS_TIMEOUT = timedelta(seconds=20)
# The worker logs in to the mail server, which may take its time to refuse.
MAILBOX_CHECK_TIMEOUT = timedelta(seconds=70)
# The worker reads its database, and asks no provider.
MAIL_DRAFTS_TIMEOUT = timedelta(seconds=20)
# The one id a fact asked for by hand is made under.
FACT_BY_HAND = "owner-fact-by-hand"
# The same as a fact of the schedule has (apps/worker/schedules.py).
FACT_WORKFLOW_TIMEOUT = timedelta(minutes=30)
# The one id the news asked for by hand is told under, and the limits of the schedule's.
NEWS_BY_HAND = "owner-news-by-hand"
NEWS_WORKFLOW_TIMEOUT = timedelta(minutes=15)
FEEDS_TIMEOUT = timedelta(seconds=120)
# The one id the markets asked for by hand are told under, and the limits of the schedule's.
MARKETS_BY_HAND = "owner-markets-by-hand"
MARKETS_WORKFLOW_TIMEOUT = timedelta(minutes=10)
# The worker reads the report that is there and writes the new one.
JOB_REPORT_TIMEOUT = timedelta(seconds=90)
# The worker asks the mailbox three times: whether it holds the draft, to send it, and
# to file it.
MAIL_SEND_TIMEOUT = timedelta(seconds=85)


class Runs(Protocol):
    async def start(self, request: RunRequest) -> None:
        """Start the workflow of a task. Starting the same task again changes nothing."""
        ...

    async def decide(self, task_id: UUID, decision: ApprovalDecision) -> bool:
        """Tell the task's workflow the owner's decision. False if no run is there to hear
        it any more: it ended, or the approval had expired for it."""
        ...

    async def begin_mailbox_auth(self, request: BeginMailboxAuth) -> MailboxAuthBegun:
        """Ask the space's worker to open an authorisation of one of its mailboxes."""
        ...

    async def complete_mailbox_auth(self, request: CompleteMailboxAuth) -> MailboxAuthResult:
        """Hand the space's worker the code the owner came back with."""
        ...

    async def mailbox_status(self, request: MailboxStatusRequest) -> MailboxStates:
        """Ask the space's worker how its mailboxes are doing."""
        ...

    async def check_mailbox(self, request: CheckMailbox) -> MailboxChecked:
        """Ask the space's worker to log in to one of its mailboxes' server once."""
        ...

    async def list_drafts(self, request: ListDrafts) -> DraftsListed:
        """Ask the space's worker which drafts its mailboxes were given."""
        ...

    async def list_triage(self, request: ListTriage) -> TriageListed:
        """Ask the space's worker what the email agent said about its latest mail."""
        ...

    async def mail_digest(self, request: DigestRequest) -> MailDigest:
        """Ask the space's worker for the digest of a day of its mail."""
        ...

    async def mail_shadow(self, request: ShadowRequest) -> ShadowRecord:
        """Ask the space's worker what it recorded in shadow mode."""
        ...

    async def send_brief(self, request: SendBrief) -> BriefSent:
        """Have the space's worker say the owner's brief, or show what it would say."""
        ...

    async def what_was_said(self, request: RecentMessages) -> WhatWasSaid:
        """Ask the space's worker what its channel to the owner has done."""
        ...

    async def list_facts(self, request: ListFacts) -> FactsListed:
        """Ask the space's worker what it told the owner and what it turned down."""
        ...

    async def make_fact(self, request: MakeFact) -> bool:
        """Start the making of one fact now and do not wait for it, which takes a minute
        or two. False if one asked for by hand is being made already."""
        ...

    async def list_news(self, request: ListNews) -> NewsListed:
        """Ask the space's worker what news it told the owner."""
        ...

    async def make_news(self, request: MakeNews) -> bool:
        """Start the telling of the news now and do not wait for it. False if one asked
        for by hand is being made already."""
        ...

    async def read_feeds(self, request: ReadFeeds) -> FeedsRead:
        """Ask the space's worker how each of the owner's feeds answers now."""
        ...

    async def list_markets(self, request: ListMarkets) -> MarketsListed:
        """Ask the space's worker what it told the owner of the markets."""
        ...

    async def tell_markets(self, request: TellMarkets) -> bool:
        """Start the telling of the markets now and do not wait for it. False if one asked
        for by hand is being made already."""
        ...

    async def read_spend(self, request: SpendRequest) -> SpendRead:
        """Ask the space's worker what its agents have cost."""
        ...

    async def list_jobs(self, request: ListJobs) -> JobsListed:
        """Ask the space's worker for the job applications it has on record."""
        ...

    async def write_job_report(self, request: ListJobs) -> ReportWritten:
        """Have the space's worker write the report of the job applications now."""
        ...

    async def set_job_status(self, request: SetJobStatus) -> JobStatusSet:
        """Have the space's worker write the status the owner gave an application."""
        ...

    async def merge_job_applications(self, request: MergeApplications) -> ApplicationsMerged:
        """Ask the space's worker which job applications are the same one."""
        ...

    async def show_brain(self, request: ShowBrain) -> BrainShown:
        """Ask the space's worker what its owner told his agents to keep in mind."""
        ...

    async def keep_in_brain(self, request: KeepEntry) -> EntryKept:
        """Have the space's worker keep one line of the owner's, if its rules let it."""
        ...

    async def forget_from_brain(self, request: ForgetEntry) -> EntryForgotten:
        """Have the space's worker take one entry of the brain back."""
        ...

    async def show_draft(self, request: ShowDraft) -> DraftShown:
        """Ask the space's worker for one draft as its recipient would get it."""
        ...

    async def send_draft(self, request: SendDraft) -> DraftSent:
        """Have the space's worker send one draft, under the seal the owner approved."""
        ...


class TemporalRuns:
    """One space's runs. The client is connected to that space's namespace only."""

    def __init__(self, client: Client, space: Space) -> None:
        self._client = client
        self._space = space

    async def start(self, request: RunRequest) -> None:
        if request.space is not self._space:
            raise ValueError("a task is started in its own space")
        try:
            await self._client.start_workflow(
                WORKFLOW,
                request,
                id=str(request.task_id),
                task_queue=self._space.task_queue,
                # A task runs once. Its ID is not used again after it has ended.
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        except WorkflowAlreadyStartedError:
            return

    async def decide(self, task_id: UUID, decision: ApprovalDecision) -> bool:
        try:
            await self._client.get_workflow_handle(str(task_id)).signal(APPROVAL_SIGNAL, decision)
        except RPCError as error:
            if error.status is RPCStatusCode.NOT_FOUND:
                return False
            raise
        return True

    async def begin_mailbox_auth(self, request: BeginMailboxAuth) -> MailboxAuthBegun:
        if request.space is not self._space:
            raise ValueError("a mailbox is authorised in its own space")
        return await self._client.execute_workflow(
            BEGIN_WORKFLOW,
            request,
            id=f"mailbox-auth-begin-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=MailboxAuthBegun,
            execution_timeout=MAILBOX_AUTH_BEGIN_TIMEOUT,
        )

    async def complete_mailbox_auth(self, request: CompleteMailboxAuth) -> MailboxAuthResult:
        if request.space is not self._space:
            raise ValueError("a mailbox is authorised in its own space")
        return await self._client.execute_workflow(
            COMPLETE_WORKFLOW,
            request,
            id=f"mailbox-auth-complete-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=MailboxAuthResult,
            execution_timeout=MAILBOX_AUTH_COMPLETE_TIMEOUT,
        )

    async def mailbox_status(self, request: MailboxStatusRequest) -> MailboxStates:
        if request.space is not self._space:
            raise ValueError("a space's mailboxes are asked about in that space")
        return await self._client.execute_workflow(
            STATUS_WORKFLOW,
            request,
            id=f"mailbox-status-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=MailboxStates,
            execution_timeout=MAILBOX_STATUS_TIMEOUT,
        )

    async def check_mailbox(self, request: CheckMailbox) -> MailboxChecked:
        if request.space is not self._space:
            raise ValueError("a mailbox is checked in its own space")
        return await self._client.execute_workflow(
            CHECK_WORKFLOW,
            request,
            id=f"mailbox-check-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=MailboxChecked,
            execution_timeout=MAILBOX_CHECK_TIMEOUT,
        )

    async def list_drafts(self, request: ListDrafts) -> DraftsListed:
        if request.space is not self._space:
            raise ValueError("a space's drafts are asked about in that space")
        return await self._client.execute_workflow(
            DRAFTS_WORKFLOW,
            request,
            id=f"mail-drafts-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=DraftsListed,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def list_triage(self, request: ListTriage) -> TriageListed:
        if request.space is not self._space:
            raise ValueError("a space's triage is asked about in that space")
        return await self._client.execute_workflow(
            TRIAGE_LIST_WORKFLOW,
            request,
            id=f"mail-triage-listed-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=TriageListed,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def mail_digest(self, request: DigestRequest) -> MailDigest:
        if request.space is not self._space:
            raise ValueError("a space's digest is asked for in that space")
        return await self._client.execute_workflow(
            DIGEST_WORKFLOW,
            request,
            id=f"mail-digest-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=MailDigest,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def send_brief(self, request: SendBrief) -> BriefSent:
        if request.space is not self._space:
            raise ValueError("a space's brief is said in that space")
        return await self._client.execute_workflow(
            BRIEF_WORKFLOW,
            request,
            id=f"owner-brief-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=BriefSent,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def what_was_said(self, request: RecentMessages) -> WhatWasSaid:
        if request.space is not self._space:
            raise ValueError("a space's messages are read in that space")
        return await self._client.execute_workflow(
            RECENT_WORKFLOW,
            request,
            id=f"owner-messages-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=WhatWasSaid,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def list_facts(self, request: ListFacts) -> FactsListed:
        if request.space is not self._space:
            raise ValueError("a space's facts are read in that space")
        return await self._client.execute_workflow(
            FACTS_LIST_WORKFLOW,
            request,
            id=f"owner-facts-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=FactsListed,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def make_fact(self, request: MakeFact) -> bool:
        if request.space is not self._space:
            raise ValueError("a space's facts are made in that space")
        try:
            await self._client.start_workflow(
                FACT_WORKFLOW,
                request,
                # One at a time: a second start while the first is going is refused.
                id=FACT_BY_HAND,
                task_queue=self._space.task_queue,
                execution_timeout=FACT_WORKFLOW_TIMEOUT,
            )
        except WorkflowAlreadyStartedError:
            return False
        return True

    async def list_news(self, request: ListNews) -> NewsListed:
        if request.space is not self._space:
            raise ValueError("a space's news is read in that space")
        return await self._client.execute_workflow(
            NEWS_LIST_WORKFLOW,
            request,
            id=f"owner-news-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=NewsListed,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def make_news(self, request: MakeNews) -> bool:
        if request.space is not self._space:
            raise ValueError("a space's news is told in that space")
        try:
            await self._client.start_workflow(
                NEWS_WORKFLOW,
                request,
                # One at a time: a second start while the first is going is refused.
                id=NEWS_BY_HAND,
                task_queue=self._space.task_queue,
                execution_timeout=NEWS_WORKFLOW_TIMEOUT,
            )
        except WorkflowAlreadyStartedError:
            return False
        return True

    async def read_feeds(self, request: ReadFeeds) -> FeedsRead:
        if request.space is not self._space:
            raise ValueError("a space's feeds are read in that space")
        return await self._client.execute_workflow(
            NEWS_FEEDS_WORKFLOW,
            request,
            id=f"owner-news-feeds-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=FeedsRead,
            execution_timeout=FEEDS_TIMEOUT,
        )

    async def list_markets(self, request: ListMarkets) -> MarketsListed:
        if request.space is not self._space:
            raise ValueError("a space's markets are read in that space")
        return await self._client.execute_workflow(
            MARKETS_LIST_WORKFLOW,
            request,
            id=f"owner-markets-list-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=MarketsListed,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def tell_markets(self, request: TellMarkets) -> bool:
        if request.space is not self._space:
            raise ValueError("a space's markets are told in that space")
        try:
            await self._client.start_workflow(
                MARKETS_WORKFLOW,
                request,
                # One at a time: a second start while the first is going is refused.
                id=MARKETS_BY_HAND,
                task_queue=self._space.task_queue,
                execution_timeout=MARKETS_WORKFLOW_TIMEOUT,
            )
        except WorkflowAlreadyStartedError:
            return False
        return True

    async def read_spend(self, request: SpendRequest) -> SpendRead:
        if request.space is not self._space:
            raise ValueError("a space's bill is read in that space")
        return await self._client.execute_workflow(
            SPEND_WORKFLOW,
            request,
            id=f"owner-spend-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=SpendRead,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def mail_shadow(self, request: ShadowRequest) -> ShadowRecord:
        if request.space is not self._space:
            raise ValueError("a space's shadow record is asked for in that space")
        return await self._client.execute_workflow(
            SHADOW_WORKFLOW,
            request,
            id=f"mail-shadow-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=ShadowRecord,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def write_job_report(self, request: ListJobs) -> ReportWritten:
        if request.space is not self._space:
            raise ValueError("a space's report is written by that space's worker")
        return await self._client.execute_workflow(
            JOBS_REPORT_WORKFLOW,
            request,
            id=f"job-tracker-reported-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=ReportWritten,
            execution_timeout=JOB_REPORT_TIMEOUT,
        )

    async def list_jobs(self, request: ListJobs) -> JobsListed:
        if request.space is not self._space:
            raise ValueError("a space's job applications are asked about in that space")
        return await self._client.execute_workflow(
            JOBS_LIST_WORKFLOW,
            request,
            id=f"job-tracker-listed-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=JobsListed,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def set_job_status(self, request: SetJobStatus) -> JobStatusSet:
        if request.space is not self._space:
            raise ValueError("a space's job applications are set in that space")
        return await self._client.execute_workflow(
            JOBS_SET_STATUS_WORKFLOW,
            request,
            id=f"job-status-set-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=JobStatusSet,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def merge_job_applications(self, request: MergeApplications) -> ApplicationsMerged:
        if request.space is not self._space:
            raise ValueError("a space's job applications are merged in that space")
        return await self._client.execute_workflow(
            JOBS_MERGE_WORKFLOW,
            request,
            id=f"job-applications-merged-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=ApplicationsMerged,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def show_draft(self, request: ShowDraft) -> DraftShown:
        if request.space is not self._space:
            raise ValueError("a draft is shown in its own space")
        return await self._client.execute_workflow(
            SHOW_WORKFLOW,
            request,
            id=f"mail-draft-shown-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=DraftShown,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def send_draft(self, request: SendDraft) -> DraftSent:
        if request.space is not self._space:
            raise ValueError("a draft is sent in its own space")
        return await self._client.execute_workflow(
            SEND_WORKFLOW,
            request,
            # A name of its own each time: the note the worker writes before it sends is
            # what keeps a draft from going out twice, and not this.
            id=f"mail-draft-send-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=DraftSent,
            execution_timeout=MAIL_SEND_TIMEOUT,
        )

    async def show_brain(self, request: ShowBrain) -> BrainShown:
        if request.space is not self._space:
            raise ValueError("a space's brain is shown in that space")
        return await self._client.execute_workflow(
            BRAIN_SHOW_WORKFLOW,
            request,
            id=f"brain-shown-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=BrainShown,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def keep_in_brain(self, request: KeepEntry) -> EntryKept:
        if request.space is not self._space:
            raise ValueError("a line is kept in the brain of its own space")
        return await self._client.execute_workflow(
            BRAIN_KEEP_WORKFLOW,
            request,
            # The entry's own id: the same request sent twice is one workflow.
            id=f"brain-entry-kept-{request.entry_id}",
            task_queue=self._space.task_queue,
            result_type=EntryKept,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )

    async def forget_from_brain(self, request: ForgetEntry) -> EntryForgotten:
        if request.space is not self._space:
            raise ValueError("an entry is taken back in the brain of its own space")
        return await self._client.execute_workflow(
            BRAIN_FORGET_WORKFLOW,
            request,
            id=f"brain-entry-forgotten-{uuid4()}",
            task_queue=self._space.task_queue,
            result_type=EntryForgotten,
            execution_timeout=MAIL_DRAFTS_TIMEOUT,
        )
