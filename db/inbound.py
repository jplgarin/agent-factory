"""The record of what the owner wrote to the system (docs/CONVERSATION.md).

Everything here runs on a connection of one space's worker role.

A message is written down before anything is done about it, under the number its provider
gave it. A provider delivers again whatever it was not told had arrived, and a worker can
die in the middle of an answer. Either way the message comes back, finds its own row, and
is carried on from where the row says it is, and not started again.

Writing it down also gives it its place in the day. That place is the slot of its answer
in `outbound_messages`, where a slot is said once. So a message that is handled twice is
still answered once.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from core.messaging.inbound import Command, Handled
from core.messaging.models import Channel
from db.models import InboundMessageRow

RECEIVED, DONE = "received", "done"
# How many places a day has. The answers are held to the same number by their own table.
PLACES_A_DAY = 100


@dataclass(frozen=True, slots=True)
class Received:
    """One message of the owner's, as the record has it."""

    id: UUID
    day: date
    # Its place in the day, or None if it was one more than a day takes.
    seq: int | None
    outcome: Handled | None
    # This call wrote it down. False for one that was here already.
    new: bool

    @property
    def unfinished(self) -> bool:
        return self.outcome is None


def _received(row: Any, *, new: bool) -> Received:
    return Received(
        id=row.id,
        day=row.day,
        seq=row.seq,
        outcome=Handled(row.outcome) if row.outcome else None,
        new=new,
    )


def _changed(result: object) -> int:
    return result.rowcount if isinstance(result, CursorResult) else 0


async def receive_message(
    conn: AsyncConnection,
    space: Space,
    *,
    message_id: UUID,
    channel: Channel,
    update_id: int,
    day: date,
    sent_at: datetime,
    text: str | None,
    since: datetime,
    limit: int,
    now: datetime,
) -> Received:
    """Write down a message of the owner's, before anything is done about it.

    A message is known by the provider's number for it together with the moment it was
    written: a provider may use a number again after a quiet week, and never for a message
    of the same second. One that is here already is given back as it stands and nothing
    is written. A new one
    takes the next place of its day. If `limit` messages were taken since `since`, or the
    day has no place left, it gets none and is closed at once as one too many.
    """
    known = and_(
        InboundMessageRow.space == space,
        InboundMessageRow.channel == channel.value,
        InboundMessageRow.update_id == update_id,
        InboundMessageRow.sent_at == sent_at,
    )
    before = (await conn.execute(select(InboundMessageRow).where(known))).one_or_none()
    if before is not None:
        return _received(before, new=False)
    taken = await conn.execute(
        select(func.count())
        .select_from(InboundMessageRow)
        .where(and_(InboundMessageRow.space == space, InboundMessageRow.received_at >= since))
    )
    last = await conn.execute(
        select(func.max(InboundMessageRow.seq)).where(
            and_(InboundMessageRow.space == space, InboundMessageRow.day == day)
        )
    )
    highest = last.scalar_one()
    place = 0 if highest is None else int(highest) + 1
    seq = place if int(taken.scalar_one()) < limit and place < PLACES_A_DAY else None
    await conn.execute(
        insert(InboundMessageRow)
        .values(
            space=space,
            id=message_id,
            channel=channel.value,
            update_id=update_id,
            day=day,
            seq=seq,
            sent_at=sent_at,
            text=text,
        )
        .on_conflict_do_nothing(index_elements=["space", "channel", "update_id", "sent_at"])
    )
    row = (await conn.execute(select(InboundMessageRow).where(known))).one()
    new = row.id == message_id
    if new and seq is None:
        await finish_inbound(conn, space, message_id, outcome=Handled.LIMIT, command=None, now=now)
        row = (await conn.execute(select(InboundMessageRow).where(known))).one()
    return _received(row, new=new)


async def finish_inbound(
    conn: AsyncConnection,
    space: Space,
    message_id: UUID,
    *,
    outcome: Handled,
    command: Command | None,
    now: datetime,
    forget_text: bool = False,
) -> bool:
    """Close a message with what became of it. False if it was already closed.

    `forget_text` empties his words as the message is closed. It is for a message that
    said something of his health: what was understood of it is kept sealed elsewhere,
    and the words are not kept a second time in the clear.
    """
    forgotten = {"text_": None} if forget_text else {}
    result = await conn.execute(
        update(InboundMessageRow)
        .where(
            and_(
                InboundMessageRow.space == space,
                InboundMessageRow.id == message_id,
                InboundMessageRow.state == RECEIVED,
            )
        )
        .values(
            state=DONE,
            outcome=outcome.value,
            command=None if command is None else command.value,
            finished_at=now,
            **forgotten,
        )
    )
    return _changed(result) == 1
