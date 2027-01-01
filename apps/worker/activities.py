"""The activities of a run (ADR 0001): everything that touches the outside.

Temporal runs an activity at least once. Each one here can be repeated without doing its
work twice: a transition is recorded once (`db.runs.advance_run`), a step is stored once,
an approval is opened once, and a tool call goes through the journal in `db.tool_effects`.

An activity trusts the workflow as little as it can. The tool activity decides the policy
again from what the database says, and runs an irreversible tool only if the approval row
says the owner approved exactly this call: a row only the gateway's role can write.
"""

import asyncio
import hashlib
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid5

import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.space_config import (
    ConfigFileError,
    SpaceConfig,
    load_space_config,
    load_system_prompt,
)
from apps.worker.catalog import Catalog
from apps.worker.messages import (
    BEGIN_RUN,
    CALL_LLM,
    CALL_TOOL,
    EXPIRE_APPROVAL,
    OPEN_APPROVAL,
    RECORD_TRANSITION,
    BeginRun,
    ExpireApproval,
    LLMCall,
    OpenApproval,
    RecordAck,
    RecordTransition,
    RunPlan,
    ToolCall,
)
from core.audit.chain import AuditEventDraft, AuditEventType, canonical_json
from core.brain.models import Entry
from core.context.builder import (
    BuiltContext,
    ContextBudget,
    ContextError,
    ContextRequest,
    SystemPrompt,
    build_context,
)
from core.domain.agent import AgentInstance, OwnerData
from core.domain.approval import APPROVAL_TTL, Approval, ApprovalStatus
from core.domain.policy import Decision, PolicyDecision
from core.domain.space import Space
from core.domain.step import Step, StepKind
from core.domain.task import Run, RunStatus, Task, TaskStatus
from core.domain.tool import ToolDefinition
from core.llm.models import LLMResponse
from core.llm.pricing import PriceTable, UnknownModelError
from core.llm.provider import LLMError, LLMProvider
from core.memory.embedding import EmbeddingProvider
from core.memory.models import Episode, EpisodeDraft, MemoryMatch, Trust
from core.memory.service import MAX_QUERY_CHARS, EmbeddingError, MemoryReader, MemoryWriter
from core.policy.engine import PolicyRequest, decide
from core.runtime.budget import RunUsage
from core.runtime.ports import ApprovalChannel, ToolExecutor, ToolUnavailableError
from core.runtime.state import CallTool, RunResult, ToolReturned
from db.approvals import expire_approval, get_approval, open_approval
from db.audit import append_event
from db.memory import EpisodicMemoryStore, SemanticMemoryStore
from db.pauses import is_paused
from db.runs import (
    TASK_STATUS_OF,
    RunRecordError,
    advance_run,
    begin_run,
    record_step,
    run_is_tainted,
    set_task_status,
)
from db.tool_effects import EffectState, StoredOutput, arguments_hash, claim_effect, finish_effect

log = structlog.get_logger(__name__)

# How much of each part of the context an agent may be given, in estimated tokens. A brief
# of the largest size `TaskBrief` allows fits.
# The owner's lines are never cut, so their part holds the most one area can stand: 40
# lines of 280 characters of four bytes each. Lines in plain Spanish take a quarter of it.
CONTEXT_BUDGET = ContextBudget(
    system_prompt=6000,
    profile=1500,
    preferences=1500,
    brain=16_000,
    memory=3000,
    task_brief=20_000,
    tools=8000,
)
MEMORY_LIMIT = 8
EPISODE_LIMIT = 5
RUNTIME_ACTOR = "runtime"
POLICY_ACTOR = "policy"
_MICRO = Decimal("0.000001")
OUTCOME_UNKNOWN = (
    "An earlier attempt at this call was interrupted and it is not known whether it took "
    "effect. It was not repeated, because repeating it could do the same thing twice."
)


class ContextSource(Protocol):
    """Where the private parts of a context come from: the space's profile and preferences,
    and the agent's system prompt."""

    def load(self, space: Space, agent: AgentInstance) -> tuple[SpaceConfig, SystemPrompt]: ...


class BrainLines(Protocol):
    """Where the owner's lines for an agent come from (docs/BRAIN.md)."""

    async def given(self, agent: AgentInstance) -> tuple[Entry, ...]: ...


class ConfigDirContexts:
    """Reads them from the configuration directory, every time a run begins (PLAN G15)."""

    def __init__(self, config_dir: Path) -> None:
        self._config_dir = config_dir

    def load(self, space: Space, agent: AgentInstance) -> tuple[SpaceConfig, SystemPrompt]:
        # An agent's prompt lives in its own space's folder, so a worker that is given only
        # that folder can read it, and the same agent may have a prompt per space.
        prompt_path = f"spaces/{space.value}/{agent.system_prompt_path}"
        return (
            load_space_config(self._config_dir, space),
            load_system_prompt(self._config_dir, prompt_path),
        )


class LogChannel:
    """The channel of this phase: the owner looks at pending approvals through the gateway.
    The announcement is a log line."""

    async def announce(self, approval: Approval) -> None:
        log.info("approval_requested", approval_id=str(approval.id), run_id=str(approval.run_id))


class _RefusedError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _fatal(kind: str) -> ApplicationError:
    """An error no retry can fix."""
    return ApplicationError(kind, type=kind, non_retryable=True)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def episode_summary(objective: str, result: RunResult) -> str:
    """What a finished run leaves in episodic memory: the task, how it ended and, if it
    answered, the start of the answer."""
    outcome = (
        result.status.value if result.reason is None else f"{result.status.value} ({result.reason})"
    )
    lines = [f"Task: {objective[:600]}", f"Outcome: {outcome}"]
    if result.output is not None:
        lines.append(f"Answer: {canonical_json(result.output)[:1000]}")
    return "\n".join(lines)


class RunActivities:
    def __init__(
        self,
        *,
        catalog: Catalog,
        engine: AsyncEngine,
        llm: LLMProvider,
        tools: ToolExecutor,
        contexts: ContextSource,
        embedder: EmbeddingProvider,
        channel: ApprovalChannel | None = None,
        context_budget: ContextBudget = CONTEXT_BUDGET,
        brain: BrainLines | None = None,
    ) -> None:
        self._catalog = catalog
        self._engine = engine
        self._llm = llm
        self._tools = tools
        self._contexts = contexts
        self._embedder = embedder
        self._channel: ApprovalChannel = channel or LogChannel()
        self._context_budget = context_budget
        # The owner's brain. Without one an agent is given no line of it.
        self._brain = brain

    def all(self) -> Sequence[Callable[..., Any]]:
        return [
            self.begin_run,
            self.record_transition,
            self.call_llm,
            self.call_tool,
            self.open_approval,
            self.expire_approval,
        ]

    def _own(self, space: Space) -> None:
        if space is not self._catalog.space:
            raise _fatal("wrong_space")

    # Beginning a run

    @activity.defn(name=BEGIN_RUN)
    async def begin_run(self, call: BeginRun) -> RunPlan:
        request = call.request
        self._own(request.space)
        try:
            task = Task(
                id=request.task_id,
                space=request.space,
                origin=request.origin,
                requested_by=request.requested_by,
                agent_id=request.agent_id,
                input=request.brief.model_dump(mode="json"),
                budget=request.budget,
                parent_task_id=request.parent_task_id,
                created_at=call.started_at,
            )
            run = Run(
                id=call.run_id,
                space=request.space,
                task_id=request.task_id,
                agent_id=request.agent_id,
                started_at=call.started_at,
                tainted=request.tainted_brief,
            )
        except ValidationError:
            raise _fatal("invalid_request") from None
        created = AuditEventDraft(
            space=request.space,
            event_type=AuditEventType.TASK_CREATED,
            actor=request.requested_by,
            task_id=request.task_id,
            run_id=None,
            payload={
                "agent_id": request.agent_id,
                "origin": request.origin.value,
                "parent_task_id": None
                if request.parent_task_id is None
                else str(request.parent_task_id),
                "depth": request.depth,
                "tainted_brief": request.tainted_brief,
                "brief_sha256": _sha256(request.brief.model_dump_json()),
            },
        )
        try:
            async with self._engine.begin() as conn:
                # A task the gateway took in is already stored, with its own audit event.
                if await begin_run(conn, task, run):
                    await append_event(conn, created)
        except RunRecordError:
            raise _fatal("task_mismatch") from None
        try:
            plan, context = await self._plan(call)
        except _RefusedError as refusal:
            await self._refuse(call, refusal.reason)
            return RunPlan(refused=refusal.reason)
        async with self._engine.begin() as conn:
            await append_event(
                conn, context.audit_draft(task_id=request.task_id, run_id=call.run_id)
            )
        return plan

    async def _plan(self, call: BeginRun) -> tuple[RunPlan, BuiltContext]:
        request, catalog = call.request, self._catalog
        agent = catalog.agents.get(request.agent_id)
        if agent is None:
            raise _RefusedError("unknown_agent")
        async with self._engine.connect() as conn:
            if await is_paused(conn, request.space, agent.id):
                raise _RefusedError("agent_paused")
        if agent.output_schema not in catalog.outputs:
            raise _RefusedError("unknown_output_model")
        try:
            price = catalog.prices.price(agent.model)
        except UnknownModelError:
            raise _RefusedError("unknown_model_price") from None
        try:
            config, prompt = await asyncio.to_thread(self._contexts.load, request.space, agent)
        except ConfigFileError as error:
            # The message names the file and the field, never a value from the file.
            log.warning("context_refused", run_id=str(call.run_id), problem=str(error))
            raise _RefusedError("config_error") from None
        try:
            memories, episodes = await self._recall(call, agent)
            lines = () if self._brain is None else await self._brain.given(agent)
            context = build_context(
                ContextRequest(
                    space=request.space,
                    agent_id=agent.id,
                    agent_version=agent.version,
                    system_prompt=prompt,
                    profile=config.profile,
                    profile_source=config.profile_source,
                    owner_data=agent.owner_data,
                    preferences=config.preferences,
                    preferences_source=config.preferences_source,
                    brain=lines,
                    memories=tuple(memories),
                    episodes=tuple(episodes),
                    task_brief=request.brief,
                    tools=catalog.tools.select(agent.tools),
                    budget=self._context_budget,
                )
            )
        except (ContextError, EmbeddingError, ValueError) as error:
            log.warning("context_refused", run_id=str(call.run_id), error_type=type(error).__name__)
            raise _RefusedError("context_error") from None
        plan = RunPlan(
            agent=agent,
            budget=request.budget.within(agent.budgets),
            prices=PriceTable(prices={agent.model: price}),
            settings=catalog.settings,
            context=context,
        )
        return plan, context

    async def _recall(
        self, call: BeginRun, agent: AgentInstance
    ) -> tuple[list[MemoryMatch], list[Episode]]:
        """Memory for the context. Untrusted memory is read only by a run that is tainted
        already: reading it would taint a clean run (PLAN G7). An agent that is shown only
        the owner's name reads none: memory holds what he told the system about himself."""
        if agent.owner_data is OwnerData.NAME:
            return [], []
        request = call.request
        tainted = request.tainted_brief
        async with self._engine.connect() as conn:
            reader = MemoryReader(
                request.space,
                items=SemanticMemoryStore(conn),
                episodes=EpisodicMemoryStore(conn),
                embedder=self._embedder,
            )
            memories = await reader.search(
                request.brief.objective[:MAX_QUERY_CHARS],
                limit=MEMORY_LIMIT,
                now=call.started_at,
                include_untrusted=tainted,
            )
            episodes = (
                []
                if request.brief.topic is None
                else await reader.recent_episodes(
                    request.brief.topic, limit=EPISODE_LIMIT, include_untrusted=tainted
                )
            )
        return memories, episodes

    async def _refuse(self, call: BeginRun, reason: str) -> None:
        """Record a run that could not begin as failed, with its reason."""
        request = call.request
        result = RunResult(
            status=RunStatus.FAILED,
            reason=reason,
            usage=RunUsage(),
            tainted=request.tainted_brief,
        )
        finished = (RunStatus.FAILED, call.started_at, result.model_dump(mode="json"))
        async with self._engine.begin() as conn:
            if await advance_run(
                conn,
                space=request.space,
                run_id=call.run_id,
                seq=1,
                tainted=request.tainted_brief,
                finished=finished,
            ):
                await append_event(
                    conn,
                    AuditEventDraft(
                        space=request.space,
                        event_type=AuditEventType.RESULT,
                        actor=RUNTIME_ACTOR,
                        task_id=request.task_id,
                        run_id=call.run_id,
                        payload={
                            "status": RunStatus.FAILED.value,
                            "reason": reason,
                            "tainted": request.tainted_brief,
                        },
                    ),
                )
                await set_task_status(conn, request.space, request.task_id, TaskStatus.FAILED)

    # Recording transitions

    @activity.defn(name=RECORD_TRANSITION)
    async def record_transition(self, record: RecordTransition) -> RecordAck:
        """Write one transition, once. The answer says whether the agent is paused now, so
        the workflow can stop before it carries out the transition's command."""
        self._own(record.space)
        for draft in record.audit:
            if (draft.space, draft.task_id, draft.run_id) != (
                record.space,
                record.task_id,
                record.run_id,
            ):
                raise _fatal("foreign_audit_event")
        result = record.result
        finished = (
            None if result is None else (result.status, record.at, result.model_dump(mode="json"))
        )
        try:
            async with self._engine.begin() as conn:
                if not await advance_run(
                    conn,
                    space=record.space,
                    run_id=record.run_id,
                    seq=record.seq,
                    tainted=record.tainted,
                    finished=finished,
                ):
                    return await self._ack(conn, record)
                for draft in record.audit:
                    await append_event(conn, draft)
                if result is None:
                    waiting = record.waiting_approval
                    status = TaskStatus.WAITING_APPROVAL if waiting else TaskStatus.RUNNING
                    await set_task_status(conn, record.space, record.task_id, status)
                    return await self._ack(conn, record)
                final = TASK_STATUS_OF[result.status]
                await set_task_status(conn, record.space, record.task_id, final)
                await self._remember(conn, record, result)
                return RecordAck()
        except RunRecordError:
            # A transition out of order, or for a run that is not there: a retry cannot help.
            raise _fatal("record_out_of_order") from None

    @staticmethod
    async def _ack(conn: AsyncConnection, record: RecordTransition) -> RecordAck:
        if record.result is not None:
            return RecordAck()
        return RecordAck(paused=await is_paused(conn, record.space, record.agent_id))

    async def _remember(
        self, conn: AsyncConnection, record: RecordTransition, result: RunResult
    ) -> None:
        """Write the episode of a finished run. What a tainted run leaves is untrusted, and
        the writer and the database both check that (docs/MEMORY.md)."""
        writer = MemoryWriter(
            record.space,
            items=SemanticMemoryStore(conn),
            episodes=EpisodicMemoryStore(conn),
            embedder=self._embedder,
        )
        await writer.write_episode(
            EpisodeDraft(
                id=uuid5(record.run_id, "episode"),
                space=record.space,
                run_id=record.run_id,
                topic=record.topic,
                summary=episode_summary(record.objective, result),
                trust=Trust.UNTRUSTED if result.tainted else Trust.TRUSTED,
            ),
            tainted=result.tainted,
        )

    # Model calls

    @activity.defn(name=CALL_LLM)
    async def call_llm(self, call: LLMCall) -> LLMResponse:
        self._own(call.space)
        started = time.monotonic()
        try:
            response = await self._llm.complete(call.request)
        except LLMError as error:
            # Only the kind crosses into the workflow's history, never the provider's text.
            raise ApplicationError(
                error.kind, type=error.kind, non_retryable=not error.retryable
            ) from None
        latency_ms = int((time.monotonic() - started) * 1000)
        try:
            cost = self._catalog.prices.price(call.request.model).cost(response.usage)
        except UnknownModelError:
            raise _fatal("unknown_model_price") from None
        step = Step(
            id=uuid5(call.run_id, f"step:{call.step_no}"),
            space=call.space,
            run_id=call.run_id,
            step_no=call.step_no,
            kind=StepKind.LLM,
            name=call.purpose.value,
            model=response.model,
            prompt_version=call.agent_version,
            input={
                "request_sha256": call.request.sha256(),
                "messages": len(call.request.messages),
                "tools": len(call.request.tools),
                "max_output_tokens": call.request.max_output_tokens,
            },
            output={
                "response_sha256": _sha256(canonical_json(response.model_dump(mode="json"))),
                "stop_reason": response.stop_reason.value,
                "tool_calls": [{"call_id": u.id, "tool": u.name} for u in response.tool_uses],
                "cache_read_tokens": response.usage.cache_read_tokens,
                "cache_write_tokens": response.usage.cache_write_tokens,
            },
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            cost_usd=cost.quantize(_MICRO),
            latency_ms=latency_ms,
            created_at=_now(),
        )
        async with self._engine.begin() as conn:
            await record_step(conn, step)
        return response

    # Tool calls

    @activity.defn(name=CALL_TOOL)
    async def call_tool(self, call: ToolCall) -> ToolReturned:
        command = call.command
        self._own(command.space)
        definition = self._catalog.tools.get(command.tool)
        arguments_sha = _sha256(canonical_json(command.arguments))
        async with self._engine.begin() as conn:
            refusal = await self._recheck(conn, call, definition)
            if refusal is not None or definition is None:
                return ToolReturned(
                    call_id=command.call_id,
                    output="the call was refused when it was about to run",
                    is_error=True,
                    error_type="policy_denied",
                )
            claim = await claim_effect(
                conn,
                space=command.space,
                key=command.idempotency_key,
                run_id=command.run_id,
                step_no=command.step_no,
                tool=command.tool,
                arguments_sha256=arguments_hash(canonical_json(command.arguments)),
            )
        if claim.state is EffectState.FINISHED and claim.stored is not None:
            return _returned(command, claim.stored)
        started = time.monotonic()
        if claim.state is EffectState.STARTED and not definition.idempotent:
            # The earlier attempt may have run the tool. It is not run a second time.
            stored = StoredOutput(OUTCOME_UNKNOWN, True, "outcome_unknown", False, None, None)
        else:
            try:
                output = await self._tools.execute(command)
            except ToolUnavailableError:
                raise ApplicationError("unavailable", type="unavailable") from None
            # Only what the model may see travels on. The size and hash of the whole stay.
            stored = StoredOutput(
                output=output.text[: definition.max_output_chars],
                is_error=output.is_error,
                error_type=output.error_type,
                untrusted=output.untrusted,
                full_chars=len(output.text),
                full_sha256=_sha256(output.text),
            )
        outcome = (stored.error_type or "tool_error") if stored.is_error else "ok"
        step = Step(
            id=uuid5(command.run_id, f"step:{command.step_no}"),
            space=command.space,
            run_id=command.run_id,
            step_no=command.step_no,
            kind=StepKind.TOOL,
            name=command.tool,
            input={
                "call_id": command.call_id,
                "arguments_sha256": arguments_sha,
                "approved": command.approved,
            },
            output={
                "outcome": outcome,
                "output_sha256": stored.full_sha256 or _sha256(stored.output),
                "output_chars": len(stored.output)
                if stored.full_chars is None
                else stored.full_chars,
            },
            latency_ms=int((time.monotonic() - started) * 1000),
            created_at=_now(),
        )
        async with self._engine.begin() as conn:
            await finish_effect(
                conn, space=command.space, key=command.idempotency_key, result=stored
            )
            await record_step(conn, step)
        return _returned(command, stored)

    async def _recheck(
        self, conn: AsyncConnection, call: ToolCall, definition: ToolDefinition | None
    ) -> PolicyDecision | None:
        """Decide the call again, here, where it is about to run (PLAN M4). The command has
        crossed the workflow's history by now, and whether the run is tainted is read from
        the database. Returns the refusal, or None if the call may run."""
        command = call.command
        agent = self._catalog.agents.get(call.agent_id)
        tainted = await run_is_tainted(conn, command.space, command.run_id)
        if agent is None:
            decision = PolicyDecision(
                decision=Decision.DENY, rule="agent.unknown", reason="no such agent runs here"
            )
        elif await is_paused(conn, command.space, agent.id):
            # The workflow stops a paused run at its next step. A call that was already on
            # its way, for example waiting for a worker to come back, is stopped here.
            decision = PolicyDecision(
                decision=Decision.DENY, rule="agent.paused", reason="the owner paused the agent"
            )
        else:
            decision = decide(
                PolicyRequest(
                    space=command.space,
                    agent=agent,
                    registry=self._catalog.tools,
                    tool=command.tool,
                    arguments=command.arguments,
                    tainted=tainted,
                )
            )
        if decision.decision is Decision.ALLOW:
            return None
        if decision.decision is Decision.REQUIRE_APPROVAL and definition is not None:
            if await self._approved(conn, call):
                return None
            decision = PolicyDecision(
                decision=Decision.DENY,
                rule="approval.missing",
                reason="the owner has not approved exactly this call",
            )
        await append_event(
            conn,
            AuditEventDraft(
                space=command.space,
                event_type=AuditEventType.POLICY_DECISION,
                actor=POLICY_ACTOR,
                task_id=None,
                run_id=command.run_id,
                payload={
                    "stage": "activity",
                    "call_id": command.call_id,
                    "tool": command.tool,
                    "decision": decision.decision.value,
                    "rule": decision.rule,
                    "reason": decision.reason,
                    "tainted": tainted,
                    "arguments_sha256": _sha256(canonical_json(command.arguments)),
                },
            ),
        )
        log.warning("tool_refused_in_activity", run_id=str(command.run_id), rule=decision.rule)
        return decision

    async def _approved(self, conn: AsyncConnection, call: ToolCall) -> bool:
        """True only if the approval row says the owner approved this very call. The row can
        be set to approved by the gateway's role alone (docs/DATABASE.md)."""
        command = call.command
        if not command.approved or call.approval_id is None:
            return False
        record = await get_approval(conn, command.space, call.approval_id)
        if record is None or record.approval.status is not ApprovalStatus.APPROVED:
            return False
        shown = record.approval.payload.get("arguments")
        return (
            record.approval.run_id == command.run_id
            and record.call_id == command.call_id
            and record.tool == command.tool
            and isinstance(shown, dict)
            and canonical_json(shown) == canonical_json(command.arguments)
        )

    # Approvals

    @activity.defn(name=OPEN_APPROVAL)
    async def open_approval(self, call: OpenApproval) -> None:
        request = call.request
        self._own(request.space)
        approval = Approval(
            id=call.approval_id,
            space=request.space,
            task_id=request.task_id,
            run_id=request.run_id,
            payload=request.payload,
            requested_at=call.requested_at,
            expires_at=call.requested_at + APPROVAL_TTL,
        )
        async with self._engine.begin() as conn:
            await open_approval(conn, approval, call_id=request.call_id, tool=request.tool)
        try:
            await self._channel.announce(approval)
        except Exception as error:
            # The approval is stored and can be decided through the gateway whatever the
            # channel does. A channel that is down must not stop the run from waiting.
            log.warning("approval_announcement_failed", error_type=type(error).__name__)

    @activity.defn(name=EXPIRE_APPROVAL)
    async def expire_approval(self, call: ExpireApproval) -> ApprovalStatus:
        self._own(call.space)
        async with self._engine.begin() as conn:
            return await expire_approval(conn, call.approval_id)


def _returned(command: CallTool, stored: StoredOutput) -> ToolReturned:
    return ToolReturned(
        call_id=command.call_id,
        output=stored.output,
        is_error=stored.is_error,
        error_type=stored.error_type,
        untrusted=stored.untrusted,
        full_chars=stored.full_chars,
        full_sha256=stored.full_sha256,
    )


def _now() -> datetime:
    return datetime.now(UTC)


@activity.defn(name="af.ping")
async def ping() -> str:
    """Liveness probe for the task queue. Has no side effects."""
    return "pong"
