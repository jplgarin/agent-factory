"""The workflows of the job applications tracker (SPEC 5.4, ADR 0001).

`JobTracker` is started by a schedule, one per mailbox of the personal space. Where the
owner switched the tracker on, it looks through the copy for messages that may be about
an application, runs the job reader once for each as a child workflow, and stores what
the reader said with the application the message belongs to. The reader's run is an
ordinary run: its budget, its audit events and the owner's pause switch are those of any
other run.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ChildWorkflowError

from apps.worker.jobs_messages import (
    JOBS_LIST,
    JOBS_LIST_WORKFLOW,
    JOBS_MERGE,
    JOBS_MERGE_WORKFLOW,
    JOBS_PENDING,
    JOBS_REPORT,
    JOBS_REPORT_WORKFLOW,
    JOBS_SCAN,
    JOBS_SET_STATUS,
    JOBS_SET_STATUS_WORKFLOW,
    JOBS_STORE,
    JOBS_WORKFLOW,
    READER_AGENT,
    TRACKER_ACTOR,
    ApplicationsMerged,
    JobsListed,
    JobsScanned,
    JobStatusSet,
    JobsTracked,
    ListJobs,
    MergeApplications,
    ReadingStored,
    ReportOutcome,
    ReportWritten,
    SetJobStatus,
    StoreReading,
    TrackMailbox,
)
from apps.worker.mail_triage_messages import TriageBatch, TriageOutcome
from apps.worker.messages import WORKFLOW, RunRequest
from core.domain.agent import instance_id
from core.domain.task import TaskOrigin
from core.jobs.reading import READ_BUDGET
from core.runtime.state import RunResult

SCAN_TIMEOUT = timedelta(minutes=2)
PENDING_TIMEOUT = timedelta(minutes=3)
STORE_TIMEOUT = timedelta(seconds=30)
LIST_TIMEOUT = timedelta(seconds=15)
REPORT_TIMEOUT = timedelta(seconds=60)
# A write to our own database, repeated until it succeeds.
STORE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
)
ONCE = RetryPolicy(maximum_attempts=1)


@workflow.defn(name=JOBS_WORKFLOW)
class JobTrackerWorkflow:
    @workflow.run
    async def run(self, request: TrackMailbox) -> JobsTracked:
        scanned = await workflow.execute_activity(
            JOBS_SCAN,
            request,
            result_type=JobsScanned,
            start_to_close_timeout=SCAN_TIMEOUT,
            # Once. Where it stopped is on record, and the next start goes on from there.
            retry_policy=ONCE,
        )
        batch = await workflow.execute_activity(
            JOBS_PENDING,
            request,
            result_type=TriageBatch,
            start_to_close_timeout=PENDING_TIMEOUT,
            retry_policy=ONCE,
        )
        read = failed = 0
        for item in batch.items:
            run = RunRequest(
                space=request.space,
                task_id=item.task_id,
                agent_id=instance_id(READER_AGENT, request.space),
                brief=item.brief,
                budget=READ_BUDGET,
                origin=TaskOrigin.SCHEDULE,
                requested_by=TRACKER_ACTOR,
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
                JOBS_STORE,
                StoreReading(
                    space=request.space,
                    mailbox_id=request.mailbox_id,
                    provider_id=item.provider_id,
                    task_id=item.task_id,
                    result=result,
                ),
                result_type=ReadingStored,
                start_to_close_timeout=STORE_TIMEOUT,
                retry_policy=STORE_RETRY,
            )
            read += stored.read is True
            failed += stored.read is False
        report = None
        if scanned.outcome is TriageOutcome.OK:
            # How an application stands changes with the days too, so the report is
            # looked at on every start. It is written only if something in it is new.
            try:
                written = await workflow.execute_activity(
                    JOBS_REPORT,
                    ListJobs(space=request.space),
                    result_type=ReportWritten,
                    start_to_close_timeout=REPORT_TIMEOUT,
                    retry_policy=ONCE,
                )
                report = written.outcome
            except ActivityError:
                # The mail was read and stored. The report is tried at the next start.
                report = ReportOutcome.FAILED
        return JobsTracked(
            report=report,
            outcome=batch.outcome,
            looked=scanned.looked,
            found=scanned.found,
            read=read,
            failed=failed,
        )


@workflow.defn(name=JOBS_LIST_WORKFLOW)
class JobTrackerListedWorkflow:
    @workflow.run
    async def run(self, request: ListJobs) -> JobsListed:
        return await workflow.execute_activity(
            JOBS_LIST,
            request,
            result_type=JobsListed,
            start_to_close_timeout=LIST_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=JOBS_SET_STATUS_WORKFLOW)
class JobApplicationStatusSetWorkflow:
    """The owner says how one application stands, whatever the mail says."""

    @workflow.run
    async def run(self, request: SetJobStatus) -> JobStatusSet:
        return await workflow.execute_activity(
            JOBS_SET_STATUS,
            request,
            result_type=JobStatusSet,
            start_to_close_timeout=LIST_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=JOBS_MERGE_WORKFLOW)
class JobApplicationsMergedWorkflow:
    """The owner joins the applications that are read as one job today."""

    @workflow.run
    async def run(self, request: MergeApplications) -> ApplicationsMerged:
        return await workflow.execute_activity(
            JOBS_MERGE,
            request,
            result_type=ApplicationsMerged,
            start_to_close_timeout=LIST_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=JOBS_REPORT_WORKFLOW)
class JobTrackerReportedWorkflow:
    """The owner asks for his report to be written now."""

    @workflow.run
    async def run(self, request: ListJobs) -> ReportWritten:
        return await workflow.execute_activity(
            JOBS_REPORT,
            request,
            result_type=ReportWritten,
            start_to_close_timeout=REPORT_TIMEOUT,
            retry_policy=ONCE,
        )
