"""The workflow that runs one task (ADR 0001).

It holds no logic of its own about what an agent may do. `core.runtime` decides: it is a pure
state machine, and this workflow carries out the commands it returns. A model call and a tool
call are activities, a delegated task is a child workflow, and an approval is a wait for the
gateway's signal with a 24 hour limit. Every transition is written to the database by an
activity before its command is carried out, so the audit log is never behind what happened.

The code here must be deterministic: Temporal replays it from the recorded history after a
restart. Time comes from `workflow.now()` and IDs from `workflow.uuid4()`.
"""

import asyncio
import re
from datetime import timedelta
from uuid import UUID

from temporalio import exceptions as temporal_errors
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, ChildWorkflowError

with workflow.unsafe.imports_passed_through():
    from apps.worker import catalog
    from apps.worker.messages import (
        APPROVAL_SIGNAL,
        BEGIN_RUN,
        CALL_LLM,
        CALL_TOOL,
        EXPIRE_APPROVAL,
        OPEN_APPROVAL,
        RECORD_TRANSITION,
        WORKFLOW,
        ApprovalDecision,
        BeginRun,
        ExpireApproval,
        LLMCall,
        OpenApproval,
        RecordAck,
        RecordTransition,
        RunPlan,
        RunRequest,
        ToolCall,
    )
    from core.domain.approval import APPROVAL_TTL, ApprovalStatus
    from core.domain.task import RunStatus, TaskOrigin
    from core.llm.models import LLMRequest, LLMResponse
    from core.runtime.budget import RunUsage
    from core.runtime.machine import AgentRuntime, RunConfig
    from core.runtime.state import (
        ApprovalResolved,
        CallLLM,
        CallTool,
        Delegate,
        Delegation,
        DelegationOutcome,
        DelegationsReturned,
        Finish,
        LLMFailed,
        LLMReplied,
        Observation,
        RequestApproval,
        RunResult,
        RunState,
        ToolReturned,
        Transition,
    )

# One attempt at a model call. The whole call, retries included, gets what the run has left.
LLM_ATTEMPT_TIMEOUT_S = 300.0
LLM_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=5,
)
TOOL_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=10),
    maximum_attempts=3,
)
# Writes to our own database. They are repeated until they succeed: a run must not be lost
# because Postgres was away for a while. A write that can never succeed is raised as
# non-retryable by the activity.
RECORD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
)
RECORD_TIMEOUT = timedelta(seconds=30)
# Beginning a run reads configuration, searches memory and may load the embedding model.
BEGIN_TIMEOUT = timedelta(seconds=120)
# Room for the journal writes around a tool call, on top of the tool's own timeout.
TOOL_MARGIN_S = 15.0
_LABEL = re.compile(r"[a-z][a-z0-9_]{0,59}")


def failure_label(error: ActivityError, default: str) -> str:
    """A short fixed name for why an activity failed. Never the failure's message."""
    cause = error.cause
    if isinstance(cause, temporal_errors.TimeoutError):
        return "timeout"
    kind = cause.type if isinstance(cause, ApplicationError) else None
    return kind if kind and _LABEL.fullmatch(kind) else default


def too_large(request: LLMRequest, limit: int) -> bool:
    """Whether a model request is too big to travel through Temporal as one payload."""
    return len(request.model_dump_json().encode()) > limit


@workflow.defn(name=WORKFLOW)
class AgentRunWorkflow:
    def __init__(self) -> None:
        # Decisions the gateway signalled, by approval. The first one for an approval stands.
        self._decisions: dict[UUID, bool] = {}
        # The approval that was opened for a tool call, by the call's ID.
        self._approvals: dict[str, UUID] = {}
        self._agent_version = ""
        self._max_request_bytes = 0

    @workflow.signal(name=APPROVAL_SIGNAL)
    def resolve_approval(self, decision: ApprovalDecision) -> None:
        self._decisions.setdefault(decision.approval_id, decision.approved)

    @workflow.run
    async def run(self, request: RunRequest) -> RunResult:
        run_id = workflow.uuid4()
        plan = await workflow.execute_activity(
            BEGIN_RUN,
            BeginRun(request=request, run_id=run_id, started_at=workflow.now()),
            result_type=RunPlan,
            start_to_close_timeout=BEGIN_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        if (
            plan.context is None
            or plan.agent is None
            or plan.budget is None
            or plan.prices is None
            or plan.settings is None
        ):
            # The activity has already recorded the run as failed, with this reason.
            return RunResult(
                status=RunStatus.FAILED,
                reason=plan.refused or "not_started",
                usage=RunUsage(),
                tainted=request.tainted_brief,
            )
        known = catalog.for_space(request.space)
        self._agent_version = plan.agent.version
        self._max_request_bytes = known.max_request_bytes
        runtime = AgentRuntime(
            RunConfig(
                space=request.space,
                task_id=request.task_id,
                run_id=run_id,
                agent=plan.agent,
                registry=known.tools,
                budget=plan.budget,
                prices=plan.prices,
                output_model=known.outputs[plan.agent.output_schema],
                settings=plan.settings,
                agents=known.agents,
                depth=request.depth,
                depth_limit=request.depth_limit,
            )
        )
        transition = runtime.start(
            plan.context, now=workflow.now(), tainted_brief=request.tainted_brief
        )
        seq = 0
        while True:
            seq += 1
            ack = await self._record(request, transition, seq)
            command = transition.command
            if isinstance(command, Finish):
                return command.result
            if ack.paused:
                # The owner paused the agent or its space. The command is not carried out
                # and the run ends here, as escalated (SPEC 7).
                transition = runtime.interrupt(
                    transition.state, reason="paused", now=workflow.now()
                )
                continue
            observation = await self._carry_out(request, command, transition.state)
            transition = runtime.step(transition.state, observation, now=workflow.now())

    async def _record(self, request: RunRequest, transition: Transition, seq: int) -> RecordAck:
        command, state = transition.command, transition.state
        finished = command.result if isinstance(command, Finish) else None
        return await workflow.execute_activity(
            RECORD_TRANSITION,
            RecordTransition(
                space=state.space,
                task_id=state.task_id,
                run_id=state.run_id,
                agent_id=state.agent_id,
                seq=seq,
                audit=transition.audit,
                tainted=state.tainted,
                waiting_approval=isinstance(command, RequestApproval),
                at=workflow.now(),
                result=finished,
                objective=request.brief.objective if finished is not None else "",
                topic=request.brief.topic if finished is not None else None,
            ),
            result_type=RecordAck,
            start_to_close_timeout=RECORD_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )

    async def _carry_out(
        self,
        request: RunRequest,
        command: CallLLM | CallTool | RequestApproval | Delegate,
        state: RunState,
    ) -> Observation:
        if isinstance(command, CallLLM):
            return await self._call_llm(command, state)
        if isinstance(command, CallTool):
            approval_id = self._approvals.get(command.call_id) if command.approved else None
            return await self._call_tool(command, state, approval_id=approval_id)
        if isinstance(command, RequestApproval):
            return await self._ask_owner(command)
        outcomes = await asyncio.gather(
            *(self._delegate(request, command, delegation) for delegation in command.delegations)
        )
        return DelegationsReturned(outcomes=tuple(outcomes))

    async def _call_llm(self, command: CallLLM, state: RunState) -> Observation:
        if too_large(command.request, self._max_request_bytes):
            return LLMFailed(error="request_too_large")
        left = max(command.timeout_s, 1.0)
        try:
            response = await workflow.execute_activity(
                CALL_LLM,
                LLMCall(
                    space=command.space,
                    run_id=command.run_id,
                    agent_id=state.agent_id,
                    agent_version=self._agent_version,
                    step_no=command.step_no,
                    purpose=command.purpose,
                    request=command.request,
                ),
                result_type=LLMResponse,
                start_to_close_timeout=timedelta(seconds=min(left, LLM_ATTEMPT_TIMEOUT_S)),
                schedule_to_close_timeout=timedelta(seconds=left),
                retry_policy=LLM_RETRY,
            )
        except ActivityError as error:
            return LLMFailed(error=failure_label(error, "error"))
        return LLMReplied(response=response)

    async def _call_tool(
        self, command: CallTool, state: RunState, *, approval_id: UUID | None
    ) -> ToolReturned:
        try:
            return await workflow.execute_activity(
                CALL_TOOL,
                ToolCall(command=command, agent_id=state.agent_id, approval_id=approval_id),
                result_type=ToolReturned,
                start_to_close_timeout=timedelta(seconds=command.timeout_s + TOOL_MARGIN_S),
                retry_policy=TOOL_RETRY,
            )
        except ActivityError as error:
            return ToolReturned(
                call_id=command.call_id,
                output="the tool could not be run",
                is_error=True,
                error_type=failure_label(error, "unavailable"),
            )

    async def _ask_owner(self, command: RequestApproval) -> ApprovalResolved:
        """Open the approval and wait for the gateway's signal, at most 24 hours (SPEC 4.6).

        The decision is taken from the signal alone. The approval row is never read here to
        find a decision: the tool activity checks it again before an approved call runs."""
        approval_id = workflow.uuid4()
        self._approvals[command.call_id] = approval_id
        await workflow.execute_activity(
            OPEN_APPROVAL,
            OpenApproval(request=command, approval_id=approval_id, requested_at=workflow.now()),
            start_to_close_timeout=RECORD_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        try:
            await workflow.wait_condition(
                lambda: approval_id in self._decisions, timeout=APPROVAL_TTL
            )
        except TimeoutError:
            await workflow.execute_activity(
                EXPIRE_APPROVAL,
                ExpireApproval(space=command.space, approval_id=approval_id),
                result_type=ApprovalStatus,
                start_to_close_timeout=RECORD_TIMEOUT,
                retry_policy=RECORD_RETRY,
            )
            return ApprovalResolved(call_id=command.call_id, status=ApprovalStatus.EXPIRED)
        approved = self._decisions[approval_id]
        status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
        return ApprovalResolved(call_id=command.call_id, status=status)

    async def _delegate(
        self, request: RunRequest, command: Delegate, delegation: Delegation
    ) -> DelegationOutcome:
        """Run one delegated task as a child workflow in this space and wait for its end.
        The child gets the brief, a budget and its place in the chain, and nothing else."""
        child = RunRequest(
            space=command.space,
            task_id=delegation.task_id,
            agent_id=delegation.agent_id,
            brief=delegation.brief,
            budget=delegation.budget,
            origin=TaskOrigin.AGENT,
            requested_by=request.agent_id,
            parent_task_id=command.task_id,
            depth=delegation.depth,
            depth_limit=delegation.depth_limit,
            tainted_brief=delegation.tainted_brief,
        )
        try:
            result = await workflow.execute_child_workflow(
                WORKFLOW, child, id=str(delegation.task_id), result_type=RunResult
            )
        except ChildWorkflowError:
            return DelegationOutcome(call_id=delegation.call_id, error="child_workflow_failed")
        return DelegationOutcome(call_id=delegation.call_id, result=result)
