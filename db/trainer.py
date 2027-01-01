"""What the trainer keeps of the people it works for (docs/TRAINER.md).

Everything that says something of a user's body is sealed before it comes here, so
these functions carry envelopes and never read one. What they can see is who, when and
how many.

Every write names the message of his that caused it. A message that is dealt with twice
writes once.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from core.messaging.models import Channel
from db.models import (
    TrainerAerobicRow,
    TrainerMeasurementRow,
    TrainerPendingRow,
    TrainerProfileRow,
    TrainerSetRow,
    TrainerUserRow,
)
from db.sealed import envelope_columns, envelope_of
from integrations.crypto.envelope import Envelope, KeyRing

# The names a sealed row is bound to. A row copied to another table does not open.
PROFILES_TABLE = "trainer_profiles"
MEASUREMENTS_TABLE = "trainer_measurements"
PENDING_TABLE = "trainer_pending"
SETS_TABLE = "trainer_sets"
AEROBIC_TABLE = "trainer_aerobic"

YES, NO, EXPIRED, REPLACED = "yes", "no", "expired", "replaced"


@dataclass(frozen=True, slots=True)
class User:
    id: UUID
    # When the trainer last asked him for something, and for what.
    asked_at: datetime | None
    asked: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StoredProfile:
    version: int
    envelope: Envelope


@dataclass(frozen=True, slots=True)
class StoredMeasurement:
    id: UUID
    day: date
    envelope: Envelope
    # When it was written, which is what the last thing he reported is told by.
    at: datetime


# The sets of an exercise and the aerobic work are kept in rows of the same shape as a
# measure.
StoredSets = StoredMeasurement
StoredBout = StoredMeasurement


@dataclass(frozen=True, slots=True)
class StoredPending:
    id: UUID
    expires_at: datetime
    envelope: Envelope


def _changed(result: object) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


def profile_record(user_id: UUID, version: int) -> str:
    """What a sealed profile is bound to: its user and which of his versions it is."""
    return f"{user_id}:{version}"


async def user_of(
    conn: AsyncConnection, space: Space, *, channel: Channel, account: str
) -> User | None:
    """The user an account is, or None if the trainer has never kept anything of him."""
    row = (
        await conn.execute(
            select(TrainerUserRow.id, TrainerUserRow.asked_at, TrainerUserRow.asked).where(
                TrainerUserRow.space == space,
                TrainerUserRow.channel == channel.value,
                TrainerUserRow.account == account,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return User(id=row.id, asked_at=row.asked_at, asked=tuple(str(one) for one in row.asked))


async def ensure_user(
    conn: AsyncConnection, space: Space, *, channel: Channel, account: str, user_id: UUID
) -> User:
    """The user an account is, made now if this is the first thing kept of him."""
    await conn.execute(
        insert(TrainerUserRow)
        .values(space=space, id=user_id, channel=channel.value, account=account)
        .on_conflict_do_nothing(index_elements=["space", "channel", "account"])
    )
    user = await user_of(conn, space, channel=channel, account=account)
    if user is None:  # pragma: no cover - the row was written in this transaction
        raise LookupError("the user that was just written is not there")
    return user


async def set_asked(
    conn: AsyncConnection, space: Space, user_id: UUID, *, topics: Sequence[str], now: datetime
) -> None:
    """Write down what the trainer has just asked him for, or that it asked for nothing."""
    await conn.execute(
        update(TrainerUserRow)
        .where(TrainerUserRow.space == space, TrainerUserRow.id == user_id)
        .values(asked=list(topics), asked_at=now if topics else None)
    )


async def caused(conn: AsyncConnection, space: Space, cause: UUID) -> bool:
    """Whether a message of his has already written something."""
    found = [
        exists().where(row.space == space, row.cause == cause)
        for row in (
            TrainerProfileRow,
            TrainerMeasurementRow,
            TrainerPendingRow,
            TrainerSetRow,
            TrainerAerobicRow,
        )
    ]
    return bool((await conn.execute(select(or_(*found)))).scalar_one())


async def latest_profile(
    conn: AsyncConnection, space: Space, user_id: UUID
) -> StoredProfile | None:
    row = (
        await conn.execute(
            select(TrainerProfileRow)
            .where(TrainerProfileRow.space == space, TrainerProfileRow.user_id == user_id)
            .order_by(TrainerProfileRow.version.desc())
            .limit(1)
        )
    ).one_or_none()
    return None if row is None else StoredProfile(version=row.version, envelope=envelope_of(row))


async def add_profile(
    conn: AsyncConnection,
    space: Space,
    *,
    user_id: UUID,
    version: int,
    cause: UUID,
    envelope: Envelope,
) -> bool:
    """Write what is now known of him as a new version. False if this message had already
    written one, or the version is taken."""
    result = await conn.execute(
        insert(TrainerProfileRow)
        .values(
            space=space,
            user_id=user_id,
            version=version,
            cause=cause,
            **envelope_columns(envelope),
        )
        .on_conflict_do_nothing()
    )
    return _changed(result) == 1


async def _add(
    conn: AsyncConnection,
    model: Any,
    space: Space,
    *,
    user_id: UUID,
    cause: UUID,
    rows: Sequence[tuple[UUID, date, Envelope]],
) -> int:
    written = 0
    for position, (row_id, day, envelope) in enumerate(rows):
        result = await conn.execute(
            insert(model)
            .values(
                space=space,
                id=row_id,
                user_id=user_id,
                day=day,
                cause=cause,
                position=position,
                **envelope_columns(envelope),
            )
            .on_conflict_do_nothing()
        )
        written += _changed(result)
    return written


async def add_measurements(
    conn: AsyncConnection,
    space: Space,
    *,
    user_id: UUID,
    day: date,
    cause: UUID,
    sealed: Sequence[tuple[UUID, Envelope]],
) -> int:
    """Write the measures one message gave, in the order it gave them. How many were
    written: none, if the message had already written its own."""
    rows = [(row_id, day, envelope) for row_id, envelope in sealed]
    return await _add(conn, TrainerMeasurementRow, space, user_id=user_id, cause=cause, rows=rows)


async def add_sets(
    conn: AsyncConnection,
    space: Space,
    *,
    user_id: UUID,
    day: date,
    cause: UUID,
    sealed: Sequence[tuple[UUID, Envelope]],
) -> int:
    """Write the sets one message reported, an exercise to a row, in its order. How many
    were written: none, if the message had already written its own."""
    rows = [(row_id, day, envelope) for row_id, envelope in sealed]
    return await _add(conn, TrainerSetRow, space, user_id=user_id, cause=cause, rows=rows)


async def add_aerobic(
    conn: AsyncConnection,
    space: Space,
    *,
    user_id: UUID,
    cause: UUID,
    rows: Sequence[tuple[UUID, date, Envelope]],
) -> int:
    """Write the aerobic work one message reported, each bout with the day he did it on.
    How many were written: none, if the message had already written its own."""
    return await _add(conn, TrainerAerobicRow, space, user_id=user_id, cause=cause, rows=rows)


def _stored(row: Any) -> StoredMeasurement:
    return StoredMeasurement(id=row.id, day=row.day, envelope=envelope_of(row), at=row.created_at)


async def _since(
    conn: AsyncConnection, model: Any, space: Space, user_id: UUID, since: date | None
) -> list[StoredMeasurement]:
    standing = and_(model.space == space, model.user_id == user_id, model.withdrawn_at.is_(None))
    rows = await conn.execute(
        select(model)
        .where(standing if since is None else and_(standing, model.day >= since))
        .order_by(model.day, model.created_at, model.position)
    )
    return [_stored(row) for row in rows]


async def measurements_since(
    conn: AsyncConnection, space: Space, user_id: UUID, *, since: date
) -> list[StoredMeasurement]:
    """His measures from a day on that he has not taken back, oldest first."""
    return await _since(conn, TrainerMeasurementRow, space, user_id, since)


async def sets_since(
    conn: AsyncConnection, space: Space, user_id: UUID, *, since: date
) -> list[StoredSets]:
    """The sets he reported from a day on and has not taken back, oldest first."""
    return await _since(conn, TrainerSetRow, space, user_id, since)


async def aerobic_work(conn: AsyncConnection, space: Space, user_id: UUID) -> list[StoredBout]:
    """All the aerobic work he reported and has not taken back, oldest first. All of it,
    because what the next minutes rise from is every cycle he did his in."""
    return await _since(conn, TrainerAerobicRow, space, user_id, None)


async def days_with_sets(conn: AsyncConnection, space: Space, user_id: UUID) -> list[date]:
    """The days he reported sets on, oldest first. Nothing is opened to know them."""
    rows = await conn.execute(
        select(TrainerSetRow.day)
        .where(
            TrainerSetRow.space == space,
            TrainerSetRow.user_id == user_id,
            TrainerSetRow.withdrawn_at.is_(None),
        )
        .distinct()
        .order_by(TrainerSetRow.day)
    )
    return [row.day for row in rows]


async def _last(
    conn: AsyncConnection, model: Any, space: Space, user_id: UUID
) -> list[StoredMeasurement]:
    standing = and_(model.space == space, model.user_id == user_id, model.withdrawn_at.is_(None))
    last = (
        select(model.cause)
        .where(standing)
        .order_by(model.created_at.desc(), model.id)
        .limit(1)
        .scalar_subquery()
    )
    rows = await conn.execute(
        select(model).where(standing, model.cause == last).order_by(model.position)
    )
    return [_stored(row) for row in rows]


async def last_measurements(
    conn: AsyncConnection, space: Space, user_id: UUID
) -> list[StoredMeasurement]:
    """The measures of the last message of his that gave any and that still stand."""
    return await _last(conn, TrainerMeasurementRow, space, user_id)


async def last_sets(conn: AsyncConnection, space: Space, user_id: UUID) -> list[StoredSets]:
    """The sets of the last message of his that reported any and that still stand."""
    return await _last(conn, TrainerSetRow, space, user_id)


async def last_aerobic(conn: AsyncConnection, space: Space, user_id: UUID) -> list[StoredBout]:
    """The aerobic work of the last message of his that reported any and that still
    stands."""
    return await _last(conn, TrainerAerobicRow, space, user_id)


async def _withdraw(
    conn: AsyncConnection, model: Any, space: Space, ids: Sequence[UUID], now: datetime
) -> int:
    if not ids:
        return 0
    result = await conn.execute(
        update(model)
        .where(model.space == space, model.id.in_(ids), model.withdrawn_at.is_(None))
        .values(withdrawn_at=now)
    )
    return _changed(result)


async def withdraw(
    conn: AsyncConnection, space: Space, ids: Sequence[UUID], *, now: datetime
) -> int:
    """Mark measures as taken back. They stay, and are read by nothing."""
    return await _withdraw(conn, TrainerMeasurementRow, space, ids, now)


async def withdraw_sets(
    conn: AsyncConnection, space: Space, ids: Sequence[UUID], *, now: datetime
) -> int:
    """Mark reported sets as taken back. They stay, and are read by nothing."""
    return await _withdraw(conn, TrainerSetRow, space, ids, now)


async def withdraw_aerobic(
    conn: AsyncConnection, space: Space, ids: Sequence[UUID], *, now: datetime
) -> int:
    """Mark aerobic work as taken back. It stays, and is read by nothing."""
    return await _withdraw(conn, TrainerAerobicRow, space, ids, now)


async def open_pending(
    conn: AsyncConnection,
    space: Space,
    *,
    pending_id: UUID,
    user_id: UUID,
    cause: UUID,
    envelope: Envelope,
    now: datetime,
    expires_at: datetime,
) -> bool:
    """Keep a change that waits for his yes. One that was already waiting is closed as
    replaced: he is asked one thing at a time."""
    await conn.execute(
        update(TrainerPendingRow)
        .where(
            TrainerPendingRow.space == space,
            TrainerPendingRow.user_id == user_id,
            TrainerPendingRow.closed_at.is_(None),
            TrainerPendingRow.cause != cause,
        )
        .values(closed_at=now, closed_as=REPLACED)
    )
    result = await conn.execute(
        insert(TrainerPendingRow)
        .values(
            space=space,
            id=pending_id,
            user_id=user_id,
            cause=cause,
            asked_at=now,
            expires_at=expires_at,
            **envelope_columns(envelope),
        )
        .on_conflict_do_nothing()
    )
    return _changed(result) == 1


async def pending_of(conn: AsyncConnection, space: Space, user_id: UUID) -> StoredPending | None:
    """The change that waits for his answer, or None."""
    row = (
        await conn.execute(
            select(TrainerPendingRow)
            .where(
                TrainerPendingRow.space == space,
                TrainerPendingRow.user_id == user_id,
                TrainerPendingRow.closed_at.is_(None),
            )
            .order_by(TrainerPendingRow.asked_at.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return StoredPending(id=row.id, expires_at=row.expires_at, envelope=envelope_of(row))


async def close_pending(
    conn: AsyncConnection, space: Space, pending_id: UUID, *, how: str, now: datetime
) -> bool:
    """Close a waiting change with how it ended. False if it was closed already."""
    result = await conn.execute(
        update(TrainerPendingRow)
        .where(
            TrainerPendingRow.space == space,
            TrainerPendingRow.id == pending_id,
            TrainerPendingRow.closed_at.is_(None),
        )
        .values(closed_at=now, closed_as=how)
    )
    return _changed(result) == 1


async def rewrap_trainer(conn: AsyncConnection, keys: KeyRing) -> int:
    """Put every sealed row of the trainer under the space's current key version and
    return how many were changed. Nothing is opened (ADR 0005, rotation)."""
    changed = 0
    profiles = await conn.execute(
        select(TrainerProfileRow)
        .where(
            TrainerProfileRow.space == keys.space,
            TrainerProfileRow.key_version != keys.current_version,
        )
        .with_for_update()
    )
    for row in profiles:
        fresh = keys.rewrap(
            envelope_of(row),
            table=PROFILES_TABLE,
            record_id=profile_record(row.user_id, row.version),
        )
        await conn.execute(
            update(TrainerProfileRow)
            .where(
                TrainerProfileRow.space == keys.space,
                TrainerProfileRow.user_id == row.user_id,
                TrainerProfileRow.version == row.version,
            )
            .values(key_version=fresh.key_version, wrapped_key=fresh.wrapped_key)
        )
        changed += 1
    by_id: tuple[tuple[Any, str], ...] = (
        (TrainerMeasurementRow, MEASUREMENTS_TABLE),
        (TrainerPendingRow, PENDING_TABLE),
        (TrainerSetRow, SETS_TABLE),
        (TrainerAerobicRow, AEROBIC_TABLE),
    )
    for model, table in by_id:
        rows = await conn.execute(
            select(model)
            .where(model.space == keys.space, model.key_version != keys.current_version)
            .with_for_update()
        )
        for row in rows:
            fresh = keys.rewrap(envelope_of(row), table=table, record_id=str(row.id))
            await conn.execute(
                update(model)
                .where(model.space == keys.space, model.id == row.id)
                .values(key_version=fresh.key_version, wrapped_key=fresh.wrapped_key)
            )
            changed += 1
    return changed
