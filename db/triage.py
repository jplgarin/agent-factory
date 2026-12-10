"""The record of what the email agent said about each message (SPEC 5.2).

Everything here runs on a connection of one space's worker role. A message is claimed
before the agent is run for it, and the answer is stored under the task it was claimed
with, so an answer that comes late for an attempt that was given up changes nothing.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from core.mail.triage import TriageState, Verdict
from db.models import MailMessageRow, MailTriageRow

TRIAGE_TABLE = "mail_triage"


@dataclass(frozen=True)
class TriageRecord:
    """One message and what is on record about sorting it, for the owner."""

    mailbox_id: str
    provider_id: str
    state: TriageState
    attempts: int
    reason: str | None
    verdict: Verdict | None
    asked_at: datetime
    decided_at: datetime | None
    # Of the message. Text written by other people.
    sender: str | None
    subject: str | None
    received_at: datetime | None
    # What the space's rules had done with it: nothing yet while `applied` is None.
    actions: tuple[str, ...] = ()
    applied: bool | None = None
    act_note: str | None = None


def _changed(result: object) -> int:
    return result.rowcount if isinstance(result, CursorResult) else 0


def _is(space: Space, mailbox_id: str, provider_id: str) -> Any:
    return and_(
        MailTriageRow.space == space,
        MailTriageRow.mailbox_id == mailbox_id,
        MailTriageRow.provider_id == provider_id,
    )


async def waiting(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    *,
    received_after: datetime,
    stale_before: datetime,
    retry_before: datetime,
    max_attempts: int,
    limit: int,
) -> list[str]:
    """The messages of the inbox the agent has still to be asked about, oldest first.

    That is a message received after `received_after` with nothing on record, one whose
    last attempt failed before `retry_before`, and one that was claimed before
    `stale_before` and never answered. A message that was tried `max_attempts` times is
    left as it is."""
    again = and_(
        MailTriageRow.attempts < max_attempts,
        or_(
            and_(
                MailTriageRow.state == TriageState.FAILED.value,
                MailTriageRow.decided_at < retry_before,
            ),
            and_(
                MailTriageRow.state == TriageState.ASKED.value,
                MailTriageRow.asked_at < stale_before,
            ),
        ),
    )
    rows = await conn.execute(
        select(MailMessageRow.provider_id)
        .outerjoin(
            MailTriageRow,
            and_(
                MailTriageRow.space == MailMessageRow.space,
                MailTriageRow.mailbox_id == MailMessageRow.mailbox_id,
                MailTriageRow.provider_id == MailMessageRow.provider_id,
            ),
        )
        .where(
            MailMessageRow.space == space,
            MailMessageRow.mailbox_id == mailbox_id,
            MailMessageRow.gone_at.is_(None),
            MailMessageRow.in_inbox.is_(True),
            MailMessageRow.in_sent.is_(False),
            MailMessageRow.received_at > received_after,
            or_(MailTriageRow.provider_id.is_(None), again),
        )
        .order_by(MailMessageRow.received_at, MailMessageRow.provider_id)
        .limit(limit)
    )
    return [row.provider_id for row in rows]


async def asked_since(conn: AsyncConnection, space: Space, mailbox_id: str, since: datetime) -> int:
    """How many messages of the mailbox the agent was asked about since `since`."""
    count = await conn.scalar(
        select(func.count())
        .select_from(MailTriageRow)
        .where(
            MailTriageRow.space == space,
            MailTriageRow.mailbox_id == mailbox_id,
            MailTriageRow.asked_at >= since,
        )
    )
    return int(count or 0)


async def claim(
    conn: AsyncConnection, space: Space, mailbox_id: str, provider_id: str, task_id: UUID
) -> bool:
    """Write down that the agent is about to be asked about the message, under
    `task_id`. False if the message has a verdict already or is being asked about."""
    begun = await conn.execute(
        insert(MailTriageRow)
        .values(space=space, mailbox_id=mailbox_id, provider_id=provider_id, task_id=task_id)
        .on_conflict_do_nothing()
    )
    if _changed(begun):
        return True
    again = await conn.execute(
        update(MailTriageRow)
        .where(
            _is(space, mailbox_id, provider_id),
            MailTriageRow.state.in_([TriageState.FAILED.value, TriageState.ASKED.value]),
            MailTriageRow.task_id != task_id,
        )
        .values(
            state=TriageState.ASKED.value,
            attempts=MailTriageRow.attempts + 1,
            task_id=task_id,
            reason=None,
            asked_at=func.now(),
            decided_at=None,
        )
    )
    return bool(_changed(again))


async def decide(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    provider_id: str,
    task_id: UUID,
    *,
    state: TriageState,
    verdict: Verdict | None = None,
    reason: str | None = None,
    counted: bool = True,
) -> bool:
    """Store how the attempt recorded under `task_id` ended. False, and nothing is
    changed, if the message is not waiting for that attempt any more. An attempt that
    is not `counted` failed for a reason that has nothing to do with the message, and
    does not use up one of its tries."""
    stored = await conn.execute(
        update(MailTriageRow)
        .where(
            _is(space, mailbox_id, provider_id),
            MailTriageRow.state == TriageState.ASKED.value,
            MailTriageRow.task_id == task_id,
        )
        .values(
            state=state.value,
            attempts=MailTriageRow.attempts - (0 if counted else 1),
            category=None if verdict is None else verdict.category.value,
            priority=None if verdict is None else verdict.priority,
            needs_reply=None if verdict is None else verdict.needs_reply,
            summary=None if verdict is None else verdict.summary,
            confidence=None if verdict is None else verdict.confidence,
            reason=reason,
            decided_at=func.now(),
        )
    )
    return bool(_changed(stored))


async def to_act_on(
    conn: AsyncConnection, space: Space, mailbox_id: str, *, max_tries: int, limit: int
) -> list[tuple[str, Verdict]]:
    """The sorted messages of the mailbox whose rules have still to be applied, the
    first sorted first. One that failed `max_tries` times is left as it is."""
    rows = await conn.execute(
        select(
            MailTriageRow.provider_id,
            MailTriageRow.category,
            MailTriageRow.priority,
            MailTriageRow.needs_reply,
            MailTriageRow.summary,
            MailTriageRow.confidence,
        )
        .where(
            MailTriageRow.space == space,
            MailTriageRow.mailbox_id == mailbox_id,
            MailTriageRow.state == TriageState.SORTED.value,
            MailTriageRow.acted_at.is_(None),
            MailTriageRow.act_tries < max_tries,
        )
        .order_by(MailTriageRow.decided_at, MailTriageRow.provider_id)
        .limit(limit)
    )
    return [
        (
            row.provider_id,
            Verdict(
                category=row.category,
                priority=row.priority,
                needs_reply=row.needs_reply,
                summary=row.summary,
                confidence=row.confidence,
            ),
        )
        for row in rows
    ]


async def note_acted(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    provider_id: str,
    *,
    actions: Sequence[str],
    applied: bool,
    note: str | None = None,
) -> bool:
    """Write down that the rules were applied to the message, once. False if that was
    on record already."""
    stored = await conn.execute(
        update(MailTriageRow)
        .where(
            _is(space, mailbox_id, provider_id),
            MailTriageRow.state == TriageState.SORTED.value,
            MailTriageRow.acted_at.is_(None),
        )
        .values(acted_at=func.now(), actions=list(actions), applied=applied, act_note=note)
    )
    return bool(_changed(stored))


async def note_act_failed(
    conn: AsyncConnection, space: Space, mailbox_id: str, provider_id: str, *, note: str
) -> None:
    """Write down that applying the rules to the message did not work this time."""
    await conn.execute(
        update(MailTriageRow)
        .where(_is(space, mailbox_id, provider_id), MailTriageRow.acted_at.is_(None))
        .values(act_tries=MailTriageRow.act_tries + 1, act_note=note)
    )


def _record(row: Any) -> TriageRecord:
    verdict = (
        None
        if row.category is None
        else Verdict(
            category=row.category,
            priority=row.priority,
            needs_reply=row.needs_reply,
            summary=row.summary,
            confidence=row.confidence,
        )
    )
    return TriageRecord(
        mailbox_id=row.mailbox_id,
        provider_id=row.provider_id,
        state=TriageState(row.state),
        attempts=row.attempts,
        reason=row.reason,
        verdict=verdict,
        asked_at=row.asked_at,
        decided_at=row.decided_at,
        sender=row.sender,
        subject=row.subject,
        received_at=row.received_at,
        actions=tuple(row.actions),
        applied=row.applied,
        act_note=row.act_note,
    )


async def records(
    conn: AsyncConnection, space: Space, *, limit: int, since: datetime | None = None
) -> list[TriageRecord]:
    """What is on record about the space's messages, the latest asked about first, each
    with who its message is from and what it is called while the copy holds it."""
    conditions = [MailTriageRow.space == space]
    if since is not None:
        conditions.append(MailTriageRow.asked_at >= since)
    rows = await conn.execute(
        select(
            MailTriageRow.mailbox_id,
            MailTriageRow.provider_id,
            MailTriageRow.state,
            MailTriageRow.attempts,
            MailTriageRow.reason,
            MailTriageRow.category,
            MailTriageRow.priority,
            MailTriageRow.needs_reply,
            MailTriageRow.summary,
            MailTriageRow.confidence,
            MailTriageRow.asked_at,
            MailTriageRow.decided_at,
            MailTriageRow.actions,
            MailTriageRow.applied,
            MailTriageRow.act_note,
            MailMessageRow.sender,
            MailMessageRow.subject,
            MailMessageRow.received_at,
        )
        .outerjoin(
            MailMessageRow,
            and_(
                MailMessageRow.space == MailTriageRow.space,
                MailMessageRow.mailbox_id == MailTriageRow.mailbox_id,
                MailMessageRow.provider_id == MailTriageRow.provider_id,
            ),
        )
        .where(*conditions)
        .order_by(MailTriageRow.asked_at.desc(), MailTriageRow.provider_id)
        .limit(limit)
    )
    return [_record(row) for row in rows]
