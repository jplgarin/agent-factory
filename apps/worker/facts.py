"""The activities that make a fact (docs/FACTS.md).

`begin` takes one time of the day and says what to write about. `look_up` asks the web
about one fact and records it as a run of its own, so its price is on the owner's bill
like any other. `finish` writes down what came of it. Between them the workflow runs two
agents that hold no tool, and code decides.
"""

import asyncio
import hashlib
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

import structlog
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.facts import OFF, Facts
from apps.shared.messaging import ZONE
from apps.shared.space_config import ConfigFileError
from apps.worker.facts_messages import (
    FACT_BEGIN,
    FACT_FINISH,
    FACT_LOOK_UP,
    FACT_SPACES,
    FACTS_ACTOR,
    FACTS_LIST,
    MAX_EXTRA_A_DAY,
    MAX_LOOKED_UP_A_DAY,
    SEARCH_AGENT,
    FactBegun,
    FactLine,
    FactsListed,
    FinishFact,
    ListFacts,
    LookedUp,
    LookUp,
    MakeFact,
    Start,
    TurnedDown,
)
from core.audit.chain import AuditEventDraft, AuditEventType, canonical_json
from core.domain.agent import instance_id
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.step import Step, StepKind
from core.domain.task import Run, RunStatus, Task, TaskOrigin, TaskStatus
from core.facts.checking import numbered
from core.facts.models import MAX_PAST
from core.facts.search import FactSearch, Found
from core.llm.provider import LLMError
from core.runtime.budget import RunUsage
from core.runtime.state import RunResult
from db.audit import append_event
from db.facts import (
    FIRST_EXTRA,
    Rejected,
    begin_fact,
    extras_of,
    finish_fact,
    looked_up_since,
    past_claims,
    recent_facts,
)
from db.pauses import is_paused
from db.runs import advance_run, begin_run, record_step, set_task_status

log = structlog.get_logger(__name__)

DAY = timedelta(days=1)
# What one search is recorded as allowed to spend. The provider holds it to its number of
# searches and of output tokens (integrations/llm/anthropic/web_search.py); how much the
# results bring in cannot be capped from here, so this describes and does not enforce.
SEARCH_BUDGET = Budget(max_steps=1, max_tokens=200_000, max_cost_usd=Decimal("0.10"), timeout_s=120)
# How long a look at the web may take, with every call it makes.
LOOK_UP_LIMIT_S = 100.0
SEARCH_VERSION = "3.0.0"
_MICRO = Decimal("0.000001")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def topic_of(topics: tuple[str, ...], day: date, nth: int, a_day: int) -> str:
    """The subject of the `nth` fact of a day, taken in turn: every subject comes round
    before any comes back."""
    return topics[(day.toordinal() * a_day + nth) % len(topics)]


class FactActivities:
    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        facts: Callable[[], Facts],
        search: FactSearch | None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.space = space
        self.engine = engine
        self.search = search
        self._facts = facts
        self._now = now

    def all(self) -> list[Callable[..., object]]:
        return [self.begin, self.look_up, self.finish, self.listed]

    def _own(self, space: Space) -> None:
        if space is not self.space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    def _settings(self) -> Facts:
        """What the owner decided, read every time, so that switching it off or leaving
        shadow mode needs no restart. Only the hours are what a schedule is made of."""
        if self.space not in FACT_SPACES:
            return OFF
        try:
            return self._facts()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("facts_unreadable", space=self.space.value, problem=str(error))
            return OFF

    @activity.defn(name=FACT_BEGIN)
    async def begin(self, request: MakeFact) -> FactBegun:
        self._own(request.space)
        settings = self._settings()
        if not settings.enabled:
            return FactBegun(start=Start.OFF)
        if self.search is None:
            return FactBegun(start=Start.NO_MODEL)
        day = self._now().astimezone(ZoneInfo(ZONE)).date()
        fact_id = uuid4()
        async with self.engine.begin() as conn:
            slot = request.slot
            nth = slot
            if slot is None or nth is None:
                extras = await extras_of(conn, self.space, day)
                if extras >= MAX_EXTRA_A_DAY:
                    return FactBegun(start=Start.DAY_LIMIT)
                slot, nth = FIRST_EXTRA + extras, len(settings.at) + extras
            topic = topic_of(settings.topics, day, nth, len(settings.at))
            if not await begin_fact(
                conn, self.space, fact_id=fact_id, day=day, slot=slot, topic=topic
            ):
                return FactBegun(start=Start.TAKEN)
            past = await past_claims(conn, self.space, MAX_PAST)
        return FactBegun(
            start=Start.OK,
            fact_id=fact_id,
            day=day,
            slot=slot,
            topic=topic,
            shadow=settings.shadow,
            past=tuple(past),
        )

    @activity.defn(name=FACT_LOOK_UP)
    async def look_up(self, request: LookUp) -> LookedUp:
        """Ask the web about one fact, once. A search is paid for each time it is made,
        so whether to make another is decided by the workflow, which counts."""
        self._own(request.space)
        if self.search is None:
            return LookedUp(problem="no_model")
        agent_id = instance_id(SEARCH_AGENT, self.space)
        started_at = self._now()
        run_id = uuid5(request.task_id, "search")
        async with self.engine.begin() as conn:
            if await is_paused(conn, self.space, agent_id):
                return LookedUp(problem="agent_paused")
            looked_up = await looked_up_since(conn, self.space, agent_id, started_at - DAY)
            if looked_up >= MAX_LOOKED_UP_A_DAY:
                return LookedUp(problem="day_limit")
            await self._open_run(conn, request, agent_id, run_id, started_at)
        clock = time.monotonic()
        try:
            async with asyncio.timeout(LOOK_UP_LIMIT_S):
                found = await self.search.look_up(request.statements)
        except TimeoutError:
            # Perhaps paid for, so it is not made again.
            await self._close_run(request.task_id, run_id, agent_id, None, "search_cut_off")
            return LookedUp(problem="search_cut_off")
        except LLMError as error:
            await self._close_run(request.task_id, run_id, agent_id, None, f"llm_{error.kind}")
            return LookedUp(problem=f"llm_{error.kind}", worth_another_try=error.retryable)
        latency_ms = int((time.monotonic() - clock) * 1000)
        async with self.engine.begin() as conn:
            await record_step(conn, self._step(request, run_id, found, latency_ms))
        await self._close_run(request.task_id, run_id, agent_id, found, None)
        # Counts and one word. Nothing of the claim or of a page.
        log.info(
            "fact_looked_up",
            space=self.space.value,
            searches=found.searches,
            results=found.results,
            pages=found.pages,
            passages=len(found.passages),
            problem=found.problem,
            stopped=found.stopped,
        )
        if not found.passages and found.problem is not None:
            return LookedUp(problem=f"search_{found.problem}")
        return LookedUp(passages=found.passages)

    async def _open_run(
        self,
        conn: AsyncConnection,
        request: LookUp,
        agent_id: str,
        run_id: UUID,
        started_at: datetime,
    ) -> None:
        """The search as a run: the sentences it was given, and that it reads what anybody
        may have written, which taints it from its start."""
        task = Task(
            id=request.task_id,
            space=self.space,
            origin=TaskOrigin.SCHEDULE,
            requested_by=FACTS_ACTOR,
            agent_id=agent_id,
            input={
                "objective": "Look up one fact on the web.",
                "context": numbered(request.statements),
            },
            budget=SEARCH_BUDGET,
            created_at=started_at,
        )
        run = Run(
            id=run_id,
            space=self.space,
            task_id=request.task_id,
            agent_id=agent_id,
            started_at=started_at,
            tainted=True,
        )
        await begin_run(conn, task, run)
        await self._audit(
            conn,
            AuditEventType.TASK_CREATED,
            FACTS_ACTOR,
            request.task_id,
            None,
            {
                "agent_id": agent_id,
                "origin": TaskOrigin.SCHEDULE.value,
                "statements_sha256": _sha256(numbered(request.statements)),
            },
        )

    async def _audit(
        self,
        conn: AsyncConnection,
        event_type: AuditEventType,
        actor: str,
        task_id: UUID,
        run_id: UUID | None,
        payload: dict[str, JsonValue],
    ) -> None:
        await append_event(
            conn,
            AuditEventDraft(
                space=self.space,
                event_type=event_type,
                actor=actor,
                task_id=task_id,
                run_id=run_id,
                payload=payload,
            ),
        )

    def _step(self, request: LookUp, run_id: UUID, found: Found, latency_ms: int) -> Step:
        return Step(
            id=uuid5(run_id, "step:0"),
            space=self.space,
            run_id=run_id,
            step_no=0,
            kind=StepKind.LLM,
            name="web_search",
            model=found.model,
            prompt_version=SEARCH_VERSION,
            input={"statements_sha256": _sha256(numbered(request.statements))},
            output={
                "searches": found.searches,
                "results": found.results,
                "pages": found.pages,
                "passages": len(found.passages),
                "problem": found.problem,
                "stopped": found.stopped,
                "passages_sha256": _sha256(
                    canonical_json(
                        {"passages": [p.model_dump(mode="json") for p in found.passages]}
                    )
                ),
            },
            input_tokens=found.usage.prompt_tokens,
            output_tokens=found.usage.output_tokens,
            cost_usd=found.cost_usd.quantize(_MICRO),
            latency_ms=latency_ms,
            created_at=self._now(),
        )

    async def _close_run(
        self,
        task_id: UUID,
        run_id: UUID,
        agent_id: str,
        found: Found | None,
        reason: str | None,
    ) -> None:
        """End the search's run, done or failed. `found` is None for one that failed, which
        the provider does not charge for."""
        status = RunStatus.FAILED if found is None else RunStatus.DONE
        usage = RunUsage()
        output: dict[str, JsonValue] | None = None
        if found is not None:
            usage = usage.with_llm_call(found.usage, found.cost_usd)
            output = {"passages": len(found.passages), "searches": found.searches}
        result = RunResult(status=status, output=output, reason=reason, usage=usage, tainted=True)
        async with self.engine.begin() as conn:
            if not await advance_run(
                conn,
                space=self.space,
                run_id=run_id,
                seq=1,
                tainted=True,
                finished=(status, self._now(), result.model_dump(mode="json")),
            ):
                return
            if found is not None:
                await self._audit(
                    conn,
                    AuditEventType.LLM_CALL,
                    agent_id,
                    task_id,
                    run_id,
                    {
                        "step_no": 0,
                        "outcome": "replied",
                        "purpose": "web_search",
                        "model": found.model,
                        "searches": found.searches,
                        "input_tokens": found.usage.prompt_tokens,
                        "output_tokens": found.usage.output_tokens,
                        "cost_usd": str(found.cost_usd),
                    },
                )
            await self._audit(
                conn,
                AuditEventType.RESULT,
                agent_id,
                task_id,
                run_id,
                {"status": status.value, "reason": reason, "tainted": True},
            )
            final = TaskStatus.FAILED if found is None else TaskStatus.SUCCEEDED
            await set_task_status(conn, self.space, task_id, final)

    @activity.defn(name=FACT_FINISH)
    async def finish(self, request: FinishFact) -> bool:
        self._own(request.space)
        async with self.engine.begin() as conn:
            closed = await finish_fact(
                conn,
                self.space,
                request.fact_id,
                claim=request.claim,
                reason=request.reason,
                statements=request.statements,
                sources=request.sources,
                rejected=[
                    Rejected(
                        claim=one.claim,
                        why=one.why,
                        found=one.found,
                        stated_by=one.stated_by,
                        against=one.against,
                    )
                    for one in request.rejected
                ],
                now=self._now(),
            )
        log.info(
            "fact_finished",
            space=self.space.value,
            checked=request.claim is not None,
            reason=request.reason,
            told=sum(one.why is None for one in request.statements),
            left_out=sum(one.why is not None for one in request.statements),
            sources=len(request.sources),
            rejected=len(request.rejected),
        )
        return closed

    @activity.defn(name=FACTS_LIST)
    async def listed(self, request: ListFacts) -> FactsListed:
        self._own(request.space)
        settings = self._settings()
        async with self.engine.connect() as conn:
            found = await recent_facts(conn, self.space, request.limit)
        return FactsListed(
            space=self.space,
            configured=settings.enabled,
            shadow=settings.shadow,
            at=tuple(at.strftime("%H:%M") for at in settings.at) if settings.enabled else (),
            lines=tuple(
                FactLine(
                    day=one.day,
                    slot=one.slot,
                    topic=one.topic,
                    outcome=one.outcome,
                    reason=one.reason,
                    claim=one.claim,
                    statements=one.statements,
                    sources=one.sources,
                    rejected=tuple(
                        TurnedDown(
                            claim=r.claim,
                            why=r.why,
                            found=r.found,
                            stated_by=r.stated_by,
                            against=r.against,
                        )
                        for r in one.rejected
                    ),
                    created_at=one.created_at,
                )
                for one in found
            ),
        )
