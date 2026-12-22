"""The workflow that makes one fact and tells it (docs/FACTS.md).

A model proposes a few facts from what it knows, each a claim and the details that give it
depth. Each is looked up on the web until the claim of one is stated by three sources that
do not depend on each other, and that one is told, with those of its details that three
sources state too. If none is, nothing is told and the record says why: an hour without a
fact is worth more than a fact that is not one.

The order is what keeps the web out of the owner's telephone. The sentences are written
before anything is read, and the ones that are sent are word for word as proposed.
What a page says goes to the checker and nowhere else, and the checker answers with
numbers.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ChildWorkflowError

from apps.worker.facts_messages import (
    CHECKER_AGENT,
    FACT_BEGIN,
    FACT_FINISH,
    FACT_LOOK_UP,
    FACT_WORKFLOW,
    FACTS_ACTOR,
    FACTS_LIST,
    FACTS_LIST_WORKFLOW,
    WRITER_AGENT,
    FactBegun,
    FactMade,
    FactsListed,
    FinishFact,
    ListFacts,
    LookedUp,
    LookUp,
    MakeFact,
    Start,
    TurnedDown,
)
from apps.worker.messages import WORKFLOW, RunRequest
from apps.worker.messaging_messages import SEND_FACT, BriefSent, SendFact
from core.domain.agent import instance_id
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.task import TaskOrigin
from core.facts.checking import (
    Why,
    checking_brief,
    fit,
    read_proposal,
    read_verdict,
    settle,
    writing_brief,
)
from core.facts.models import CHECK_BUDGET, NEEDED_SOURCES, WRITE_BUDGET, Candidate, Judged, Source
from core.facts.sources import independent, sources_of
from core.messaging.models import MAX_SITES, Fact
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult

BEGIN_TIMEOUT = timedelta(seconds=30)
# The activity gives up before this does (apps/worker/facts.py). It is under the two
# minutes after which a run with no workflow of its own, which a search is, is taken for
# lost (apps/worker/lost_runs.py).
LOOK_UP_TIMEOUT = timedelta(seconds=110)
SAY_TIMEOUT = timedelta(seconds=60)
LIST_TIMEOUT = timedelta(seconds=15)
# How long to wait before a search that failed for the provider's own reasons is made
# once more. A search that failed is not paid for.
BEFORE_ANOTHER_TRY = timedelta(seconds=30)
ONCE = RetryPolicy(maximum_attempts=1)
# A write to our own database, repeated until it succeeds.
STORE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
)
# No claim came back to be looked up.
NO_PROPOSAL = "no_proposal"
NONE_CHECKED = "none_checked"


@workflow.defn(name=FACT_WORKFLOW)
class FactWorkflow:
    @workflow.run
    async def run(self, request: MakeFact) -> FactMade:
        begun = await workflow.execute_activity(
            FACT_BEGIN,
            request,
            result_type=FactBegun,
            start_to_close_timeout=BEGIN_TIMEOUT,
            retry_policy=ONCE,
        )
        if begun.start is not Start.OK or begun.fact_id is None or begun.day is None:
            return FactMade(start=begun.start)
        space = request.space
        candidates = read_proposal(
            await self._ask(
                space,
                WRITER_AGENT,
                writing_brief(begun.topic, begun.past),
                WRITE_BUDGET,
                tainted=False,
            )
        )
        rejected: list[TurnedDown] = []
        told: tuple[tuple[Judged, ...], tuple[Source, ...]] | None = None
        for candidate in candidates:
            seen = (*begun.past, *(one.claim for one in rejected))
            checked = await self._check(space, candidate, seen)
            if isinstance(checked, TurnedDown):
                rejected.append(checked)
                continue
            told = checked
            break
        reason = None if told else (NONE_CHECKED if candidates else NO_PROPOSAL)
        await workflow.execute_activity(
            FACT_FINISH,
            FinishFact(
                space=space,
                fact_id=begun.fact_id,
                claim=told[0][0].text if told else None,
                reason=reason,
                statements=told[0] if told else (),
                sources=told[1] if told else (),
                rejected=tuple(rejected),
            ),
            result_type=bool,
            start_to_close_timeout=BEGIN_TIMEOUT,
            retry_policy=STORE_RETRY,
        )
        if told is None:
            return FactMade(start=Start.OK, reason=reason)
        stand = [one for one in told[0] if one.why is None]
        sites = tuple(dict.fromkeys(site for one in stand for site in one.stated_by))
        said = await workflow.execute_activity(
            SEND_FACT,
            SendFact(
                space=space,
                covers=begun.day,
                slot=begun.slot,
                fact=Fact(
                    topic=begun.topic,
                    claim=stand[0].text,
                    details=tuple(one.text for one in stand[1:]),
                    sites=sites[:MAX_SITES],
                    sites_left_out=len(sites[MAX_SITES:]),
                ),
                shadow=begun.shadow,
            ),
            result_type=BriefSent,
            start_to_close_timeout=SAY_TIMEOUT,
            # Once, like a brief: whether a send happened is read from the record.
            retry_policy=ONCE,
        )
        return FactMade(start=Start.OK, claim=stand[0].text, said=said)

    async def _check(
        self, space: Space, candidate: Candidate, seen: tuple[str, ...]
    ) -> tuple[tuple[Judged, ...], tuple[Source, ...]] | TurnedDown:
        """What came of each sentence of a fact and what was found about it, or why it may
        not be told. It may be told if its claim may: the details are left out one by one."""
        claim = candidate.claim
        statements = fit(candidate, seen)
        if isinstance(statements, Why):
            return TurnedDown(claim=claim, why=statements.value)
        found = await self._look_up(space, statements)
        if found.problem is not None:
            return TurnedDown(claim=claim, why=found.problem)
        sources = sources_of(found.passages)
        if len(independent(sources)) < NEEDED_SOURCES:
            # Too few whatever the checker would say, so it is not asked.
            return TurnedDown(claim=claim, why=Why.TOO_FEW_SOURCES.value, found=sources)
        verdict = read_verdict(
            await self._ask(
                space,
                CHECKER_AGENT,
                checking_brief(statements, sources),
                CHECK_BUDGET,
                tainted=True,
            )
        )
        judged = settle(statements, sources, verdict)
        first = judged[0]
        if first.why is None:
            return judged, sources
        return TurnedDown(
            claim=claim,
            why=first.why,
            found=sources,
            stated_by=first.stated_by,
            against=first.against,
        )

    async def _look_up(self, space: Space, statements: tuple[str, ...]) -> LookedUp:
        found = LookedUp(problem="not_looked_up")
        for attempt in range(2):
            if attempt:
                await workflow.sleep(BEFORE_ANOTHER_TRY)
            try:
                found = await workflow.execute_activity(
                    FACT_LOOK_UP,
                    LookUp(space=space, task_id=workflow.uuid4(), statements=statements),
                    result_type=LookedUp,
                    start_to_close_timeout=LOOK_UP_TIMEOUT,
                    retry_policy=ONCE,
                )
            except ActivityError:
                # Cut off, and perhaps paid for. It is not made again.
                return LookedUp(problem="search_cut_off")
            if not found.worth_another_try:
                break
        return found

    async def _ask(
        self, space: Space, agent: str, brief: TaskBrief, budget: Budget, *, tainted: bool
    ) -> RunResult | None:
        """Run one of the two agents. An ordinary run: its budget, its audit events and
        the owner's pause switch are those of any other."""
        task_id = workflow.uuid4()
        run = RunRequest(
            space=space,
            task_id=task_id,
            agent_id=instance_id(agent, space),
            brief=brief,
            budget=budget,
            origin=TaskOrigin.SCHEDULE,
            requested_by=FACTS_ACTOR,
            tainted_brief=tainted,
        )
        try:
            return await workflow.execute_child_workflow(
                WORKFLOW, run, id=str(task_id), result_type=RunResult
            )
        except ChildWorkflowError:
            return None


@workflow.defn(name=FACTS_LIST_WORKFLOW)
class FactsListedWorkflow:
    @workflow.run
    async def run(self, request: ListFacts) -> FactsListed:
        return await workflow.execute_activity(
            FACTS_LIST,
            request,
            result_type=FactsListed,
            start_to_close_timeout=LIST_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
