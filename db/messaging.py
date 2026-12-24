"""The record of what the system said to its owner (docs/MESSAGING.md).

Everything here runs on a connection of one space's worker role.

The order matters and is the point of the table. An attempt is written before the
provider is called and finished after it answered. So an attempt left with no outcome is
one whose end nobody knows: the worker died between the call and the record, and whether
the message went out cannot be told from here. Sending is not something to do twice on a
guess, so such an attempt is closed as `outcome_unknown` and never carried out again.
This is the same rule the tool journal keeps for a tool that is not idempotent
(docs/ORCHESTRATION.md).
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from core.messaging.models import Channel, Outcome
from db.models import OutboundMessageRow

INTENDED, DONE = "intended", "done"
BRIEF, FACT, NEWS, MARKETS = "brief", "fact", "news", "markets"
# An answer to something the owner wrote (docs/CONVERSATION.md).
REPLY = "reply"
# How much of a provider's reason is kept. A word or a short sentence, never a body.
MAX_DETAIL_CHARS = 200


@dataclass(frozen=True, slots=True)
class Attempt:
    """One thing the system set out to say, as the record has it."""

    id: UUID
    channel: Channel
    kind: str
    covers: date
    text: str
    attempts: int
    outcome: Outcome | None
    detail: str | None
    created_at: datetime
    finished_at: datetime | None

    @property
    def unfinished(self) -> bool:
        return self.outcome is None


def _attempt(row: Any) -> Attempt:
    """One row as the record has it. The connection is a core one, so a row is its
    columns and `text` is the column's own name."""
    return Attempt(
        id=row.id,
        channel=Channel(row.channel),
        kind=row.kind,
        covers=row.covers,
        text=row.text,
        attempts=row.attempts,
        outcome=Outcome(row.outcome) if row.outcome else None,
        detail=row.detail,
        created_at=row.created_at,
        finished_at=row.finished_at,
    )


def _changed(result: object) -> int:
    return result.rowcount if isinstance(result, CursorResult) else 0


async def intend_message(
    conn: AsyncConnection,
    space: Space,
    *,
    message_id: UUID,
    channel: Channel,
    kind: str,
    covers: date,
    text: str,
    slot: int = 0,
) -> Attempt:
    """Write down what is about to be said, before anybody is called.

    A day that already has its message keeps the one it has: the row is returned as it
    stands and nothing is written. That is what makes a schedule that starts twice say
    one thing once. `slot` tells the messages of one kind and one day apart: a day has
    one brief, which is slot 0, and several facts.
    """
    statement = (
        insert(OutboundMessageRow)
        .values(
            space=space,
            id=message_id,
            channel=channel.value,
            kind=kind,
            covers=covers,
            slot=slot,
            text=text,
        )
        .on_conflict_do_nothing(index_elements=["space", "kind", "covers", "slot"])
    )
    await conn.execute(statement)
    return await _one(conn, space, kind=kind, covers=covers, slot=slot)


async def _one(
    conn: AsyncConnection, space: Space, *, kind: str, covers: date, slot: int
) -> Attempt:
    rows = await conn.execute(
        select(OutboundMessageRow).where(
            and_(
                OutboundMessageRow.space == space,
                OutboundMessageRow.kind == kind,
                OutboundMessageRow.covers == covers,
                OutboundMessageRow.slot == slot,
            )
        )
    )
    return _attempt(rows.one())


async def start_attempt(conn: AsyncConnection, space: Space, message_id: UUID) -> int:
    """Count one try of this message and say how many there have been.

    Counted before the provider is called, so a try that never came back is counted too.
    """
    result = await conn.execute(
        update(OutboundMessageRow)
        .where(and_(OutboundMessageRow.space == space, OutboundMessageRow.id == message_id))
        .values(attempts=OutboundMessageRow.attempts + 1)
        .returning(OutboundMessageRow.attempts)
    )
    return int(result.scalar_one())


async def finish_message(
    conn: AsyncConnection,
    space: Space,
    message_id: UUID,
    *,
    outcome: Outcome,
    detail: str | None,
    now: datetime,
    came_back: bool = False,
) -> bool:
    """Close an attempt with how it ended. False if it was already closed.

    With `came_back`, the caller is the attempt that called the provider and has now
    heard how it ended. While it was out, somebody else may have found the attempt open
    and written it off as `outcome_unknown`, which was true when it was written. What
    the attempt itself found out replaces that, and replaces nothing else: an attempt
    that ended as sent, refused or anything else stays as it is.
    """
    open_still = OutboundMessageRow.state == INTENDED
    written_off = and_(
        OutboundMessageRow.state == DONE,
        OutboundMessageRow.outcome == Outcome.OUTCOME_UNKNOWN.value,
    )
    result = await conn.execute(
        update(OutboundMessageRow)
        .where(
            and_(
                OutboundMessageRow.space == space,
                OutboundMessageRow.id == message_id,
                or_(open_still, written_off) if came_back else open_still,
            )
        )
        .values(
            state=DONE,
            outcome=outcome.value,
            detail=detail[:MAX_DETAIL_CHARS] if detail else None,
            finished_at=now,
        )
    )
    return _changed(result) == 1


async def sent_since(conn: AsyncConnection, space: Space, since: datetime) -> int:
    """How many messages of this space actually left since `since`.

    What the day's limit counts. A message recorded in shadow mode left nothing and is
    not counted: shadow mode must not run the limit down. Nor is an answer to something
    the owner wrote. Those have a limit of their own, which is how many of his messages a
    day takes, and writing to the bot must not use up the morning's brief.
    """
    rows = await conn.execute(
        select(func.count())
        .select_from(OutboundMessageRow)
        .where(
            and_(
                OutboundMessageRow.space == space,
                OutboundMessageRow.outcome == Outcome.SENT.value,
                OutboundMessageRow.kind != REPLY,
                OutboundMessageRow.finished_at >= since,
            )
        )
    )
    return int(rows.scalar_one())


async def said_since(
    conn: AsyncConnection, space: Space, since: datetime
) -> list[tuple[str, str | None, int]]:
    """What the space set out to say since `since`, counted by kind and by how it ended.
    Answers to the owner are left out: this is what the schedules did."""
    rows = await conn.execute(
        select(OutboundMessageRow.kind, OutboundMessageRow.outcome, func.count())
        .where(
            and_(
                OutboundMessageRow.space == space,
                OutboundMessageRow.kind != REPLY,
                OutboundMessageRow.created_at >= since,
            )
        )
        .group_by(OutboundMessageRow.kind, OutboundMessageRow.outcome)
    )
    return [(str(kind), outcome, int(count)) for kind, outcome, count in rows]


async def recent_messages(conn: AsyncConnection, space: Space, limit: int) -> list[Attempt]:
    """What was said, or would have been, the latest first."""
    rows = await conn.execute(
        select(OutboundMessageRow)
        .where(OutboundMessageRow.space == space)
        .order_by(OutboundMessageRow.created_at.desc(), OutboundMessageRow.id)
        .limit(limit)
    )
    return [_attempt(row) for row in rows]
