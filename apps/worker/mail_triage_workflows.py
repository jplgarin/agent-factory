"""The workflows of the triage (SPEC 5.2, ADR 0001).

`MailTriage` is started by a schedule, one per mailbox the owner switched sorting on for.
It claims the messages that wait, runs the email agent once for each as a child workflow,
and stores what the agent said. The agent's run is an ordinary run: its budget, its audit
events and the owner's pause switch are those of any other run.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ChildWorkflowError

from apps.worker.mail_triage_messages import (
    TRIAGE_ACTOR,
    TRIAGE_AGENT,
    TRIAGE_LIST,
    TRIAGE_LIST_WORKFLOW,
    TRIAGE_PENDING,
    TRIAGE_STORE,
    TRIAGE_WORKFLOW,
    ListTriage,
    MailboxTriaged,
    StoreTriage,
    TriageBatch,
    TriageListed,
    TriageMailbox,
    TriageStored,
)
from apps.worker.messages import WORKFLOW, RunRequest
from core.domain.agent import instance_id
from core.domain.task import TaskOrigin
from core.mail.triage import RUN_BUDGET, TriageState
from core.runtime.state import RunResult

# Reading up to a batch of messages from the provider, each with its own time limit.
PENDING_TIMEOUT = timedelta(minutes=3)
STORE_TIMEOUT = timedelta(seconds=30)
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
        return MailboxTriaged(
            outcome=batch.outcome,
            sorted=counts[TriageState.SORTED],
            review=counts[TriageState.REVIEW],
            failed=counts[TriageState.FAILED],
        )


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
