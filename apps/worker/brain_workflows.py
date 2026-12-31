"""The workflows of the brain (docs/BRAIN.md, ADR 0001).

Each one carries a single request of the owner's from the gateway to his space's worker
and brings back the answer. Nothing is scheduled and no model is asked: the brain
changes when he says so and at no other time.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.brain_messages import (
    BRAIN_FORGET,
    BRAIN_FORGET_WORKFLOW,
    BRAIN_KEEP,
    BRAIN_KEEP_WORKFLOW,
    BRAIN_SHOW,
    BRAIN_SHOW_WORKFLOW,
    BrainShown,
    EntryForgotten,
    EntryKept,
    ForgetEntry,
    KeepEntry,
    ShowBrain,
)

BRAIN_TIMEOUT = timedelta(seconds=15)
# A read or a write of our own database. A second try covers a connection that dropped,
# and both writes can be asked for twice: an entry is kept once under its id, and one
# that was taken back stays so.
TWICE = RetryPolicy(maximum_attempts=2)


@workflow.defn(name=BRAIN_SHOW_WORKFLOW)
class BrainShownWorkflow:
    """The owner looks at what his agents were told to keep in mind."""

    @workflow.run
    async def run(self, request: ShowBrain) -> BrainShown:
        return await workflow.execute_activity(
            BRAIN_SHOW,
            request,
            result_type=BrainShown,
            start_to_close_timeout=BRAIN_TIMEOUT,
            retry_policy=TWICE,
        )


@workflow.defn(name=BRAIN_KEEP_WORKFLOW)
class BrainEntryKeptWorkflow:
    """The owner gives his brain one line to keep."""

    @workflow.run
    async def run(self, request: KeepEntry) -> EntryKept:
        return await workflow.execute_activity(
            BRAIN_KEEP,
            request,
            result_type=EntryKept,
            start_to_close_timeout=BRAIN_TIMEOUT,
            retry_policy=TWICE,
        )


@workflow.defn(name=BRAIN_FORGET_WORKFLOW)
class BrainEntryForgottenWorkflow:
    """The owner takes one entry back."""

    @workflow.run
    async def run(self, request: ForgetEntry) -> EntryForgotten:
        return await workflow.execute_activity(
            BRAIN_FORGET,
            request,
            result_type=EntryForgotten,
            start_to_close_timeout=BRAIN_TIMEOUT,
            retry_policy=TWICE,
        )
