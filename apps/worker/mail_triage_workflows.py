"""The workflows of the triage (SPEC 5.2, ADR 0001).

`MailTriage` is started by a schedule, one per mailbox. Where the owner switched sorting
on, it claims the messages that wait, runs the email agent once for each as a child
workflow, stores what the agent said, and then has code apply the space's rules to what
was sorted. The agent's run is an ordinary run: its budget, its audit events and the
owner's pause switch are those of any other run.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ChildWorkflowError

from apps.worker.mail_triage_messages import (
    DRAFT_PENDING,
    DRAFT_STORE,
    TRIAGE_ACT,
    TRIAGE_ACTOR,
    TRIAGE_AGENT,
    TRIAGE_LIST,
    TRIAGE_LIST_WORKFLOW,
    TRIAGE_PENDING,
    TRIAGE_STORE,
    TRIAGE_WORKFLOW,
    WRITER_AGENT,
    DraftStored,
    ListTriage,
    MailboxActed,
    MailboxTriaged,
    StoreDraft,
    StoreTriage,
    TriageBatch,
    TriageListed,
    TriageMailbox,
    TriageStored,
)
from apps.worker.messages import WORKFLOW, RunRequest
from core.domain.agent import instance_id
from core.domain.task import TaskOrigin
from core.mail.drafting import DRAFT_BUDGET
from core.mail.triage import RUN_BUDGET, TriageState
from core.runtime.state import RunResult

# Reading up to a batch of messages from the provider, each with its own time limit.
PENDING_TIMEOUT = timedelta(minutes=3)
# Up to three changes to each message of a batch, each with its own time limit.
ACT_TIMEOUT = timedelta(minutes=5)
STORE_TIMEOUT = timedelta(seconds=30)
DRAFT_STORE_TIMEOUT = timedelta(seconds=90)
LIST_TIMEOUT = timedelta(seconds=15)
# A write to our own database, repeated until it succeeds.
STORE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
)


@workflow.defn(name=TRIAGE_WORKFLOW)
class MailTriageWorkflow:
    @workflow.run
    async def run(self, request: TriageMailbox) -> MailboxTriaged:
        batch = await workflow.execute_activity(
            TRIAGE_PENDING,
            request,
            result_type=TriageBatch,
            start_to_close_timeout=PENDING_TIMEOUT,
            # Once. What it claimed and could not hand over is claimed again later.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        counts = dict.fromkeys((TriageState.SORTED, TriageState.REVIEW, TriageState.FAILED), 0)
        for item in batch.items:
            run = RunRequest(
                space=request.space,
                task_id=item.task_id,
                agent_id=instance_id(TRIAGE_AGENT, request.space),
                brief=item.brief,
                budget=RUN_BUDGET,
                origin=TaskOrigin.SCHEDULE,
                requested_by=TRIAGE_ACTOR,
                # The brief holds the message. The run is tainted before its first step.
                tainted_brief=True,
            )
            try:
                result = await workflow.execute_child_workflow(
                    WORKFLOW, run, id=str(item.task_id), result_type=RunResult
                )
            except ChildWorkflowError:
                result = None
            stored = await workflow.execute_activity(
                TRIAGE_STORE,
                StoreTriage(
                    space=request.space,
                    mailbox_id=request.mailbox_id,
                    provider_id=item.provider_id,
                    task_id=item.task_id,
                    result=result,
                ),
                result_type=TriageStored,
                start_to_close_timeout=STORE_TIMEOUT,
                retry_policy=STORE_RETRY,
            )
            if stored.state in counts:
                counts[stored.state] += 1
        drafted, draft_failed = await self._draft(request)
        # The models' part is over. What follows from a verdict is the space's rules,
        # applied by code, to these messages and to any an earlier start left over. For
        # a mailbox that is not sorted this answers at once, and does nothing.
        acted = await workflow.execute_activity(
            TRIAGE_ACT,
            request,
            result_type=MailboxActed,
            start_to_close_timeout=ACT_TIMEOUT,
            # Once. What it could not do is done by the next start.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return MailboxTriaged(
            outcome=batch.outcome,
            sorted=counts[TriageState.SORTED],
            review=counts[TriageState.REVIEW],
            failed=counts[TriageState.FAILED],
            acted=acted.acted,
            act_failed=acted.failed,
            drafted=drafted,
            draft_failed=draft_failed,
        )

    async def _draft(self, request: TriageMailbox) -> tuple[int, int]:
        """Have a reply drafted to each sorted message whose sender expects one. The
        writer is a second agent and holds no tool either: it answers with a text, and
        code puts that among the drafts, addressed to whoever wrote the message. This
        comes before the rules are applied, while the copy still holds every message."""
        batch = await workflow.execute_activity(
            DRAFT_PENDING,
            request,
            result_type=TriageBatch,
            start_to_close_timeout=PENDING_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        drafted = failed = 0
        for item in batch.items:
            run = RunRequest(
                space=request.space,
                task_id=item.task_id,
                agent_id=instance_id(WRITER_AGENT, request.space),
                brief=item.brief,
                budget=DRAFT_BUDGET,
                origin=TaskOrigin.SCHEDULE,
                requested_by=TRIAGE_ACTOR,
                tainted_brief=True,
            )
            try:
                result = await workflow.execute_child_workflow(
                    WORKFLOW, run, id=str(item.task_id), result_type=RunResult
                )
            except ChildWorkflowError:
                result = None
            stored = await workflow.execute_activity(
                DRAFT_STORE,
                StoreDraft(
                    space=request.space,
                    mailbox_id=request.mailbox_id,
                    provider_id=item.provider_id,
                    task_id=item.task_id,
                    result=result,
                ),
                result_type=DraftStored,
                # Putting a draft into a mailbox, with its own time limit, and the record.
                start_to_close_timeout=DRAFT_STORE_TIMEOUT,
                # Once. A draft that was not stored is asked for again by a later start.
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            drafted += stored.drafted is True
            failed += stored.drafted is False
        return drafted, failed


@workflow.defn(name=TRIAGE_LIST_WORKFLOW)
class MailTriageListedWorkflow:
    @workflow.run
    async def run(self, request: ListTriage) -> TriageListed:
        return await workflow.execute_activity(
            TRIAGE_LIST,
            request,
            result_type=TriageListed,
            start_to_close_timeout=LIST_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
