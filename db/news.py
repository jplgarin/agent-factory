"""The record of the news told to the owner (docs/NEWS.md).

Everything here runs on a connection of one space's worker role. A row is written when
the work on a brief begins and closed once, when it ends. One left open is a brief whose
making was cut off; it is shown as such, and that time of that day is not tried again."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from core.news.models import FeedState, Story
from db.models import NewsBriefRow

MAKING, DONE = "making", "done"
TOLD, NOTHING = "told", "nothing"
# The briefs the owner asks for by hand are numbered from here, after the schedule's.
FIRST_EXTRA = 50


@dataclass(frozen=True, slots=True)
class NewsRecord:
    id: UUID
    day: date
    slot: int
    outcome: str | None
    reason: str | None
    stories: tuple[Story, ...]
    feeds: tuple[FeedState, ...]
    grouped: bool
    created_at: datetime


async def begin_news(
    conn: AsyncConnection, space: Space, *, brief_id: UUID, day: date, slot: int
) -> bool:
    """Take one time of one day. False if it was taken already."""
    made = await conn.execute(
        insert(NewsBriefRow)
        .values(space=space, id=brief_id, day=day, slot=slot)
        .on_conflict_do_nothing(index_elements=["space", "day", "slot"])
        .returning(NewsBriefRow.id)
    )
    return made.one_or_none() is not None


async def extras_of(conn: AsyncConnection, space: Space, day: date) -> int:
    """How many briefs the owner asked for by hand on a day."""
    rows = await conn.execute(
        select(func.count())
        .select_from(NewsBriefRow)
        .where(
            and_(
                NewsBriefRow.space == space,
                NewsBriefRow.day == day,
                NewsBriefRow.slot >= FIRST_EXTRA,
            )
        )
    )
    return int(rows.scalar_one())


async def finish_news(
    conn: AsyncConnection,
    space: Space,
    brief_id: UUID,
    *,
    stories: Sequence[Story],
    reason: str | None,
    feeds: Sequence[FeedState],
    grouped: bool,
    now: datetime,
) -> bool:
    """Close a brief with what came of it. False if it was closed already."""
    result: Any = await conn.execute(
        update(NewsBriefRow)
        .where(
            and_(
                NewsBriefRow.space == space,
                NewsBriefRow.id == brief_id,
                NewsBriefRow.state == MAKING,
            )
        )
        .values(
            state=DONE,
            outcome=TOLD if stories else NOTHING,
            reason=reason,
            stories=[story.model_dump(mode="json") for story in stories],
            feeds=[feed.model_dump(mode="json") for feed in feeds],
            grouped=grouped,
            finished_at=now,
        )
    )
    return isinstance(result, CursorResult) and result.rowcount == 1


def _record(row: Any) -> NewsRecord:
    return NewsRecord(
        id=row.id,
        day=row.day,
        slot=row.slot,
        outcome=row.outcome,
        reason=row.reason,
        stories=tuple(Story.model_validate(one) for one in row.stories),
        feeds=tuple(FeedState.model_validate(one) for one in row.feeds),
        grouped=row.grouped,
        created_at=row.created_at,
    )


async def recent_news(conn: AsyncConnection, space: Space, limit: int) -> list[NewsRecord]:
    """The latest first."""
    rows = await conn.execute(
        select(NewsBriefRow)
        .where(NewsBriefRow.space == space)
        .order_by(NewsBriefRow.created_at.desc(), NewsBriefRow.id)
        .limit(limit)
    )
    return [_record(row) for row in rows]


async def told_since(conn: AsyncConnection, space: Space, since: datetime) -> frozenset[str]:
    """The keys of every item that was part of a story told since `since`. An item is
    news for a day and a half, so looking back a little further than that is enough."""
    rows = await conn.execute(
        select(NewsBriefRow.stories).where(
            and_(NewsBriefRow.space == space, NewsBriefRow.created_at >= since)
        )
    )
    return frozenset(
        item.key
        for (stories,) in rows
        for one in stories
        for item in Story.model_validate(one).items
    )
