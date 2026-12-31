"""The agent runtime (SPEC 4.2, PLAN G13, ADR 0001): a pure state machine.

`AgentRuntime.start` and `AgentRuntime.step` take the state of a run and what just happened,
and return the new state, the next command and the audit events to write. They do no I/O and
read no clock. In production a Temporal workflow carries out the commands (M4);
`core.runtime.local` does the same in one process for tests and evals.

What the machine guarantees:

- A `CallTool` command exists only for a call the policy engine allowed, or that the owner
  approved after the engine asked for approval. There is no other way to create one.
- Budgets are checked before every command. A run over budget ends with a `BudgetExceeded`
  result, not an exception.
- Tool output is cut to the tool's limit. Output written by other people is fenced, and the
  run that reads it is tainted for the rest of its life.
- A tool that fails, a call that is denied and arguments that do not validate are answers the
  model receives. None of them ends the run.
- The final answer must fit the agent's output model. One correction is allowed.
- A `Delegate` command exists only for delegations the policy engine allowed. The tasks it
  starts never get more budget than this run has left, and what they spend counts as spent
  by this run.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from core.audit.chain import AuditEventDraft, AuditEventType, canonical_json
from core.context.builder import BlockKind, BuiltContext
from core.context.tokens import TokenCounter, Utf8TokenEstimator
from core.domain.agent import AgentInstance
from core.domain.approval import ApprovalStatus
from core.domain.budget import Budget
from core.domain.policy import Decision, PolicyDecision
from core.domain.space import Space
from core.domain.task import RunStatus
from core.domain.tool import (
    ToolArgumentsError,
    ToolDefinition,
    ToolSpec,
    validation_problems,
)
from core.llm.models import (
    LLMRequest,
    LLMResponse,
    Message,
    Part,
    Role,
    StopReason,
    TextPart,
    ToolResultPart,
    ToolUsePart,
)
from core.llm.pricing import ModelPrice, PriceTable
from core.orchestration.brief import DelegationBrief
from core.orchestration.registry import AgentRegistry
from core.policy.engine import DelegationRequest, PolicyRequest, decide, decide_delegation
from core.runtime.budget import BudgetExceeded, BudgetKind, elapsed_s, exceeded
from core.runtime.state import (
    ApprovalResolved,
    AwaitingApproval,
    AwaitingDelegation,
    AwaitingLLM,
    AwaitingTool,
    CallLLM,
    CallTool,
    Command,
    Delegate,
    Delegation,
    DelegationOutcome,
    DelegationsReturned,
    Finish,
    LLMFailed,
    LLMPurpose,
    LLMReplied,
    Observation,
    PendingCall,
    Phase,
    RequestApproval,
    RunResult,
    RunState,
    ToolReturned,
    Transition,
)
from core.tools.registry import ToolRegistry
from core.untrusted import NOTICE, wrap_untrusted

ESCALATE_TOOL = "runtime.escalate"
DELEGATE_TOOL = "runtime.delegate"
POLICY_ACTOR = "policy"
RUNTIME_ACTOR = "runtime"

SUMMARY_SYSTEM = (
    "You keep the working notes of an agent in the middle of a task. Summarise the steps you "
    "are given for the agent that will continue: what was done, what was found, what was "
    "decided and what is still open. Keep identifiers, names, dates and amounts exactly. "
    "Write plain text, at most 300 words. " + NOTICE
)
RETRY_NOTICE = (
    "Your answer did not match the required output format. Problems: {problems}. "
    "Reply again with only the JSON object."
)


class EscalateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=2000)


ESCALATE_SPEC = ToolSpec(
    name=ESCALATE_TOOL,
    description=(
        "Stop and hand the task to the owner. Use it when the task cannot be completed "
        "safely or needs a decision only the owner can make. Give the reason."
    ),
    input_schema=EscalateInput.model_json_schema(),
)


class DelegateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=120)
    brief: DelegationBrief


def delegate_spec(targets: tuple[AgentInstance, ...]) -> ToolSpec:
    """The delegation tool as one agent sees it: it names the agents that agent may use."""
    lines = [
        "Hand a task to another agent and wait for its result. The agent starts from your "
        "brief alone and sees nothing else of this conversation. Several calls in one reply "
        "run side by side. Set expected_output_schema to what the agent returns. Agents you "
        "may use:"
    ]
    lines += [f"- {t.id}: {t.description} Returns {t.output_schema}." for t in targets]
    return ToolSpec(
        name=DELEGATE_TOOL,
        description="\n".join(lines),
        input_schema=DelegateInput.model_json_schema(),
    )


class RuntimeConfigError(Exception):
    """The pieces a run was built from do not belong together."""


class ProtocolError(Exception):
    """The caller reported something the machine was not waiting for. This is a bug in the
    caller, so it is raised and never turned into a result."""


class RuntimeSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Output tokens one model call may produce, before budgets cut it further.
    max_output_tokens: int = Field(default=4096, gt=0)
    # Older turns are summarised once the estimated prompt is larger than this.
    compact_over_tokens: int = Field(default=60_000, gt=0)
    # How many of the latest exchanges (model reply plus tool results) stay word for word.
    keep_recent_exchanges: int = Field(default=2, ge=1)
    summary_max_tokens: int = Field(default=1024, gt=0)
    # How much of a delegated task's result the delegating agent is shown.
    max_delegation_output_chars: int = Field(default=20_000, gt=0)


@dataclass(frozen=True)
class RunConfig:
    """What stays fixed for one run."""

    space: Space
    task_id: UUID
    run_id: UUID
    agent: AgentInstance
    registry: ToolRegistry
    budget: Budget
    prices: PriceTable
    output_model: type[BaseModel]
    settings: RuntimeSettings = field(default_factory=RuntimeSettings)
    counter: TokenCounter = field(default_factory=Utf8TokenEstimator)
    # The agents of the space, for delegation. Without it the run cannot delegate.
    agents: AgentRegistry | None = None
    # How many delegations lie between the owner's task and this run.
    depth: int = 0
    # The depth limit handed down by the delegating run. None for a task the owner started.
    depth_limit: int | None = None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _error_text(kind: str, **details: JsonValue) -> str:
    return canonical_json({"error": {"type": kind, **details}})


def _truncate(text: str, limit: int, full_chars: int | None = None) -> tuple[str, bool]:
    """Cut `text` to `limit` characters and say so. `full_chars` is the length of the whole
    text when `text` is only its beginning."""
    total = len(text) if full_chars is None else full_chars
    shown = text[:limit]
    if total <= len(shown):
        return text, False
    return f"{shown}\n[truncated: {len(shown)} of {total} characters shown]", True


@dataclass(frozen=True)
class _Judged:
    """One proposed delegation after validation and the policy check. `target` is set only
    when it may go ahead."""

    use: ToolUsePart
    request: DelegateInput | None
    problems: tuple[str, ...]
    decision: PolicyDecision | None
    target: AgentInstance | None


def _part_text(part: Part) -> str:
    if isinstance(part, TextPart):
        return part.text
    if isinstance(part, ToolUsePart):
        return f"{part.name} {canonical_json(part.input)}"
    return part.content


def _transcript(turns: tuple[Message, ...]) -> str:
    lines: list[str] = []
    for message in turns:
        for part in message.parts:
            if isinstance(part, TextPart):
                lines.append(f"[{message.role.value}] {part.text}")
            elif isinstance(part, ToolUsePart):
                lines.append(f"[assistant called {part.name}] {canonical_json(part.input)}")
            else:
                lines.append(f"[result of {part.tool_use_id}] {part.content}")
    return "\n".join(lines)


class _Work:
    """The state being built during one step, and the audit events gathered on the way."""

    def __init__(self, config: RunConfig, state: RunState, now: datetime) -> None:
        self.config = config
        self.state = state
        self.now = now
        self.audit: list[AuditEventDraft] = []

    def set(self, **changes: object) -> None:
        self.state = self.state.model_copy(update=changes)

    def record(self, event_type: AuditEventType, actor: str, payload: dict[str, JsonValue]) -> None:
        self.audit.append(
            AuditEventDraft(
                space=self.config.space,
                event_type=event_type,
                actor=actor,
                task_id=self.config.task_id,
                run_id=self.config.run_id,
                payload=payload,
            )
        )

    def append_user(self, parts: tuple[Part, ...]) -> None:
        """Add to the user's side of the conversation, keeping user and assistant in turn."""
        turns = self.state.turns
        if turns and turns[-1].role is Role.USER:
            merged = Message(role=Role.USER, parts=(*turns[-1].parts, *parts))
            self.set(turns=(*turns[:-1], merged))
        elif not turns:
            # Nothing but the brief so far: the notice joins the brief.
            self.set(brief="\n\n".join([self.state.brief, *(_part_text(p) for p in parts)]))
        else:
            self.set(turns=(*turns, Message(role=Role.USER, parts=parts)))

    def answer(self, use: ToolUsePart, content: str, *, is_error: bool) -> None:
        """Record the result of the call at the head of the queue and move on to the next."""
        result = ToolResultPart(tool_use_id=use.id, content=content, is_error=is_error)
        self.set(queue=self.state.queue[1:], results=(*self.state.results, result), pending=None)


class AgentRuntime:
    def __init__(self, config: RunConfig) -> None:
        if config.agent.space is not config.space:
            raise RuntimeConfigError("the agent belongs to another space than the run")
        if config.registry.space is not config.space:
            raise RuntimeConfigError("the tool registry belongs to another space than the run")
        if config.agents is not None and config.agents.space is not config.space:
            raise RuntimeConfigError("the agent registry belongs to another space than the run")
        if config.depth < 0 or (config.depth_limit is not None and config.depth_limit < 0):
            raise RuntimeConfigError("depth and depth limit cannot be negative")
        self._config = config
        self._price: ModelPrice = config.prices.price(config.agent.model)
        self._output_schema: dict[str, JsonValue] = config.output_model.model_json_schema()
        self._agents = config.agents or AgentRegistry(config.space, ())
        own_limit = config.agent.max_delegation_depth
        # The strictest limit of this agent and of every agent above it applies.
        self._depth_limit = (
            own_limit if config.depth_limit is None else min(own_limit, config.depth_limit)
        )

    @property
    def config(self) -> RunConfig:
        return self._config

    def start(
        self, context: BuiltContext, *, now: datetime, tainted_brief: bool = False
    ) -> Transition:
        """Begin a run from an assembled context.

        `tainted_brief` is true when the brief was written by a run that had read untrusted
        text. The new run is then tainted from its first step (PLAN G7).
        """
        config = self._config
        if context.space is not config.space or context.agent_id != config.agent.id:
            raise RuntimeConfigError("the context was built for another space or agent")
        offered = {tool.name for tool in context.tools}
        not_callable = sorted(
            offered - set(config.agent.tools) | {n for n in offered if not config.registry.get(n)}
        )
        if not_callable:
            raise RuntimeConfigError(
                f"the context offers tools the agent cannot call: {', '.join(not_callable)}"
            )
        system = "\n\n".join(
            text
            for kind in (
                BlockKind.SYSTEM_PROMPT,
                BlockKind.PROFILE,
                BlockKind.PREFERENCES,
                # With the instructions and never with the task: the task may hold a
                # message somebody else wrote, and these lines are the owner's.
                BlockKind.BRAIN,
            )
            if (text := context.block(kind).text)
        )
        brief = "\n\n".join(
            text
            for kind in (BlockKind.MEMORY, BlockKind.TASK_BRIEF)
            if (text := context.block(kind).text)
        )
        state = RunState(
            space=config.space,
            task_id=config.task_id,
            run_id=config.run_id,
            agent_id=config.agent.id,
            phase=Phase.PLAN,
            system=system,
            brief=brief,
            tools=(*context.tools, *self._delegation_tools(), ESCALATE_SPEC),
            started_at=now,
            tainted=context.contains_untrusted or tainted_brief,
        )
        work = _Work(config, state, now)
        return self._transition(work, self._plan(work))

    def _take_up(self, state: RunState, now: datetime) -> _Work:
        """The state of this runtime's own run, still under way, ready to be moved on."""
        config = self._config
        if state.space is not config.space or state.run_id != config.run_id:
            raise ProtocolError("this state belongs to another run")
        if state.result is not None:
            raise ProtocolError("the run has already finished")
        return _Work(config, state, now)

    def step(self, state: RunState, observation: Observation, *, now: datetime) -> Transition:
        config = self._config
        work = self._take_up(state, now)
        awaiting = state.awaiting
        if isinstance(awaiting, AwaitingLLM) and isinstance(observation, LLMReplied):
            command = self._on_reply(work, awaiting, observation.response)
        elif isinstance(awaiting, AwaitingLLM) and isinstance(observation, LLMFailed):
            work.record(
                AuditEventType.LLM_CALL,
                config.agent.id,
                {"step_no": state.usage.steps, "outcome": "failed", "error": observation.error},
            )
            # A call that ended because the run's time ran out is the time budget at work.
            over = self._over_budget(work)
            command = (
                self._finish(work, RunStatus.FAILED, reason=f"llm_{observation.error}")
                if over is None
                else self._stop(work, over)
            )
        elif (
            isinstance(awaiting, AwaitingTool)
            and isinstance(observation, ToolReturned)
            and observation.call_id == awaiting.call_id
        ):
            command = self._on_tool_result(work, observation)
        elif (
            isinstance(awaiting, AwaitingApproval)
            and isinstance(observation, ApprovalResolved)
            and observation.call_id == awaiting.call_id
        ):
            command = self._on_approval(work, awaiting, observation)
        elif isinstance(awaiting, AwaitingDelegation) and isinstance(
            observation, DelegationsReturned
        ):
            command = self._on_delegations(work, awaiting, observation)
        else:
            raise ProtocolError(f"unexpected {observation.kind} while waiting for {awaiting}")
        return self._transition(work, command)

    def interrupt(self, state: RunState, *, reason: str, now: datetime) -> Transition:
        """End a run from outside, whatever it is waiting for. Used when the owner pauses
        the agent (SPEC 7): the run ends as escalated, with `reason`, and what it had spent
        is reported as usual. Nothing it was waiting for is taken into the result."""
        work = self._take_up(state, now)
        return self._transition(work, self._finish(work, RunStatus.ESCALATED, reason=reason))

    @staticmethod
    def _transition(work: _Work, command: Command) -> Transition:
        return Transition(state=work.state, command=command, audit=tuple(work.audit))

    # Budgets

    def _over_budget(self, work: _Work) -> BudgetExceeded | None:
        state = work.state
        return exceeded(self._config.budget, state.usage, state.started_at, work.now)

    def _time_left(self, work: _Work) -> float:
        state = work.state
        used = elapsed_s(state.usage, state.started_at, work.now)
        return self._config.budget.timeout_s - used

    def _stop(self, work: _Work, over: BudgetExceeded) -> Command:
        return self._finish(work, RunStatus.BUDGET_EXCEEDED, exceeded=over)

    def _output_cap(
        self, work: _Work, prompt_tokens: int, wanted: int
    ) -> tuple[int, BudgetKind | None, BudgetExceeded | None]:
        """How many output tokens the next model call may use.

        Returns the cap, the budget that lowered it (if any), and the reason to stop instead
        when not even one output token fits.
        """
        budget, usage = self._config.budget, work.state.usage
        by_tokens = budget.max_tokens - usage.tokens - prompt_tokens
        by_cost = self._price.max_output_within(prompt_tokens, budget.max_cost_usd - usage.cost_usd)
        if by_tokens <= 0:
            return (
                0,
                BudgetKind.TOKENS,
                BudgetExceeded(
                    kind=BudgetKind.TOKENS,
                    limit=Decimal(budget.max_tokens),
                    used=Decimal(usage.tokens),
                    projected=Decimal(usage.tokens + prompt_tokens + 1),
                ),
            )
        if by_cost <= 0:
            return (
                0,
                BudgetKind.COST,
                BudgetExceeded(
                    kind=BudgetKind.COST,
                    limit=budget.max_cost_usd,
                    used=usage.cost_usd,
                    projected=usage.cost_usd + self._price.worst_case(prompt_tokens, 1),
                ),
            )
        cap = min(wanted, by_tokens, by_cost)
        if cap == wanted:
            return cap, None, None
        return cap, BudgetKind.TOKENS if by_tokens <= by_cost else BudgetKind.COST, None

    # Model calls

    def _estimate(
        self, system: str, messages: tuple[Message, ...], tools: tuple[ToolSpec, ...]
    ) -> int:
        count = self._config.counter.count
        total = count(system) + sum(count(_part_text(p)) for m in messages for p in m.parts)
        if tools:
            total += count(canonical_json({"tools": [t.model_dump(mode="json") for t in tools]}))
        return total

    def _plan(self, work: _Work) -> Command:
        over = self._over_budget(work)
        if over is not None:
            return self._stop(work, over)
        state, settings = work.state, self._config.settings
        old_turns = self._turns_to_summarise(state)
        if old_turns:
            earlier = f"## Earlier summary\n{state.summary}\n\n" if state.summary else ""
            content = (
                f"{state.brief}\n\n{earlier}## Steps to summarise\n"
                f"{_transcript(state.turns[:old_turns])}"
            )
            return self._call_llm(
                work,
                AwaitingLLM(purpose=LLMPurpose.SUMMARISE, summarised_turns=old_turns),
                system=SUMMARY_SYSTEM,
                messages=(Message.user(content),),
                tools=(),
                output_schema=None,
                wanted=settings.summary_max_tokens,
            )
        return self._call_llm(
            work,
            AwaitingLLM(purpose=LLMPurpose.ACT),
            system=state.system,
            messages=state.messages(),
            tools=state.tools,
            output_schema=self._output_schema,
            wanted=settings.max_output_tokens,
        )

    def _turns_to_summarise(self, state: RunState) -> int:
        """How many of the oldest turns to replace with a summary now. Zero for none."""
        settings = self._config.settings
        old = len(state.turns) - 2 * settings.keep_recent_exchanges
        if state.compaction_failed or old <= 0 or len(state.turns) % 2:
            return 0
        prompt = self._estimate(state.system, state.messages(), state.tools)
        return old if prompt > settings.compact_over_tokens else 0

    def _call_llm(
        self,
        work: _Work,
        awaiting: AwaitingLLM,
        *,
        system: str,
        messages: tuple[Message, ...],
        tools: tuple[ToolSpec, ...],
        output_schema: dict[str, JsonValue] | None,
        wanted: int,
    ) -> Command:
        prompt_tokens = self._estimate(system, messages, tools)
        cap, capped_by, stop = self._output_cap(work, prompt_tokens, wanted)
        if stop is not None:
            return self._stop(work, stop)
        request = LLMRequest(
            model=self._config.agent.model,
            system=system,
            messages=messages,
            tools=tools,
            max_output_tokens=cap,
            output_schema=output_schema,
        )
        work.set(phase=Phase.PLAN, awaiting=awaiting.model_copy(update={"capped_by": capped_by}))
        return CallLLM(
            space=self._config.space,
            run_id=self._config.run_id,
            step_no=work.state.usage.steps,
            purpose=awaiting.purpose,
            request=request,
            timeout_s=self._time_left(work),
        )

    def _on_reply(self, work: _Work, awaiting: AwaitingLLM, response: LLMResponse) -> Command:
        step_no = work.state.usage.steps
        cost = self._price.cost(response.usage)
        work.set(usage=work.state.usage.with_llm_call(response.usage, cost))
        work.record(
            AuditEventType.LLM_CALL,
            self._config.agent.id,
            {
                "step_no": step_no,
                "outcome": "replied",
                "purpose": awaiting.purpose.value,
                "model": response.model,
                "stop_reason": response.stop_reason.value,
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "cache_read_tokens": response.usage.cache_read_tokens,
                "cache_write_tokens": response.usage.cache_write_tokens,
                "cost_usd": str(cost),
                "response_sha256": _sha256(canonical_json(response.model_dump(mode="json"))),
                "tool_calls": [{"call_id": use.id, "tool": use.name} for use in response.tool_uses],
            },
        )
        if awaiting.purpose is LLMPurpose.SUMMARISE:
            return self._on_summary(work, awaiting, response)
        match response.stop_reason:
            case StopReason.REFUSAL:
                return self._finish(work, RunStatus.ESCALATED, reason="model_refused")
            case StopReason.CONTEXT_OVERFLOW:
                return self._finish(work, RunStatus.FAILED, reason="context_overflow")
            case StopReason.OTHER:
                return self._finish(work, RunStatus.FAILED, reason="unexpected_stop")
            case StopReason.MAX_TOKENS:
                return self._on_truncated(work, awaiting)
            case StopReason.END_TURN | StopReason.TOOL_USE:
                pass
        if response.parts:
            work.set(turns=(*work.state.turns, Message(role=Role.ASSISTANT, parts=response.parts)))
        uses = response.tool_uses
        if not uses:
            return self._final_output(work, response.text)
        for use in uses:
            if use.name == ESCALATE_TOOL:
                return self._escalate(work, use)
        work.set(queue=uses, results=())
        return self._advance(work)

    def _on_truncated(self, work: _Work, awaiting: AwaitingLLM) -> Command:
        over = self._over_budget(work)
        if over is not None:
            return self._stop(work, over)
        if awaiting.capped_by is not None:
            budget, usage = self._config.budget, work.state.usage
            limit, used = (
                (Decimal(budget.max_tokens), Decimal(usage.tokens))
                if awaiting.capped_by is BudgetKind.TOKENS
                else (budget.max_cost_usd, usage.cost_usd)
            )
            return self._stop(work, BudgetExceeded(kind=awaiting.capped_by, limit=limit, used=used))
        return self._finish(work, RunStatus.FAILED, reason="output_truncated")

    def _on_summary(self, work: _Work, awaiting: AwaitingLLM, response: LLMResponse) -> Command:
        summary = response.text.strip()
        if response.stop_reason is StopReason.END_TURN and summary:
            work.set(summary=summary, turns=work.state.turns[awaiting.summarised_turns :])
        else:
            # Go on without a summary. If the context then outgrows the model, the run fails
            # with `context_overflow`; it never loops on summaries.
            work.set(compaction_failed=True)
        return self._plan(work)

    def _escalate(self, work: _Work, use: ToolUsePart) -> Command:
        try:
            detail = EscalateInput.model_validate(use.input).reason
        except ValidationError:
            detail = None
        return self._finish(work, RunStatus.ESCALATED, reason="model_escalated", detail=detail)

    def _final_output(self, work: _Work, text: str) -> Command:
        try:
            output = self._config.output_model.model_validate_json(text)
        except ValidationError as error:
            if work.state.output_retry_used:
                return self._finish(work, RunStatus.FAILED, reason="invalid_output")
            problems = ", ".join(validation_problems(error))
            work.append_user((TextPart(text=RETRY_NOTICE.format(problems=problems)),))
            work.set(output_retry_used=True)
            return self._plan(work)
        return self._finish(work, RunStatus.DONE, output=output.model_dump(mode="json"))

    # Tool calls

    def _advance(self, work: _Work) -> Command:
        """Handle the proposed calls one by one, then show the model their results."""
        while work.state.queue:
            use = work.state.queue[0]
            command = (
                self._delegate(work) if use.name == DELEGATE_TOOL else self._propose(work, use)
            )
            if command is not None:
                return command
        results = work.state.results
        work.set(results=())
        work.append_user(results)
        return self._plan(work)

    def _propose(self, work: _Work, use: ToolUsePart) -> Command | None:
        """Decide one proposed call. Returns the command to carry out, or None if the call
        was answered on the spot (invalid or denied)."""
        config, state = self._config, work.state
        tool = config.registry.get(use.name) if use.name in config.agent.tools else None
        arguments = use.input
        if tool is not None:
            try:
                arguments = tool.validate_arguments(use.input)
            except ToolArgumentsError as error:
                self._record_tool(work, use, outcome="invalid_arguments")
                work.answer(
                    use,
                    _error_text("invalid_arguments", problems=list(error.problems)),
                    is_error=True,
                )
                return None
        decision = decide(
            PolicyRequest(
                space=config.space,
                agent=config.agent,
                registry=config.registry,
                tool=use.name,
                arguments=arguments,
                tainted=state.tainted,
            )
        )
        work.record(
            AuditEventType.POLICY_DECISION,
            POLICY_ACTOR,
            {
                "call_id": use.id,
                "tool": use.name,
                "decision": decision.decision.value,
                "rule": decision.rule,
                "reason": decision.reason,
                "tainted": state.tainted,
                "arguments_sha256": _sha256(canonical_json(dict(arguments))),
            },
        )
        if decision.decision is Decision.DENY or tool is None:
            work.answer(
                use,
                _error_text("policy_denied", rule=decision.rule, message=decision.reason),
                is_error=True,
            )
            return None
        over = self._over_budget(work)
        if over is not None:
            return self._stop(work, over)
        pending = PendingCall(call_id=use.id, tool=tool.name, arguments=arguments)
        if decision.decision is Decision.REQUIRE_APPROVAL:
            payload: dict[str, JsonValue] = {
                "agent_id": config.agent.id,
                "tool": tool.name,
                "arguments": arguments,
            }
            work.set(
                phase=Phase.ACT,
                pending=pending,
                awaiting=AwaitingApproval(call_id=use.id, requested_at=work.now),
            )
            self._record_approval(work, pending, "requested")
            return RequestApproval(
                space=config.space,
                task_id=config.task_id,
                run_id=config.run_id,
                call_id=use.id,
                tool=tool.name,
                payload=payload,
            )
        return self._call_tool(work, tool, pending, approved=False)

    def _call_tool(
        self, work: _Work, tool: ToolDefinition, pending: PendingCall, *, approved: bool
    ) -> Command:
        config = self._config
        step_no = work.state.usage.steps
        work.set(phase=Phase.ACT, pending=pending, awaiting=AwaitingTool(call_id=pending.call_id))
        return CallTool(
            space=config.space,
            run_id=config.run_id,
            step_no=step_no,
            call_id=pending.call_id,
            tool=tool.name,
            arguments=pending.arguments,
            idempotency_key=f"{config.run_id}:{step_no}:{tool.name}",
            timeout_s=min(tool.timeout_s, self._time_left(work)),
            approved=approved,
        )

    def _pending(self, work: _Work) -> tuple[ToolUsePart, PendingCall, ToolDefinition]:
        state = work.state
        pending = state.pending
        tool = None if pending is None else self._config.registry.get(pending.tool)
        if pending is None or tool is None or not state.queue:
            raise ProtocolError("no tool call is in progress")
        return state.queue[0], pending, tool

    def _on_approval(
        self, work: _Work, awaiting: AwaitingApproval, observation: ApprovalResolved
    ) -> Command:
        use, pending, tool = self._pending(work)
        waited = (work.now - awaiting.requested_at).total_seconds()
        work.set(usage=work.state.usage.with_approval_wait(waited))
        self._record_approval(work, pending, observation.status.value)
        if observation.status is not ApprovalStatus.APPROVED:
            kind = f"approval_{observation.status.value}"
            work.answer(use, _error_text(kind, message="the owner did not approve"), is_error=True)
            return self._advance(work)
        # Budgets were checked before asking, and the wait itself is not charged.
        return self._call_tool(work, tool, pending, approved=True)

    def _on_tool_result(self, work: _Work, observation: ToolReturned) -> Command:
        use, _, tool = self._pending(work)
        step_no = work.state.usage.steps
        work.set(usage=work.state.usage.with_tool_call())
        untrusted = tool.returns_untrusted or observation.untrusted
        # The caller may have cut the output already; then it says how long the whole was.
        full_chars = (
            len(observation.output) if observation.full_chars is None else observation.full_chars
        )
        text, truncated = _truncate(observation.output, tool.max_output_chars, full_chars)
        if observation.is_error:
            text = _error_text(observation.error_type or "tool_error", message=text)
        content = wrap_untrusted(text, source=tool.name) if untrusted else text
        self._record_tool(
            work,
            use,
            outcome=(observation.error_type or "tool_error") if observation.is_error else "ok",
            step_no=step_no,
            output_sha256=observation.full_sha256 or _sha256(observation.output),
            output_chars=full_chars,
            truncated=truncated,
            untrusted=untrusted,
        )
        work.set(tainted=work.state.tainted or untrusted)
        work.answer(use, content, is_error=observation.is_error)
        return self._advance(work)

    # Delegation

    def _delegation_tools(self) -> tuple[ToolSpec, ...]:
        targets = self._agents.delegates_of(self._config.agent)
        if not targets or self._config.depth >= self._depth_limit:
            return ()
        return (delegate_spec(targets),)

    def _judge(self, use: ToolUsePart) -> _Judged:
        config = self._config
        try:
            request = DelegateInput.model_validate(use.input)
        except ValidationError as error:
            return _Judged(use, None, validation_problems(error), None, None)
        decision = decide_delegation(
            DelegationRequest(
                space=config.space,
                agent=config.agent,
                agents=self._agents,
                target=request.agent_id,
                expected_output_schema=request.brief.expected_output_schema,
                depth=config.depth,
                depth_limit=self._depth_limit,
            )
        )
        allowed = decision.decision is Decision.ALLOW
        target = self._agents.get(request.agent_id) if allowed else None
        return _Judged(use, request, (), decision, target)

    def _record_delegation_decision(self, work: _Work, judged: _Judged) -> None:
        if judged.request is None or judged.decision is None:
            self._record_tool(work, judged.use, outcome="invalid_arguments")
            return
        work.record(
            AuditEventType.POLICY_DECISION,
            POLICY_ACTOR,
            {
                "call_id": judged.use.id,
                "tool": DELEGATE_TOOL,
                "target": judged.request.agent_id,
                "decision": judged.decision.decision.value,
                "rule": judged.decision.rule,
                "reason": judged.decision.reason,
                "tainted": work.state.tainted,
                "arguments_sha256": _sha256(canonical_json(dict(judged.use.input))),
            },
        )

    def _refuse(self, work: _Work, judged: _Judged) -> None:
        self._record_delegation_decision(work, judged)
        if judged.decision is None:
            text = _error_text("invalid_arguments", problems=list(judged.problems))
        else:
            text = _error_text(
                "policy_denied", rule=judged.decision.rule, message=judged.decision.reason
            )
        work.answer(judged.use, text, is_error=True)

    def _child_budget(self, work: _Work, target: AgentInstance, share: int) -> Budget | None:
        """What one of `share` delegated tasks may spend: an equal part of what this run has
        left, and never more than the target agent's own budget. None if a part is empty."""
        budget, usage, own = self._config.budget, work.state.usage, target.budgets
        steps = min(own.max_steps, (budget.max_steps - usage.steps) // share)
        tokens = min(own.max_tokens, (budget.max_tokens - usage.tokens) // share)
        cost = min(
            own.max_cost_usd,
            ((budget.max_cost_usd - usage.cost_usd) / share).quantize(
                Decimal("0.000001"), rounding=ROUND_DOWN
            ),
        )
        seconds = min(own.timeout_s, int(self._time_left(work)))
        if steps < 1 or tokens < 1 or cost <= 0 or seconds < 1:
            return None
        return Budget(max_steps=steps, max_tokens=tokens, max_cost_usd=cost, timeout_s=seconds)

    def _delegate(self, work: _Work) -> Command | None:
        """Handle the delegation at the head of the queue. A call that is invalid or denied
        is answered on the spot. An allowed one starts together with the allowed ones that
        follow it directly, because calls of one reply do not depend on each other."""
        config = self._config
        first = self._judge(work.state.queue[0])
        if first.target is None or first.request is None:
            self._refuse(work, first)
            return None
        batch: list[tuple[_Judged, DelegateInput, AgentInstance]] = [
            (first, first.request, first.target)
        ]
        for use in work.state.queue[1:]:
            judged = self._judge(use) if use.name == DELEGATE_TOOL else None
            if judged is None or judged.request is None or judged.target is None:
                break
            batch.append((judged, judged.request, judged.target))
        for judged, _, _ in batch:
            self._record_delegation_decision(work, judged)
        # A budget that is used up leaves an empty part for every task, so nothing starts
        # and the run stops at its next model call.
        budgets = [self._child_budget(work, target, len(batch)) for _, _, target in batch]
        delegations: list[Delegation] = []
        for (judged, request, target), budget in zip(batch, budgets, strict=True):
            if budget is None:
                break
            delegations.append(
                Delegation(
                    call_id=judged.use.id,
                    task_id=uuid5(
                        config.run_id, f"delegate:{work.state.usage.llm_calls}:{judged.use.id}"
                    ),
                    agent_id=target.id,
                    brief=request.brief,
                    budget=budget,
                    depth=config.depth + 1,
                    depth_limit=self._depth_limit,
                    tainted_brief=work.state.tainted,
                )
            )
        if len(delegations) != len(batch):
            for judged, _, _ in batch:
                work.answer(
                    judged.use,
                    _error_text("budget_too_small", message="not enough budget left to delegate"),
                    is_error=True,
                )
            return None
        for delegation in delegations:
            work.record(
                AuditEventType.DELEGATION,
                config.agent.id,
                {
                    "call_id": delegation.call_id,
                    "status": "started",
                    "child_task_id": str(delegation.task_id),
                    "agent_id": delegation.agent_id,
                    "depth": delegation.depth,
                    "tainted_brief": delegation.tainted_brief,
                    "brief_sha256": _sha256(delegation.brief.model_dump_json()),
                    "budget": json.loads(delegation.budget.model_dump_json()),
                },
            )
        work.set(
            phase=Phase.ACT,
            pending=None,
            awaiting=AwaitingDelegation(call_ids=tuple(d.call_id for d in delegations)),
        )
        return Delegate(
            space=config.space,
            task_id=config.task_id,
            run_id=config.run_id,
            delegations=tuple(delegations),
        )

    def _on_delegations(
        self, work: _Work, awaiting: AwaitingDelegation, observation: DelegationsReturned
    ) -> Command:
        if tuple(outcome.call_id for outcome in observation.outcomes) != awaiting.call_ids:
            raise ProtocolError("the outcomes do not match the delegations that were started")
        waited = 0.0
        for outcome in observation.outcomes:
            use = work.state.queue[0]
            waited = max(waited, self._fold_delegation(work, use, outcome))
        # Delegated runs that waited for the owner side by side waited once.
        work.set(usage=work.state.usage.with_approval_wait(waited))
        return self._advance(work)

    def _fold_delegation(self, work: _Work, use: ToolUsePart, outcome: DelegationOutcome) -> float:
        """Take one delegated task's outcome into this run. Returns how long that task waited
        for approvals."""
        agent_id = DelegateInput.model_validate(use.input).agent_id
        result = outcome.result
        payload: dict[str, JsonValue] = {"call_id": use.id, "agent_id": agent_id}
        if result is None:
            text = _error_text("delegation_failed", reason=outcome.error)
            payload |= {"status": "not_run", "reason": outcome.error}
            work.record(AuditEventType.DELEGATION, self._config.agent.id, payload)
            work.answer(use, text, is_error=True)
            return 0.0
        work.set(usage=work.state.usage.with_delegated(result.usage))
        done = result.status is RunStatus.DONE
        if done:
            text = canonical_json({"status": result.status.value, "output": result.output})
        else:
            text = _error_text(
                f"delegation_{result.status.value}", reason=result.reason, detail=result.detail
            )
        text, _ = _truncate(text, self._config.settings.max_delegation_output_chars)
        payload |= {
            "status": result.status.value,
            "reason": result.reason,
            "tainted": result.tainted,
            "steps": result.usage.steps,
            "tokens": result.usage.tokens,
            "cost_usd": str(result.usage.cost_usd),
            "result_sha256": _sha256(result.model_dump_json()),
        }
        work.record(AuditEventType.DELEGATION, self._config.agent.id, payload)
        # What a tainted run wrote is untrusted text, and reading it taints this run (G7).
        content = wrap_untrusted(text, source=f"delegate:{agent_id}") if result.tainted else text
        work.set(tainted=work.state.tainted or result.tainted)
        work.answer(use, content, is_error=not done)
        return result.usage.approval_wait_s

    # Audit and results

    def _record_tool(
        self,
        work: _Work,
        use: ToolUsePart,
        *,
        outcome: str,
        step_no: int | None = None,
        output_sha256: str | None = None,
        output_chars: int = 0,
        truncated: bool = False,
        untrusted: bool = False,
    ) -> None:
        payload: dict[str, JsonValue] = {"call_id": use.id, "tool": use.name, "outcome": outcome}
        if step_no is not None:
            payload["step_no"] = step_no
        if output_sha256 is not None:
            payload |= {
                "output_sha256": output_sha256,
                "output_chars": output_chars,
                "truncated": truncated,
                "untrusted": untrusted,
            }
        work.record(AuditEventType.TOOL_CALL, self._config.agent.id, payload)

    def _record_approval(self, work: _Work, pending: PendingCall, status: str) -> None:
        work.record(
            AuditEventType.APPROVAL,
            self._config.agent.id if status == "requested" else RUNTIME_ACTOR,
            {
                "call_id": pending.call_id,
                "tool": pending.tool,
                "status": status,
                "arguments_sha256": _sha256(canonical_json(pending.arguments)),
            },
        )

    def _finish(
        self,
        work: _Work,
        status: RunStatus,
        *,
        output: dict[str, JsonValue] | None = None,
        reason: str | None = None,
        detail: str | None = None,
        exceeded: BudgetExceeded | None = None,
    ) -> Command:
        config, state = self._config, work.state
        result = RunResult(
            status=status,
            output=output,
            reason=reason,
            detail=detail,
            exceeded=exceeded,
            usage=state.usage,
            tainted=state.tainted,
        )
        work.set(
            phase=Phase(status.value),
            awaiting=None,
            pending=None,
            queue=(),
            results=(),
            result=result,
        )
        usage, budget = state.usage, config.budget
        work.record(
            AuditEventType.BUDGET_USAGE,
            RUNTIME_ACTOR,
            {
                "steps": usage.steps,
                "llm_calls": usage.llm_calls,
                "tool_calls": usage.tool_calls,
                "tokens": usage.tokens,
                "cost_usd": str(usage.cost_usd),
                "delegations": usage.delegations,
                "elapsed_s": round(elapsed_s(usage, state.started_at, work.now), 3),
                "approval_wait_s": round(usage.approval_wait_s, 3),
                "limits": json.loads(budget.model_dump_json()),
                "exceeded": None if exceeded is None else exceeded.kind.value,
            },
        )
        work.record(
            AuditEventType.RESULT,
            config.agent.id,
            {
                "status": status.value,
                "reason": reason,
                "tainted": state.tainted,
                "output_sha256": None if output is None else _sha256(canonical_json(output)),
                "detail_sha256": None if detail is None else _sha256(detail),
            },
        )
        return Finish(space=config.space, run_id=config.run_id, result=result)
