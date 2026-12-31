"""What the brain keeps (docs/BRAIN.md, ADR 0010).

The owner's words are sealed before they come here, so these functions carry envelopes
and never read one. What they can see is what kind of thing an entry is, which work it
is for, and when it was kept.

An entry is written once and never changed. One he takes back is marked: it is in
nothing from then on, and the retention sweep deletes it 30 days later.

A worker changes the brain only under an order the space's gateway role wrote
(`brain_orders`), which it uses once. A workflow that says the owner asked is believed
by nobody, because anything that reaches Temporal can start one.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection

from core.brain.models import Area, Kind
from core.domain.space import Space
from db.models import BrainEntryRow, BrainOrderRow
from db.sealed import envelope_columns, envelope_of
from integrations.crypto.envelope import Envelope, KeyRing

# The name a sealed row is bound to. A row copied to another table does not open.
ENTRIES_TABLE = "brain_entries"
# What an order is for.
KEEP, FORGET = "keep", "forget"
# One number per space for the lock that keeping holds, so that two entries kept at the
# same moment are both counted against what an area takes.
_LOCKS = {Space.PERSONAL: 5_400_101, Space.SYNAPTION: 5_400_102}


@dataclass(frozen=True, slots=True)
class StoredEntry:
    id: UUID
    kind: Kind
    areas: tuple[Area, ...]
    created_at: datetime
    envelope: Envelope


def _changed(result: object) -> int:
    return result.rowcount if isinstance(result, CursorResult) else 0


async def lock_keeping(conn: AsyncConnection, space: Space) -> None:
    """Hold the space's keeping lock until the transaction ends."""
    await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCKS[space]})


async def active_entries(conn: AsyncConnection, space: Space) -> list[StoredEntry]:
    """Every entry that has not been taken back, in the order they were kept. An entry's
    place in this list, counted from one, is the number the owner calls it by."""
    rows = await conn.execute(
        select(BrainEntryRow)
        .where(BrainEntryRow.space == space, BrainEntryRow.retired_at.is_(None))
        .order_by(BrainEntryRow.seq)
    )
    return [
        StoredEntry(
            id=row.id,
            kind=Kind(row.kind),
            areas=tuple(Area(area) for area in row.areas),
            created_at=row.created_at,
            envelope=envelope_of(row),
        )
        for row in rows
    ]


async def add_entry(
    conn: AsyncConnection,
    space: Space,
    *,
    entry_id: UUID,
    kind: Kind,
    areas: Sequence[Area],
    envelope: Envelope,
) -> None:
    """Keep one entry. The database says when, and gives it its place in the order."""
    await conn.execute(
        insert(BrainEntryRow).values(
            space=space,
            id=entry_id,
            kind=kind.value,
            areas=[area.value for area in areas],
            **envelope_columns(envelope),
        )
    )


async def retire_entry(
    conn: AsyncConnection, space: Space, entry_id: UUID, *, now: datetime
) -> bool:
    """Mark an entry as taken back. False if there is no such entry or it already was."""
    result = await conn.execute(
        update(BrainEntryRow)
        .where(
            BrainEntryRow.space == space,
            BrainEntryRow.id == entry_id,
            BrainEntryRow.retired_at.is_(None),
        )
        .values(retired_at=now)
    )
    return _changed(result) == 1


async def was_retired(conn: AsyncConnection, space: Space, entry_id: UUID) -> bool:
    """Whether there is such an entry and it was taken back."""
    found = await conn.scalar(
        select(BrainEntryRow.id).where(
            BrainEntryRow.space == space,
            BrainEntryRow.id == entry_id,
            BrainEntryRow.retired_at.is_not(None),
        )
    )
    return found is not None


async def order_change(
    conn: AsyncConnection, space: Space, *, entry_id: UUID, action: str, seal: str, asked_by: str
) -> UUID:
    """Write down that the owner orders this change to his brain, under the hash of the
    whole request. Only a connection of the space's gateway role can: it is how a worker
    knows that a request came through the gateway, with the space's token."""
    order_id = uuid4()
    await conn.execute(
        insert(BrainOrderRow).values(
            id=order_id, space=space, entry_id=entry_id, action=action, seal=seal, asked_by=asked_by
        )
    )
    return order_id


def _open_orders(space: Space, entry_id: UUID, action: str, seal: str, open_for: timedelta) -> Any:
    return (
        select(BrainOrderRow.id, BrainOrderRow.asked_by)
        .where(
            BrainOrderRow.space == space,
            BrainOrderRow.entry_id == entry_id,
            BrainOrderRow.action == action,
            BrainOrderRow.seal == seal,
            BrainOrderRow.used_at.is_(None),
            # By the database's own clock, which is the one that wrote `asked_at`.
            BrainOrderRow.asked_at >= func.now() - open_for,
        )
        .order_by(BrainOrderRow.asked_at.desc(), BrainOrderRow.id)
        .limit(1)
    )


async def use_order(
    conn: AsyncConnection,
    space: Space,
    *,
    entry_id: UUID,
    action: str,
    seal: str,
    open_for: timedelta,
) -> str | None:
    """Use the owner's latest open order for this change and seal, and say who gave it.
    None if there is none: then nothing may be changed. An order is used once, and of
    two callers at the same moment one gets it."""
    found = (
        await conn.execute(
            _open_orders(space, entry_id, action, seal, open_for).with_for_update(skip_locked=True)
        )
    ).first()
    if found is None:
        return None
    used = await conn.execute(
        update(BrainOrderRow)
        .where(BrainOrderRow.id == found.id, BrainOrderRow.used_at.is_(None))
        .values(used_at=func.now())
    )
    return str(found.asked_by) if _changed(used) else None


async def rewrap_brain(conn: AsyncConnection, keys: KeyRing) -> int:
    """Put every sealed entry under the space's current key version and return how many
    were changed. Nothing is opened (ADR 0005, rotation). An entry that was taken back
    is re-wrapped too, for as long as it is there."""
    rows = await conn.execute(
        select(BrainEntryRow)
        .where(
            BrainEntryRow.space == keys.space,
            BrainEntryRow.key_version != keys.current_version,
        )
        .with_for_update()
    )
    changed = 0
    for row in rows:
        fresh = keys.rewrap(envelope_of(row), table=ENTRIES_TABLE, record_id=str(row.id))
        await conn.execute(
            update(BrainEntryRow)
            .where(BrainEntryRow.space == keys.space, BrainEntryRow.id == row.id)
            .values(key_version=fresh.key_version, wrapped_key=fresh.wrapped_key)
        )
        changed += 1
    return changed
