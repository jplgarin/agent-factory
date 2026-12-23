"""The workflow that tells the news (docs/NEWS.md).

The owner's feeds are read by code. One agent is shown the headlines and says which of
them report the same event, in numbers. Code makes stories of that, chooses the ones most
outlets report, and tells them in the words of the outlet the owner put first.

If the agent gives no answer the news is told all the same, every item alone: who reports
a story is then known less well, and the record says that nothing was grouped.
"""

from datetime import date, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ChildWorkflowError

from apps.worker.messages import WORKFLOW, RunRequest
from apps.worker.messaging_messages import SEND_NEWS, BriefSent, SendNews
from apps.worker.news_messages import (
    GROUPER_AGENT,
    NEWS_ACTOR,
    NEWS_BEGIN,
    NEWS_FEEDS,
    NEWS_FEEDS_WORKFLOW,
    NEWS_FINISH,
    NEWS_GATHER,
    NEWS_LIST,
    NEWS_LIST_WORKFLOW,
    NEWS_WORKFLOW,
    FeedsRead,
    FinishNews,
    Gather,
    Gathered,
    ListNews,
    MakeNews,
    NewsBegun,
    NewsListed,
    NewsMade,
    ReadFeeds,
    Start,
)
from core.domain.agent import instance_id
from core.domain.space import Space
from core.domain.task import TaskOrigin
from core.news.models import GROUP_BUDGET, FeedState, Grouping, Item, Story
from core.news.stories import chosen, grouping_brief, message_of, read_grouping, stories_of
from core.runtime.state import RunResult

BEGIN_TIMEOUT = timedelta(seconds=30)
# The activity gives the feeds a minute between them (apps/worker/news.py).
GATHER_TIMEOUT = timedelta(seconds=90)
SAY_TIMEOUT = timedelta(seconds=60)
LIST_TIMEOUT = timedelta(seconds=15)
ONCE = RetryPolicy(maximum_attempts=1)
# A write to our own database, repeated until it succeeds.
STORE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
)
# Why nothing was told.
NOT_GATHERED = "not_gathered"
NO_NEWS = "no_news"


@workflow.defn(name=NEWS_WORKFLOW)
class NewsWorkflow:
    @workflow.run
    async def run(self, request: MakeNews) -> NewsMade:
        begun = await workflow.execute_activity(
            NEWS_BEGIN,
            request,
            result_type=NewsBegun,
            start_to_close_timeout=BEGIN_TIMEOUT,
            retry_policy=ONCE,
        )
        if begun.start is not Start.OK or begun.brief_id is None or begun.day is None:
            return NewsMade(start=begun.start)
        space = request.space
        try:
            gathered = await workflow.execute_activity(
                NEWS_GATHER,
                Gather(space=space),
                result_type=Gathered,
                start_to_close_timeout=GATHER_TIMEOUT,
                retry_policy=ONCE,
            )
        except ActivityError:
            gathered = None
        grouping: Grouping | None = None
        stories: tuple[Story, ...] = ()
        feeds: tuple[FeedState, ...] = ()
        if gathered is not None:
            feeds = gathered.feeds
            grouping = await self._grouped(space, gathered.items)
            stories = chosen(
                stories_of(gathered.items, grouping, gathered.order),
                gathered.sections,
                gathered.per_section,
                gathered.order,
            )
        reason = None if stories else (NOT_GATHERED if gathered is None else NO_NEWS)
        await workflow.execute_activity(
            NEWS_FINISH,
            FinishNews(
                space=space,
                brief_id=begun.brief_id,
                stories=stories,
                reason=reason,
                feeds=feeds,
                grouped=grouping is not None,
            ),
            result_type=bool,
            start_to_close_timeout=BEGIN_TIMEOUT,
            retry_policy=STORE_RETRY,
        )
        if not stories:
            return NewsMade(start=Start.OK, reason=reason)
        said = await self._say(space, begun.day, begun.slot, stories, feeds, shadow=begun.shadow)
        return NewsMade(start=Start.OK, told=len(stories), said=said)

    async def _say(
        self,
        space: Space,
        day: date,
        slot: int,
        stories: tuple[Story, ...],
        feeds: tuple[FeedState, ...],
        *,
        shadow: bool,
    ) -> BriefSent:
        return await workflow.execute_activity(
            SEND_NEWS,
            SendNews(
                space=space,
                covers=day,
                slot=slot,
                news=message_of(day, stories, feeds),
                shadow=shadow,
            ),
            result_type=BriefSent,
            start_to_close_timeout=SAY_TIMEOUT,
            # Once, like a brief: whether a send happened is read from the record.
            retry_policy=ONCE,
        )

    async def _grouped(self, space: Space, items: tuple[Item, ...]) -> Grouping | None:
        """Which items are one story, as the grouper says. An ordinary run: its budget,
        its audit events and the owner's pause switch are those of any other."""
        if len(items) < 2:
            return Grouping()
        task_id = workflow.uuid4()
        run = RunRequest(
            space=space,
            task_id=task_id,
            agent_id=instance_id(GROUPER_AGENT, space),
            brief=grouping_brief(items),
            budget=GROUP_BUDGET,
            origin=TaskOrigin.SCHEDULE,
            requested_by=NEWS_ACTOR,
            # Headlines are somebody else's words, so the run is tainted from its start.
            tainted_brief=True,
        )
        try:
            result = await workflow.execute_child_workflow(
                WORKFLOW, run, id=str(task_id), result_type=RunResult
            )
        except ChildWorkflowError:
            return None
        return read_grouping(result)


@workflow.defn(name=NEWS_LIST_WORKFLOW)
class NewsListedWorkflow:
    @workflow.run
    async def run(self, request: ListNews) -> NewsListed:
        return await workflow.execute_activity(
            NEWS_LIST,
            request,
            result_type=NewsListed,
            start_to_close_timeout=LIST_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=NEWS_FEEDS_WORKFLOW)
class NewsFeedsReadWorkflow:
    @workflow.run
    async def run(self, request: ReadFeeds) -> FeedsRead:
        return await workflow.execute_activity(
            NEWS_FEEDS,
            request,
            result_type=FeedsRead,
            start_to_close_timeout=GATHER_TIMEOUT,
            retry_policy=ONCE,
        )
