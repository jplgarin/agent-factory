"""The record of the facts told to the owner (docs/FACTS.md).

Everything here runs on a connection of one space's worker role. A row is written when the
work on a fact begins and closed once, when it ends. One left open is a fact whose making
was cut off; it is shown as such, and that time of that day is not tried again."""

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
from core.facts.models import Judged, Source
from db.models import FactRow, TaskRow

MAKING, DONE = "making", "done"
CHECKED, NOTHING = "checked", "nothing"
# The facts the owner asks for by hand are numbered from here, after any the schedule makes.
FIRST_EXTRA = 50


@dataclass(frozen=True, slots=True)
class Rejected:
    """A claim that was proposed and not told, and why."""

    claim: str
    why: str
    found: tuple[Source, ...] = ()
    stated_by: tuple[str, ...] = ()
    against: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FactRecord:
    id: UUID
    day: date
    slot: int
    topic: str
    outcome: str | None
    reason: str | None
    claim: str | None
    statements: tuple[Judged, ...]
    sources: tuple[Source, ...]
    rejected: tuple[Rejected, ...]
    created_at: datetime


async def begin_fact(
    conn: AsyncConnection, space: Space, *, fact_id: UUID, day: date, slot: int, topic: str
) -> bool:
    """Take one time of one day. False if it was taken already."""
    made = await conn.execute(
        insert(FactRow)
        .values(space=space, id=fact_id, day=day, slot=slot, topic=topic)
        .on_conflict_do_nothing(index_elements=["space", "day", "slot"])
        .returning(FactRow.id)
    )
    return made.one_or_none() is not None


async def extras_of(conn: AsyncConnection, space: Space, day: date) -> int:
    """How many facts the owner asked for by hand on a day."""
    rows = await conn.execute(
        select(func.count())
        .select_from(FactRow)
        .where(and_(FactRow.space == space, FactRow.day == day, FactRow.slot >= FIRST_EXTRA))
    )
    return int(rows.scalar_one())


async def finish_fact(
    conn: AsyncConnection,
    space: Space,
    fact_id: UUID,
    *,
    claim: str | None,
    reason: str | None,
    statements: Sequence[Judged],
    sources: Sequence[Source],
    rejected: Sequence[Rejected],
    now: datetime,
) -> bool:
    """Close a fact with what came of it. False if it was closed already."""
    result: Any = await conn.execute(
        update(FactRow)
        .where(and_(FactRow.space == space, FactRow.id == fact_id, FactRow.state == MAKING))
        .values(
            state=DONE,
            outcome=NOTHING if claim is None else CHECKED,
            claim=claim,
            reason=reason,
            statements=[one.model_dump(mode="json") for one in statements],
            sources=[source.model_dump(mode="json") for source in sources],
            rejected=[
                {
                    "claim": one.claim,
                    "why": one.why,
                    "found": [source.model_dump(mode="json") for source in one.found],
                    "stated_by": list(one.stated_by),
                    "against": list(one.against),
                }
                for one in rejected
            ],
            finished_at=now,
        )
    )
    return isinstance(result, CursorResult) and result.rowcount == 1


def _rejected(one: dict[str, Any]) -> Rejected:
    # The first rows were written with a claim and a reason and nothing else.
    return Rejected(
        claim=one["claim"],
        why=one["why"],
        found=tuple(Source.model_validate(source) for source in one.get("found", ())),
        stated_by=tuple(one.get("stated_by", ())),
        against=tuple(one.get("against", ())),
    )


def _record(row: Any) -> FactRecord:
    return FactRecord(
        id=row.id,
        day=row.day,
        slot=row.slot,
        topic=row.topic,
        outcome=row.outcome,
        reason=row.reason,
        claim=row.claim,
        statements=tuple(Judged.model_validate(one) for one in row.statements),
        sources=tuple(Source.model_validate(one) for one in row.sources),
        rejected=tuple(_rejected(one) for one in row.rejected),
        created_at=row.created_at,
    )


async def recent_facts(conn: AsyncConnection, space: Space, limit: int) -> list[FactRecord]:
    """The latest first."""
    rows = await conn.execute(
        select(FactRow)
        .where(FactRow.space == space)
        .order_by(FactRow.created_at.desc(), FactRow.id)
        .limit(limit)
    )
    return [_record(row) for row in rows]


async def past_claims(conn: AsyncConnection, space: Space, limit: int) -> list[str]:
    """What was told or turned down before, the latest first, so that none is proposed
    again: a claim that could not be checked last week is not worth a search today."""
    claims: list[str] = []
    for fact in await recent_facts(conn, space, limit):
        if fact.claim is not None:
            claims.append(fact.claim)
        claims.extend(one.claim for one in fact.rejected)
    return claims[:limit]


async def looked_up_since(
    conn: AsyncConnection, space: Space, agent_id: str, since: datetime
) -> int:
    """How many claims were looked up since `since`: each is a task of its own."""
    rows = await conn.execute(
        select(func.count())
        .select_from(TaskRow)
        .where(
            and_(TaskRow.space == space, TaskRow.agent_id == agent_id, TaskRow.created_at >= since)
        )
    )
    return int(rows.scalar_one())
