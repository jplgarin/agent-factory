"""The activities that tell how the markets closed (docs/MARKETS.md).

`begin` takes one time of the day. `read` asks every source once, or twice if it was
having a bad moment, and settles what is told by the rules of `core/markets/figures.py`.
`finish` writes down what came of it. There is no agent and no model in any of it.

Reading and settling are one activity on purpose. What one of them returned to the other
would be kept in the history of the workflow, and the figures of FRED, which the closes of
the American and Japanese indices are compared with, may be read and may not be kept.
"""

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.markets import OFF, Markets
from apps.shared.messaging import ZONE
from apps.shared.space_config import ConfigFileError
from apps.worker.markets_messages import (
    MARKETS_BEGIN,
    MARKETS_FINISH,
    MARKETS_LIST,
    MARKETS_READ,
    MARKETS_SPACES,
    MAX_EXTRA_A_DAY,
    FinishMarkets,
    ListMarkets,
    MarketsBegun,
    MarketsListed,
    MarketsRead,
    ReadMarkets,
    Start,
    TellMarkets,
)
from core.domain.space import Space
from core.markets.figures import docs_for, reading_of, today_of
from core.markets.models import Doc, Reading
from core.markets.sources import MarketReader
from core.news.feeds import Fetched, worth_another_try
from db.markets import FIRST_EXTRA, begin_markets, extras_of, finish_markets, recent_markets

log = structlog.get_logger(__name__)

# How long all the sources together may take, and how many are asked at a time.
READ_LIMIT_S = 70.0
AT_A_TIME = 6
# How long a source that failed is left alone before it is asked once more.
PAUSE_S = 3.0
TIMED_OUT = "timed_out"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class MarketsActivities:
    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        markets: Callable[[], Markets],
        reader: MarketReader,
        now: Callable[[], datetime] = _utc_now,
        pause_s: float = PAUSE_S,
    ) -> None:
        self.space = space
        self.engine = engine
        self.reader = reader
        self._markets = markets
        self._now = now
        self._pause_s = pause_s

    def all(self) -> list[Callable[..., object]]:
        return [self.begin, self.read, self.finish, self.listed]

    def _own(self, space: Space) -> None:
        if space is not self.space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    def _settings(self) -> Markets:
        """What the owner decided, read every time, so that switching it off, leaving
        shadow mode or taking a market out needs no restart. Only the hour is what a
        schedule is made of."""
        if self.space not in MARKETS_SPACES:
            return OFF
        try:
            return self._markets()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("markets_unreadable", space=self.space.value, problem=str(error))
            return OFF

    async def _fetch(self, doc: Doc) -> Fetched:
        fetched = await self.reader.read(doc)
        if not worth_another_try(fetched.problem):
            return fetched
        await asyncio.sleep(self._pause_s)
        return await self.reader.read(doc)

    async def _fetch_all(self, docs: Sequence[Doc]) -> dict[Doc, Fetched]:
        """Every document, a few at a time. One that does not come in time is given up, and
        the others are not kept waiting for it."""
        gate = asyncio.Semaphore(AT_A_TIME)

        async def one(doc: Doc) -> Fetched:
            async with gate:
                return await self._fetch(doc)

        tasks = {doc: asyncio.create_task(one(doc)) for doc in docs}
        _, late = await asyncio.wait(tasks.values(), timeout=READ_LIMIT_S)
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
        return {
            doc: Fetched(problem=TIMED_OUT)
            if task.cancelled() or task.exception() is not None
            else task.result()
            for doc, task in tasks.items()
        }

    @activity.defn(name=MARKETS_BEGIN)
    async def begin(self, request: TellMarkets) -> MarketsBegun:
        self._own(request.space)
        settings = self._settings()
        if not settings.enabled:
            return MarketsBegun(start=Start.OFF)
        day = self._now().astimezone(ZoneInfo(ZONE)).date()
        brief_id = uuid4()
        async with self.engine.begin() as conn:
            slot = request.slot
            if slot is None:
                extras = await extras_of(conn, self.space, day)
                if extras >= MAX_EXTRA_A_DAY:
                    return MarketsBegun(start=Start.DAY_LIMIT)
                slot = FIRST_EXTRA + extras
            if not await begin_markets(conn, self.space, brief_id=brief_id, day=day, slot=slot):
                return MarketsBegun(start=Start.TAKEN)
        return MarketsBegun(
            start=Start.OK, brief_id=brief_id, day=day, slot=slot, shadow=settings.shadow
        )

    @activity.defn(name=MARKETS_READ)
    async def read(self, request: ReadMarkets) -> Reading:
        self._own(request.space)
        show, today = self._settings().show, today_of(self._now(), ZoneInfo(ZONE))
        reading = reading_of(await self._fetch_all(docs_for(show)), show, today)
        # Names and fixed words. Not a figure and not an address.
        log.info(
            "markets_read",
            space=self.space.value,
            figures=len(reading.figures),
            left_out={one.instrument.value: one.why for one in reading.left_out},
            problems={
                state.doc.value: state.problem
                for state in reading.reads
                if state.problem is not None
            },
        )
        return reading

    @activity.defn(name=MARKETS_FINISH)
    async def finish(self, request: FinishMarkets) -> bool:
        self._own(request.space)
        async with self.engine.begin() as conn:
            return await finish_markets(
                conn,
                self.space,
                request.brief_id,
                reading=request.reading,
                reason=request.reason,
                now=self._now(),
            )

    @activity.defn(name=MARKETS_LIST)
    async def listed(self, request: ListMarkets) -> MarketsListed:
        self._own(request.space)
        settings = self._settings()
        async with self.engine.connect() as conn:
            found = await recent_markets(conn, self.space, request.limit)
        return MarketsListed(
            space=self.space,
            configured=settings.enabled,
            shadow=settings.shadow,
            at=settings.at.strftime("%H:%M") if settings.enabled else None,
            lines=tuple(
                MarketsRead(
                    day=one.day,
                    slot=one.slot,
                    outcome=one.outcome,
                    reason=one.reason,
                    reading=one.reading,
                    created_at=one.created_at,
                )
                for one in found
            ),
        )
