"""Reading a space's bill inside its worker (docs/SPEND.md, PLAN M8).

This asks no model anything and changes nothing. It runs in the worker rather than the
gateway for the same reason everything else does: the gateway holds no access to a
space's data, and a space's record is read by that space's own role.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity

from apps.worker.spend_messages import SPEND, SpendRead, SpendRequest
from core.domain.space import Space
from core.spend.models import MAX_AGENTS, SPEND_ZONE
from core.spend.periods import earliest_day, earliest_month, first_of_month
from db.spend import spend_by_agent, spend_by_day, spend_by_month


def _utc_now() -> datetime:
    return datetime.now(UTC)


class SpendActivities:
    """What this space's agents have cost, by the day, by the month and by agent."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.space = space
        self.engine = engine
        self._now = now

    def all(self) -> list[Callable[..., object]]:
        return [self.read]

    def _own(self, space: Space) -> None:
        if space is not self.space:
            raise ValueError("a space's bill is read by that space's worker")

    @activity.defn(name=SPEND)
    async def read(self, request: SpendRequest) -> SpendRead:
        """The bill of this space over the period asked for.

        Four groupings of the same rows: the daily totals, the monthly totals, and the
        breakdown by agent for today and for this month. They are read in one snapshot.
        Agents keep working while a bill is read, and without the snapshot a call
        recorded between two of the readings would be in the breakdown by agent and
        missing from the day it belongs to, so that the parts of one answer would not
        add up to each other.
        """
        self._own(request.space)
        today = self._now().astimezone(ZoneInfo(SPEND_ZONE)).date()
        async with self.engine.connect() as conn:
            # One snapshot, the way the audit log is read (apps/gateway/api.py).
            await conn.execution_options(isolation_level="REPEATABLE READ")
            days = await spend_by_day(
                conn,
                self.space,
                since=earliest_day(today, request.days),
                until=today,
                zone=SPEND_ZONE,
            )
            months = await spend_by_month(
                conn,
                self.space,
                since=earliest_month(today, request.months),
                until=today,
                zone=SPEND_ZONE,
            )
            agents_today = await spend_by_agent(
                conn, self.space, since=today, until=today, zone=SPEND_ZONE, limit=MAX_AGENTS
            )
            agents_month = await spend_by_agent(
                conn,
                self.space,
                since=first_of_month(today),
                until=today,
                zone=SPEND_ZONE,
                limit=MAX_AGENTS,
            )
        return SpendRead(
            space=self.space,
            zone=SPEND_ZONE,
            today=today,
            days=tuple(days),
            months=tuple(months),
            agents_today=tuple(agents_today),
            agents_this_month=tuple(agents_month),
        )
