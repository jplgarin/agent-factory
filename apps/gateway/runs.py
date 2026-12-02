"""How the gateway reaches the runs of one space in Temporal (ADR 0001)."""

from typing import Protocol
from uuid import UUID

from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from apps.worker.messages import APPROVAL_SIGNAL, WORKFLOW, ApprovalDecision, RunRequest
from core.domain.space import Space


class Runs(Protocol):
    async def start(self, request: RunRequest) -> None:
        """Start the workflow of a task. Starting the same task again changes nothing."""
        ...

    async def decide(self, task_id: UUID, decision: ApprovalDecision) -> bool:
        """Tell the task's workflow the owner's decision. False if no run is there to hear
        it any more: it ended, or the approval had expired for it."""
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
