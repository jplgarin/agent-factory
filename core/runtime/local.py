"""Runs the state machine in one process, for tests, evals and the smoke test.

It is not durable: if the process stops, the run is lost. Real tasks run as Temporal
workflows that carry out the same commands as activities (ADR 0001, M4).
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from core.context.builder import BuiltContext
from core.llm.provider import LLMError, LLMProvider
from core.runtime.machine import AgentRuntime
from core.runtime.ports import (
    ApprovalResolver,
    AuditSink,
    Delegator,
    NoDelegation,
    RejectApprovals,
    ToolExecutor,
    ToolUnavailableError,
)
from core.runtime.state import (
    ApprovalResolved,
    CallLLM,
    CallTool,
    Delegate,
    DelegationsReturned,
    Finish,
    LLMFailed,
    LLMReplied,
    Observation,
    RequestApproval,
    RunResult,
    ToolReturned,
    Transition,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class LocalRunner:
    def __init__(
        self,
        runtime: AgentRuntime,
        *,
        llm: LLMProvider,
        tools: ToolExecutor,
        approvals: ApprovalResolver | None = None,
        delegator: Delegator | None = None,
        audit: AuditSink | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._runtime = runtime
        self._llm = llm
        self._tools = tools
        self._approvals: ApprovalResolver = approvals or RejectApprovals()
        self._delegator: Delegator = delegator or NoDelegation()
        self._audit = audit
        self._clock = clock

    async def run(self, context: BuiltContext, *, tainted_brief: bool = False) -> RunResult:
        transition = self._runtime.start(context, now=self._clock(), tainted_brief=tainted_brief)
        while True:
            await self._write(transition)
            command = transition.command
            if isinstance(command, Finish):
                return command.result
            observation = await self._carry_out(command)
            transition = self._runtime.step(transition.state, observation, now=self._clock())

    async def _write(self, transition: Transition) -> None:
        if self._audit is not None:
            for draft in transition.audit:
                await self._audit.append(draft)

    async def _carry_out(
        self, command: CallLLM | CallTool | RequestApproval | Delegate
    ) -> Observation:
        if isinstance(command, Delegate):
            outcomes = await asyncio.gather(
                *(self._delegator.run(delegation) for delegation in command.delegations)
            )
            return DelegationsReturned(outcomes=tuple(outcomes))
        if isinstance(command, CallLLM):
            try:
                return LLMReplied(response=await self._llm.complete(command.request))
            except LLMError as error:
                return LLMFailed(error=error.kind)
        if isinstance(command, CallTool):
            try:
                output = await self._tools.execute(command)
            except ToolUnavailableError:
                return ToolReturned(
                    call_id=command.call_id,
                    output="the tool could not be reached",
                    is_error=True,
                    error_type="unavailable",
                )
            return ToolReturned(
                call_id=command.call_id,
                output=output.text,
                is_error=output.is_error,
                error_type=output.error_type,
                untrusted=output.untrusted,
            )
        status = await self._approvals.resolve(command)
        return ApprovalResolved(call_id=command.call_id, status=status)
