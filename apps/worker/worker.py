"""Puts the workflow and the activities of one space on its task queue (ADR 0001, 0002)."""

from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.converter import DataConverter
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from apps.worker.activities import RunActivities, ping
from apps.worker.brain import BrainActivities
from apps.worker.brain_workflows import (
    BrainEntryForgottenWorkflow,
    BrainEntryKeptWorkflow,
    BrainShownWorkflow,
)
from apps.worker.facts import FactActivities
from apps.worker.facts_workflows import FactsListedWorkflow, FactWorkflow
from apps.worker.jobs import JobTrackerActivities
from apps.worker.jobs_workflows import (
    JobApplicationsMergedWorkflow,
    JobApplicationStatusSetWorkflow,
    JobTrackerListedWorkflow,
    JobTrackerReportedWorkflow,
    JobTrackerWorkflow,
)
from apps.worker.lost_runs import LostRunActivities
from apps.worker.lost_runs_workflows import LostRunsClosedWorkflow
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.mail_digest_workflows import MailDigestWorkflow, MailShadowRecordWorkflow
from apps.worker.mail_send_workflows import (
    MailDraftSendWorkflow,
    MailDraftShownWorkflow,
    MailDraftsWorkflow,
)
from apps.worker.mail_sending import MailSendActivities
from apps.worker.mail_sync import MailSyncActivities
from apps.worker.mail_triage import MailTriageActivities
from apps.worker.mail_triage_workflows import MailTriageListedWorkflow, MailTriageWorkflow
from apps.worker.mail_workflows import (
    MailboxCheckWorkflow,
    MailboxStatusWorkflow,
    MailSyncWorkflow,
)
from apps.worker.mailbox_auth import MailboxAuthActivities
from apps.worker.mailbox_workflows import MailboxAuthBeginWorkflow, MailboxAuthCompleteWorkflow
from apps.worker.markets import MarketsActivities
from apps.worker.markets_workflows import MarketsListedWorkflow, MarketsWorkflow
from apps.worker.messaging import MessagingActivities
from apps.worker.messaging_workflows import MessagingBriefWorkflow, MessagingRecentWorkflow
from apps.worker.news import NewsActivities
from apps.worker.news_workflows import NewsFeedsReadWorkflow, NewsListedWorkflow, NewsWorkflow
from apps.worker.spend import SpendActivities
from apps.worker.spend_workflows import SpendWorkflow
from apps.worker.workflows import AgentRunWorkflow
from core.domain.space import Space

# Workflow code runs in a sandbox that loads its imports again for every run, to catch code
# that is not deterministic. These modules are shared with the process instead: `core` and
# pydantic are pure and slow to load, the messages are plain data, and the catalog is the
# one piece of process state a workflow reads (apps/worker/catalog.py).
#
# Every module of messages belongs here. One that is left out still works, which is why
# two were once missed: it is only loaded again for each run and is no longer the same
# class inside a workflow as outside it. A test holds the list to the files that exist.
PASSTHROUGH_MODULES = (
    "core",
    "pydantic",
    "pydantic_core",
    "annotated_types",
    "apps.worker.catalog",
    "apps.worker.messages",
    "apps.worker.mailbox_messages",
    "apps.worker.mail_messages",
    "apps.worker.mail_send_messages",
    "apps.worker.mail_triage_messages",
    "apps.worker.mail_digest_messages",
    "apps.worker.jobs_messages",
    "apps.worker.lost_runs_messages",
    "apps.worker.messaging_messages",
    "apps.worker.spend_messages",
    "apps.worker.facts_messages",
    "apps.worker.news_messages",
    "apps.worker.markets_messages",
    "apps.worker.brain_messages",
)
# Workflows, activities and clients all read and write the same models.
DATA_CONVERTER: DataConverter = pydantic_data_converter


def workflow_runner() -> SandboxedWorkflowRunner:
    return SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(*PASSTHROUGH_MODULES)
    )


WORKFLOWS = (
    AgentRunWorkflow,
    MailboxAuthBeginWorkflow,
    MailboxAuthCompleteWorkflow,
    MailSyncWorkflow,
    MailboxStatusWorkflow,
    MailboxCheckWorkflow,
    MailDraftsWorkflow,
    MailDraftShownWorkflow,
    MailDraftSendWorkflow,
    MailTriageWorkflow,
    MailTriageListedWorkflow,
    MailDigestWorkflow,
    MailShadowRecordWorkflow,
    JobTrackerWorkflow,
    JobTrackerListedWorkflow,
    JobTrackerReportedWorkflow,
    JobApplicationStatusSetWorkflow,
    JobApplicationsMergedWorkflow,
    LostRunsClosedWorkflow,
    MessagingBriefWorkflow,
    MessagingRecentWorkflow,
    SpendWorkflow,
    FactWorkflow,
    FactsListedWorkflow,
    NewsWorkflow,
    NewsListedWorkflow,
    NewsFeedsReadWorkflow,
    MarketsWorkflow,
    MarketsListedWorkflow,
    BrainShownWorkflow,
    BrainEntryKeptWorkflow,
    BrainEntryForgottenWorkflow,
)


def build_worker(
    client: Client,
    space: Space,
    activities: RunActivities,
    mailbox_auth: MailboxAuthActivities,
    mail_sync: MailSyncActivities,
    mail_sending: MailSendActivities,
    mail_triage: MailTriageActivities,
    mail_digest: MailDigestActivities,
    jobs: JobTrackerActivities,
    lost_runs: LostRunActivities,
    messaging: MessagingActivities,
    spend: SpendActivities,
    facts: FactActivities,
    news: NewsActivities,
    markets: MarketsActivities,
    brain: BrainActivities,
) -> Worker:
    """A worker for one space. It polls that space's task queue and nothing else."""
    return Worker(
        client,
        task_queue=space.task_queue,
        workflows=list(WORKFLOWS),
        activities=[
            *activities.all(),
            *mailbox_auth.all(),
            *mail_sync.all(),
            *mail_sending.all(),
            *mail_triage.all(),
            *mail_digest.all(),
            *jobs.all(),
            *lost_runs.all(),
            *messaging.all(),
            *spend.all(),
            *facts.all(),
            *news.all(),
            *markets.all(),
            *brain.all(),
            ping,
        ],
        workflow_runner=workflow_runner(),
    )
