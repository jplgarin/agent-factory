"""The activities that tell the news (docs/NEWS.md).

`begin` takes one time of the day. `gather` reads the owner's feeds and keeps what is new
and was not told before. `finish` writes down what came of it. Between them the workflow
runs one agent that holds no tool and answers with numbers, and code decides.

Reading a feed costs nothing and is no agent's doing: the addresses are the owner's, from
his file, and this code asks for those and for no other.
"""

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.messaging import ZONE
from apps.shared.news import OFF, News
from apps.shared.space_config import ConfigFileError
from apps.worker.news_messages import (
    MAX_EXTRA_A_DAY,
    NEWS_BEGIN,
    NEWS_FEEDS,
    NEWS_FINISH,
    NEWS_GATHER,
    NEWS_LIST,
    NEWS_SPACES,
    FeedsRead,
    FinishNews,
    Gather,
    Gathered,
    ListNews,
    MakeNews,
    NewsBegun,
    NewsListed,
    NewsRead,
    ReadFeeds,
    Start,
)
from core.domain.space import Space
from core.news.feeds import FeedReader, worth_another_try
from core.news.items import gathered, items_of
from core.news.models import MAX_AGE, FeedRef, FeedState, Item
from core.news.rss import NotAFeedError, parse
from db.news import (
    FIRST_EXTRA,
    begin_news,
    extras_of,
    finish_news,
    recent_news,
    told_since,
)

log = structlog.get_logger(__name__)

# How long all the feeds together may take, and how many are read at a time.
GATHER_LIMIT_S = 60.0
AT_A_TIME = 6
# How long a feed that failed is left alone before it is asked once more.
PAUSE_S = 3.0
# How far back what was told is remembered: longer than an item stays news.
REMEMBERED = MAX_AGE + timedelta(days=2)
TIMED_OUT = "timed_out"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class NewsActivities:
    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        news: Callable[[], News],
        feeds: FeedReader,
        now: Callable[[], datetime] = _utc_now,
        pause_s: float = PAUSE_S,
    ) -> None:
        self.space = space
        self.engine = engine
        self.feeds = feeds
        self._news = news
        self._now = now
        self._pause_s = pause_s

    def all(self) -> list[Callable[..., object]]:
        return [self.begin, self.gather, self.finish, self.listed, self.feeds_read]

    def _own(self, space: Space) -> None:
        if space is not self.space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    def _settings(self) -> News:
        """What the owner decided, read every time, so that switching it off, leaving
        shadow mode or changing an outlet needs no restart. Only the hours are what a
        schedule is made of."""
        if self.space not in NEWS_SPACES:
            return OFF
        try:
            return self._news()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("news_unreadable", space=self.space.value, problem=str(error))
            return OFF

    async def _read(self, feed: FeedRef, now: datetime) -> tuple[tuple[Item, ...], FeedState]:
        """One feed, asked for once more if it answered as a site does that is having a bad
        moment. Without that, a minute of trouble takes a section out of the day's news."""
        found, state = await self._read_once(feed, now)
        if not worth_another_try(state.problem):
            return found, state
        await asyncio.sleep(self._pause_s)
        return await self._read_once(feed, now)

    async def _read_once(self, feed: FeedRef, now: datetime) -> tuple[tuple[Item, ...], FeedState]:
        fetched = await self.feeds.read(feed.url)
        problem = fetched.problem
        if fetched.body is not None:
            try:
                return items_of(feed, parse(fetched.body), now)
            except NotAFeedError as error:
                problem = str(error)
        state = FeedState(outlet=feed.outlet, section=feed.section, url=feed.url, problem=problem)
        return (), state

    async def _read_all(
        self, feeds: Sequence[FeedRef], now: datetime
    ) -> tuple[list[tuple[Item, ...]], list[FeedState]]:
        """Every feed, a few at a time, in the owner's order. One that does not answer in
        time is given up and said to be so; the others are not kept waiting for it."""
        gate = asyncio.Semaphore(AT_A_TIME)

        async def one(feed: FeedRef) -> tuple[tuple[Item, ...], FeedState]:
            async with gate:
                return await self._read(feed, now)

        tasks = [asyncio.create_task(one(feed)) for feed in feeds]
        if tasks:
            _, late = await asyncio.wait(tasks, timeout=GATHER_LIMIT_S)
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)
        items: list[tuple[Item, ...]] = []
        states: list[FeedState] = []
        for feed, task in zip(feeds, tasks, strict=True):
            if task.cancelled() or task.exception() is not None:
                found: tuple[Item, ...] = ()
                state = FeedState(
                    outlet=feed.outlet, section=feed.section, url=feed.url, problem=TIMED_OUT
                )
            else:
                found, state = task.result()
            items.append(found)
            states.append(state)
        return items, states

    @activity.defn(name=NEWS_BEGIN)
    async def begin(self, request: MakeNews) -> NewsBegun:
        self._own(request.space)
        settings = self._settings()
        if not settings.enabled:
            return NewsBegun(start=Start.OFF)
        day = self._now().astimezone(ZoneInfo(ZONE)).date()
        brief_id = uuid4()
        async with self.engine.begin() as conn:
            slot = request.slot
            if slot is None:
                extras = await extras_of(conn, self.space, day)
                if extras >= MAX_EXTRA_A_DAY:
                    return NewsBegun(start=Start.DAY_LIMIT)
                slot = FIRST_EXTRA + extras
            if not await begin_news(conn, self.space, brief_id=brief_id, day=day, slot=slot):
                return NewsBegun(start=Start.TAKEN)
        return NewsBegun(
            start=Start.OK, brief_id=brief_id, day=day, slot=slot, shadow=settings.shadow
        )

    @activity.defn(name=NEWS_GATHER)
    async def gather(self, request: Gather) -> Gathered:
        self._own(request.space)
        settings = self._settings()
        if not settings.enabled:
            return Gathered()
        now = self._now()
        per_feed, states = await self._read_all(settings.feeds(), now)
        async with self.engine.connect() as conn:
            told = await told_since(conn, self.space, now - REMEMBERED)
        items = gathered(per_feed, told)
        # Counts. Not a headline and not an address.
        log.info(
            "news_gathered",
            space=self.space.value,
            feeds=len(states),
            silent=sum(state.problem is not None for state in states),
            items=len(items),
        )
        return Gathered(
            items=items,
            feeds=tuple(states),
            sections=settings.sections,
            per_section=settings.per_section,
            order=settings.order(),
        )

    @activity.defn(name=NEWS_FINISH)
    async def finish(self, request: FinishNews) -> bool:
        self._own(request.space)
        async with self.engine.begin() as conn:
            closed = await finish_news(
                conn,
                self.space,
                request.brief_id,
                stories=request.stories,
                reason=request.reason,
                feeds=request.feeds,
                grouped=request.grouped,
                now=self._now(),
            )
        log.info(
            "news_finished",
            space=self.space.value,
            stories=len(request.stories),
            reason=request.reason,
            grouped=request.grouped,
        )
        return closed

    @activity.defn(name=NEWS_LIST)
    async def listed(self, request: ListNews) -> NewsListed:
        self._own(request.space)
        settings = self._settings()
        async with self.engine.connect() as conn:
            found = await recent_news(conn, self.space, request.limit)
        return NewsListed(
            space=self.space,
            configured=settings.enabled,
            shadow=settings.shadow,
            at=tuple(at.strftime("%H:%M") for at in settings.at) if settings.enabled else (),
            lines=tuple(
                NewsRead(
                    day=one.day,
                    slot=one.slot,
                    outcome=one.outcome,
                    reason=one.reason,
                    stories=one.stories,
                    feeds=one.feeds,
                    grouped=one.grouped,
                    created_at=one.created_at,
                )
                for one in found
            ),
        )

    @activity.defn(name=NEWS_FEEDS)
    async def feeds_read(self, request: ReadFeeds) -> FeedsRead:
        """How each feed of the owner's file answers now. Nothing is told and nothing is
        written down: it is what he looks at after changing the file."""
        self._own(request.space)
        if self.space not in NEWS_SPACES:
            return FeedsRead(space=self.space, configured=False)
        try:
            settings = self._news()
        except ConfigFileError as error:
            log.error("news_unreadable", space=self.space.value, problem=str(error))
            return FeedsRead(space=self.space, configured=False)
        _, states = await self._read_all(settings.feeds(), self._now())
        return FeedsRead(space=self.space, configured=bool(states), feeds=tuple(states))
