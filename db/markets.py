"""The record of the markets told to the owner (docs/MARKETS.md).

Everything here runs on a connection of one space's worker role. A row is written when a
look at the markets begins and closed once, when it ends. One left open is a look that was
cut off; it is shown as such, and that time of that day is not tried again."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from core.markets.models import Reading
from db.models import MarketBriefRow

MAKING, DONE = "making", "done"
TOLD, NOTHING = "told", "nothing"
# The ones the owner asks for by hand are numbered from here, after the schedule's.
FIRST_EXTRA = 50


@dataclass(frozen=True, slots=True)
class MarketsRecord:
    id: UUID
    day: date
    slot: int
    outcome: str | None
    reason: str | None
    # None for a look that was cut off, or that read nothing.
    reading: Reading | None
    created_at: datetime


async def begin_markets(
    conn: AsyncConnection, space: Space, *, brief_id: UUID, day: date, slot: int
) -> bool:
    """Take one time of one day. False if it was taken already."""
    made = await conn.execute(
        insert(MarketBriefRow)
        .values(space=space, id=brief_id, day=day, slot=slot)
        .on_conflict_do_nothing(index_elements=["space", "day", "slot"])
        .returning(MarketBriefRow.id)
    )
    return made.one_or_none() is not None


async def extras_of(conn: AsyncConnection, space: Space, day: date) -> int:
    """How many times the owner asked by hand on a day."""
    rows = await conn.execute(
        select(func.count())
        .select_from(MarketBriefRow)
        .where(
            and_(
                MarketBriefRow.space == space,
                MarketBriefRow.day == day,
                MarketBriefRow.slot >= FIRST_EXTRA,
            )
        )
    )
    return int(rows.scalar_one())


async def finish_markets(
    conn: AsyncConnection,
    space: Space,
    brief_id: UUID,
    *,
    reading: Reading | None,
    reason: str | None,
    now: datetime,
) -> bool:
    """Close a look with what came of it. False if it was closed already."""
    result: Any = await conn.execute(
        update(MarketBriefRow)
        .where(
            and_(
                MarketBriefRow.space == space,
                MarketBriefRow.id == brief_id,
                MarketBriefRow.state == MAKING,
            )
        )
        .values(
            state=DONE,
            outcome=TOLD if reason is None else NOTHING,
            reason=reason,
            reading=None if reading is None else reading.model_dump(mode="json"),
            finished_at=now,
        )
    )
    return isinstance(result, CursorResult) and result.rowcount == 1


async def recent_markets(conn: AsyncConnection, space: Space, limit: int) -> list[MarketsRecord]:
    """The latest first."""
    rows = await conn.execute(
        select(MarketBriefRow)
        .where(MarketBriefRow.space == space)
        .order_by(MarketBriefRow.created_at.desc(), MarketBriefRow.id)
        .limit(limit)
    )
    return [
        MarketsRecord(
            id=row.id,
            day=row.day,
            slot=row.slot,
            outcome=row.outcome,
            reason=row.reason,
            reading=None if row.reading is None else Reading.model_validate(row.reading),
            created_at=row.created_at,
        )
        for row in rows
    ]
