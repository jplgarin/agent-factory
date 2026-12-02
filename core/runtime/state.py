"""State, commands and observations of the agent runtime (SPEC 4.2, ADR 0001).

The runtime is a state machine. It never performs I/O: it returns a command, the caller
carries it out and comes back with an observation. Everything here is plain data, so a
workflow can keep the state and replay it.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from core.audit.chain import AuditEventDraft
from core.domain.approval import ApprovalStatus
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.task import RunStatus
from core.domain.tool import ToolSpec
from core.llm.models import (
    LLMRequest,
    LLMResponse,
    Message,
    Role,
    TextPart,
    ToolResultPart,
    ToolUsePart,
)
from core.orchestration.brief import DelegationBrief
from core.runtime.budget import BudgetExceeded, BudgetKind, RunUsage
from core.untrusted import wrap_untrusted

SUMMARY_HEADING = "## Summary of earlier steps"
SUMMARY_SOURCE = "runtime.summary"


class Phase(StrEnum):
    """SPEC 4.2: PLAN -> ACT -> OBSERVE -> (repeat) -> DONE | ESCALATE | FAILED.

    PLAN: a model call is outstanding. ACT: a tool call, an approval or a delegated task is
    outstanding.
    OBSERVE is the moment a tool result is folded into the conversation; the machine never
    rests there, so it is not a stored phase. A run over budget ends in BUDGET_EXCEEDED.
    """

    PLAN = "plan"
    ACT = "act"
    DONE = "done"
    ESCALATED = "escalated"
    FAILED = "failed"
    BUDGET_EXCEEDED = "budget_exceeded"


class LLMPurpose(StrEnum):
    ACT = "act"
    SUMMARISE = "summarise"


class AwaitingLLM(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["llm"] = "llm"
    purpose: LLMPurpose
    # Set when the call's output was cut below the configured size to stay inside a budget.
    capped_by: BudgetKind | None = None
    # For a summary: how many of the oldest turns it replaces.
    summarised_turns: int = Field(default=0, ge=0)


class AwaitingTool(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["tool"] = "tool"
    call_id: str


class AwaitingApproval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["approval"] = "approval"
    call_id: str
    requested_at: AwareDatetime


class AwaitingDelegation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["delegation"] = "delegation"
    # The delegations started together, in the order the model proposed them.
    call_ids: tuple[str, ...] = Field(min_length=1)


Awaiting = Annotated[
    AwaitingLLM | AwaitingTool | AwaitingApproval | AwaitingDelegation,
    Field(discriminator="kind"),
]


class PendingCall(BaseModel):
    """The tool call being handled, with its validated arguments."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str
    tool: str
    arguments: dict[str, JsonValue]


class RunResult(BaseModel):
    """How a run ended. `reason` is a fixed label; `detail` is text the model wrote."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: RunStatus
    output: dict[str, JsonValue] | None = None
    reason: str | None = None
    detail: str | None = None
    exceeded: BudgetExceeded | None = None
    usage: RunUsage
    tainted: bool

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.status is RunStatus.RUNNING:
            raise ValueError("a result is final")
        if (self.status is RunStatus.DONE) != (self.output is not None):
            raise ValueError("a run has an output if and only if it is done")
        if (self.status is RunStatus.BUDGET_EXCEEDED) != (self.exceeded is not None):
            raise ValueError("a run names the exceeded budget if and only if it stopped for it")
        if self.status in (RunStatus.ESCALATED, RunStatus.FAILED) and self.reason is None:
            raise ValueError("an escalated or failed run gives its reason")
        return self


class RunState(BaseModel):
    """The working memory of one run (SPEC 4.4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    space: Space
    task_id: UUID
    run_id: UUID
    agent_id: str
    phase: Phase
    system: str
    brief: str
    tools: tuple[ToolSpec, ...]
    summary: str | None = None
    # Everything after the first user message: assistant and user messages in turn.
    turns: tuple[Message, ...] = ()
    # Tool calls the last reply proposed and that are not answered yet, in order.
    queue: tuple[ToolUsePart, ...] = ()
    results: tuple[ToolResultPart, ...] = ()
    pending: PendingCall | None = None
    awaiting: Awaiting | None = None
    usage: RunUsage = RunUsage()
    started_at: AwareDatetime
    # True once the run has read text written by other people (PLAN G7). Never goes back.
    tainted: bool
    output_retry_used: bool = False
    compaction_failed: bool = False
    result: RunResult | None = None

    @property
    def status(self) -> RunStatus:
        return RunStatus.RUNNING if self.result is None else self.result.status

    def messages(self) -> tuple[Message, ...]:
        """The conversation as the model sees it."""
        parts: list[TextPart] = [TextPart(text=self.brief)]
        if self.summary is not None:
            summary = (
                wrap_untrusted(self.summary, source=SUMMARY_SOURCE)
                if self.tainted
                else self.summary
            )
            parts.append(TextPart(text=f"{SUMMARY_HEADING}\n{summary}"))
        return (Message(role=Role.USER, parts=tuple(parts)), *self.turns)


class CallLLM(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["call_llm"] = "call_llm"
    space: Space
    run_id: UUID
    step_no: int = Field(ge=0)
    purpose: LLMPurpose
    request: LLMRequest
    # What is left of the run's time budget. The caller must not wait longer.
    timeout_s: float = Field(gt=0)


class CallTool(BaseModel):
    """Run one tool. Only the runtime creates this, and only after the policy engine allowed
    the call or the owner approved it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["call_tool"] = "call_tool"
    space: Space
    run_id: UUID
    step_no: int = Field(ge=0)
    call_id: str
    tool: str
    arguments: dict[str, JsonValue]
    # Stable across retries of the same step, so a side effect happens once (ADR 0001).
    idempotency_key: str
    timeout_s: float = Field(gt=0)
    approved: bool = False


class RequestApproval(BaseModel):
    """Ask the owner before running an irreversible tool. `payload` is what they are shown."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["request_approval"] = "request_approval"
    space: Space
    task_id: UUID
    run_id: UUID
    call_id: str
    tool: str
    payload: dict[str, JsonValue]


class Delegation(BaseModel):
    """One task handed to another agent of the same space (SPEC 4.5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str
    # The ID of the delegated task. It follows from the run and the call, so carrying out
    # the same command twice names the same task.
    task_id: UUID
    agent_id: str
    brief: DelegationBrief
    # Never more than the delegating run has left, and never more than the agent's own.
    budget: Budget
    depth: int = Field(ge=1)
    depth_limit: int = Field(ge=0)
    # True when the delegating run had read untrusted text when it wrote the brief (G7).
    tainted_brief: bool


class Delegate(BaseModel):
    """Start these tasks side by side and report back when all have ended. Only the runtime
    creates this, and only for delegations the policy engine allowed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["delegate"] = "delegate"
    space: Space
    task_id: UUID
    run_id: UUID
    delegations: tuple[Delegation, ...] = Field(min_length=1)


class Finish(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["finish"] = "finish"
    space: Space
    run_id: UUID
    result: RunResult


Command = Annotated[
    CallLLM | CallTool | RequestApproval | Delegate | Finish, Field(discriminator="kind")
]


class LLMReplied(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["llm_replied"] = "llm_replied"
    response: LLMResponse


class LLMFailed(BaseModel):
    """The caller gave up on a model call after its own retries."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["llm_failed"] = "llm_failed"
    error: str = Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=60)


class ToolReturned(BaseModel):
    """What a tool produced. A tool that failed returns `is_error`; it never ends the run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["tool_returned"] = "tool_returned"
    call_id: str
    output: str
    is_error: bool = False
    error_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$", max_length=60)
    # True if the output holds untrusted text even though the tool's definition does not say
    # so.
    untrusted: bool = False
    # Set when the caller already cut `output` to the tool's limit, so that a large output
    # never travels as a whole: the size and the hash of what the tool really returned.
    full_chars: int | None = Field(default=None, ge=0)
    full_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _cut_is_described(self) -> Self:
        if (self.full_chars is None) != (self.full_sha256 is None):
            raise ValueError("a cut output gives both its full size and its full hash")
        if self.full_chars is not None and self.full_chars < len(self.output):
            raise ValueError("the full output cannot be shorter than the part shown")
        return self


class ApprovalResolved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["approval_resolved"] = "approval_resolved"
    call_id: str
    status: ApprovalStatus

    @model_validator(mode="after")
    def _resolved(self) -> Self:
        if self.status is ApprovalStatus.PENDING:
            raise ValueError("a pending approval is not resolved")
        return self


class DelegationOutcome(BaseModel):
    """How one delegated task ended. `result` is None when the task could not be run at all;
    `error` then says why, as a fixed label."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str
    result: RunResult | None = None
    error: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$", max_length=60)

    @model_validator(mode="after")
    def _one_of(self) -> Self:
        if (self.result is None) == (self.error is None):
            raise ValueError("a delegation ends with a result or with an error")
        return self


class DelegationsReturned(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["delegations_returned"] = "delegations_returned"
    outcomes: tuple[DelegationOutcome, ...] = Field(min_length=1)


Observation = Annotated[
    LLMReplied | LLMFailed | ToolReturned | ApprovalResolved | DelegationsReturned,
    Field(discriminator="kind"),
]


class Transition(BaseModel):
    """One step of the machine: the new state, what to do next, and what to write to the
    audit log (IDs and hashes only, SPEC 4.7)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: RunState
    command: Command
    audit: tuple[AuditEventDraft, ...] = ()
