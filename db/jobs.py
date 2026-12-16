"""The record of the job applications tracker (SPEC 5.4, PLAN M6).

Everything here runs on a connection of one space's worker role. A message is claimed
before the job reader is run for it, and the reading is stored under the task it was
claimed with. Linking a reading to an application and storing it happen in one
transaction that holds the space's lock, so two mailboxes never make the same application
twice.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Text, and_, cast, func, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from core.jobs.reading import JobEvent, Reading
from core.jobs.track import Known, Party, Status, company_key, role_key
from core.mail.models import MessageMeta
from db.mail import MESSAGE_COLUMNS, as_meta
from db.models import JobApplicationRow, JobMailRow, JobScanRow, MailMessageRow

WAITING, ASKED, READ, FAILED = "waiting", "asked", "read", "failed"
# How many messages of one application are looked at for who they were from and to.
MAX_PARTIES = 200
# One number per space for the lock that linking holds.
_LOCKS = {Space.PERSONAL: 5_400_001, Space.SYNAPTION: 5_400_002}


def _changed(result: object) -> int:
    return result.rowcount if isinstance(result, CursorResult) else 0


def _is(space: Space, mailbox_id: str, provider_id: str) -> Any:
    return and_(
        JobMailRow.space == space,
        JobMailRow.mailbox_id == mailbox_id,
        JobMailRow.provider_id == provider_id,
    )


async def scanned_until(
    conn: AsyncConnection, space: Space, mailbox_id: str
) -> tuple[datetime, str] | None:
    """The last message of the mailbox the tracker looked at, or None before the first."""
    row = (
        await conn.execute(
            select(JobScanRow.seen_until, JobScanRow.last_id).where(
                JobScanRow.space == space, JobScanRow.mailbox_id == mailbox_id
            )
        )
    ).one_or_none()
    return None if row is None else (row.seen_until, row.last_id)


async def not_yet_scanned(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    *,
    after: tuple[datetime, str] | None,
    since: datetime | None,
    limit: int,
) -> list[tuple[MessageMeta, datetime]]:
    """The next messages of the copy the tracker has not looked at, in the order the copy
    first saw them, each with that time. Wherever they are filed: an application from
    last spring is in no inbox."""
    conditions = [
        MailMessageRow.space == space,
        MailMessageRow.mailbox_id == mailbox_id,
        MailMessageRow.gone_at.is_(None),
    ]
    if after is not None:
        conditions.append(
            tuple_(MailMessageRow.first_seen_at, MailMessageRow.provider_id) > tuple_(*after)
        )
    if since is not None:
        conditions.append(MailMessageRow.received_at >= since)
    rows = await conn.execute(
        select(*MESSAGE_COLUMNS, MailMessageRow.first_seen_at)
        .where(*conditions)
        .order_by(MailMessageRow.first_seen_at, MailMessageRow.provider_id)
        .limit(limit)
    )
    return [(as_meta(row), row.first_seen_at) for row in rows]


async def note_scanned(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    until: tuple[datetime, str],
    candidates: Sequence[MessageMeta],
) -> int:
    """Write down which of the messages looked at may be about an application, and how
    far the look went. The answer is how many are new on the record."""
    added = 0
    for message in candidates:
        result = await conn.execute(
            insert(JobMailRow)
            .values(
                space=space,
                mailbox_id=mailbox_id,
                provider_id=message.provider_id,
                thread_id=message.thread_id,
                sent_by_owner=message.in_sent,
                occurred_at=message.received_at,
            )
            .on_conflict_do_nothing()
        )
        added += _changed(result)
    await conn.execute(
        insert(JobScanRow)
        .values(space=space, mailbox_id=mailbox_id, seen_until=until[0], last_id=until[1])
        .on_conflict_do_update(
            index_elements=["space", "mailbox_id"],
            set_={"seen_until": until[0], "last_id": until[1]},
        )
    )
    return added


async def to_read(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    *,
    again_before: datetime,
    max_attempts: int,
    limit: int,
) -> list[str]:
    """The messages the reader has still to be asked about, the oldest first: ones that
    wait, and ones whose attempt failed or never came back before `again_before`. Only
    messages the copy still holds."""
    again = and_(
        JobMailRow.state.in_([ASKED, FAILED]),
        JobMailRow.asked_at < again_before,
        JobMailRow.attempts < max_attempts,
    )
    rows = await conn.execute(
        select(JobMailRow.provider_id)
        .join(
            MailMessageRow,
            and_(
                MailMessageRow.space == JobMailRow.space,
                MailMessageRow.mailbox_id == JobMailRow.mailbox_id,
                MailMessageRow.provider_id == JobMailRow.provider_id,
            ),
        )
        .where(
            JobMailRow.space == space,
            JobMailRow.mailbox_id == mailbox_id,
            # A message that has left the mailbox cannot be read any more. It must not
            # stand at the head of the line for ever.
            MailMessageRow.gone_at.is_(None),
            or_(JobMailRow.state == WAITING, again),
        )
        .order_by(JobMailRow.occurred_at, JobMailRow.provider_id)
        .limit(limit)
    )
    return [row.provider_id for row in rows]


async def read_since(conn: AsyncConnection, space: Space, mailbox_id: str, since: datetime) -> int:
    """How many messages of the mailbox the reader was asked about since `since`."""
    count = await conn.scalar(
        select(func.count())
        .select_from(JobMailRow)
        .where(
            JobMailRow.space == space,
            JobMailRow.mailbox_id == mailbox_id,
            JobMailRow.asked_at >= since,
        )
    )
    return int(count or 0)


async def waiting_count(conn: AsyncConnection, space: Space) -> int:
    """How many messages of the space the reader has not been asked about yet."""
    count = await conn.scalar(
        select(func.count())
        .select_from(JobMailRow)
        .where(JobMailRow.space == space, JobMailRow.state.in_([WAITING, ASKED]))
    )
    return int(count or 0)


async def claim_mail(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    provider_id: str,
    task_id: UUID,
    *,
    cv_file: str | None,
) -> bool:
    """Write down that the reader is about to be asked about the message, under
    `task_id`. False if it was read already."""
    begun = await conn.execute(
        update(JobMailRow)
        .where(_is(space, mailbox_id, provider_id), JobMailRow.state != READ)
        .values(
            state=ASKED,
            attempts=JobMailRow.attempts + 1,
            task_id=task_id,
            asked_at=func.now(),
            decided_at=None,
            reason=None,
            cv_file=cv_file,
        )
    )
    return bool(_changed(begun))


async def fail_reading(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    provider_id: str,
    task_id: UUID,
    *,
    reason: str,
    counted: bool,
) -> bool:
    """Store that the attempt under `task_id` gave no reading. One that is not `counted`
    failed for a reason that is not the message's, and uses up no try."""
    stored = await conn.execute(
        update(JobMailRow)
        .where(
            _is(space, mailbox_id, provider_id),
            JobMailRow.state == ASKED,
            JobMailRow.task_id == task_id,
        )
        .values(
            state=FAILED,
            reason=reason,
            decided_at=func.now(),
            attempts=JobMailRow.attempts - (0 if counted else 1),
        )
    )
    return bool(_changed(stored))


async def lock_linking(conn: AsyncConnection, space: Space) -> None:
    """Hold the space's linking lock until the transaction ends."""
    await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCKS[space]})


async def awaited(
    conn: AsyncConnection, space: Space, mailbox_id: str, provider_id: str, task_id: UUID
) -> tuple[str | None, bool] | None:
    """The message's thread and whether the owner sent it, if it still waits for the
    reading of the attempt `task_id`. None otherwise."""
    row = (
        await conn.execute(
            select(JobMailRow.thread_id, JobMailRow.sent_by_owner).where(
                _is(space, mailbox_id, provider_id),
                JobMailRow.state == ASKED,
                JobMailRow.task_id == task_id,
            )
        )
    ).one_or_none()
    return None if row is None else (row.thread_id, row.sent_by_owner)


async def thread_application(
    conn: AsyncConnection, space: Space, mailbox_id: str, thread_id: str | None
) -> UUID | None:
    """The application another message of the same thread belongs to."""
    if thread_id is None:
        return None
    return await conn.scalar(
        select(JobMailRow.application_id)
        .where(
            JobMailRow.space == space,
            JobMailRow.mailbox_id == mailbox_id,
            JobMailRow.thread_id == thread_id,
            JobMailRow.application_id.is_not(None),
        )
        .order_by(JobMailRow.occurred_at)
        .limit(1)
    )


async def join_applications(
    conn: AsyncConnection, space: Space, kept: UUID, joined: Sequence[UUID]
) -> int:
    """Move the messages of `joined` onto `kept` and return how many moved. The
    applications they came from keep their row and are left without a message, which
    takes them off every list and out of the report (`tracked`).

    A status the owner set is carried over only when `kept` has none of its own and
    exactly one of the others has one; the caller decides that, since it is his word.

    The space is named here as everywhere in this file. Row level security holds the
    same line underneath, so this is the first of two and not the only one.
    """
    moved = await conn.execute(
        update(JobMailRow)
        .where(JobMailRow.space == space, JobMailRow.application_id.in_(list(joined)))
        .values(application_id=kept)
    )
    return moved.rowcount


async def carry_owner_status(
    conn: AsyncConnection, space: Space, kept: UUID, status: str, at: datetime
) -> None:
    """Give `kept` the status the owner set on an application that was joined into it.

    Whether it has one of its own is the caller's to check: when the owner said how two
    of them stand, which of the two he meant is his to say and nothing is joined.
    """
    await conn.execute(
        update(JobApplicationRow)
        .where(JobApplicationRow.space == space, JobApplicationRow.id == kept)
        .values(owner_status=status, owner_status_at=at)
    )


async def set_owner_status(
    conn: AsyncConnection,
    space: Space,
    id_prefix: str,
    status: Status | None,
    *,
    now: datetime,
) -> tuple[UUID | None, int]:
    """Write the status the owner gave one application, or clear it with None, and
    return which application it was. `id_prefix` is the start of an application's id, as
    the owner reads it off his list. The count says how many applications begin with it:
    nothing is written unless it is exactly one."""
    rows = await conn.execute(
        select(JobApplicationRow.id)
        .where(
            JobApplicationRow.space == space,
            cast(JobApplicationRow.id, Text).startswith(id_prefix.lower()),
        )
        .limit(2)
    )
    found = [row.id for row in rows]
    if len(found) != 1:
        return None, len(found)
    await conn.execute(
        update(JobApplicationRow)
        .where(JobApplicationRow.space == space, JobApplicationRow.id == found[0])
        .values(
            owner_status=None if status is None else status.value,
            owner_status_at=None if status is None else now,
        )
    )
    return found[0], 1


async def named_application(
    conn: AsyncConnection, space: Space, application_id: UUID
) -> tuple[str, str] | None:
    """The company and role of one application, as a model wrote them."""
    row = (
        await conn.execute(
            select(JobApplicationRow.company, JobApplicationRow.role).where(
                JobApplicationRow.space == space, JobApplicationRow.id == application_id
            )
        )
    ).first()
    return None if row is None else (row.company, row.role)


async def known_applications(conn: AsyncConnection, space: Space) -> list[Known]:
    """Every application on record, the first made first, with its company and role as
    they are compared today.

    The keys are worked out here and not stored: what names one employer changes as the
    way names are compared gets better, and a key written months ago would then send a
    message to an application of its own (docs/JOB_TRACKER.md).
    """
    rows = await conn.execute(
        select(JobApplicationRow.id, JobApplicationRow.company, JobApplicationRow.role)
        .where(JobApplicationRow.space == space)
        .order_by(JobApplicationRow.created_at, JobApplicationRow.id)
    )
    return [
        Known(id=row.id, company_key=company_key(row.company), role_key=role_key(row.role))
        for row in rows
    ]


async def parties_of(
    conn: AsyncConnection, space: Space, application_id: UUID, *, limit: int = MAX_PARTIES
) -> list[Party]:
    """Who the messages of an application were from and to, the earliest first. A
    message the copy no longer holds is left out."""
    rows = await conn.execute(
        select(MailMessageRow.sender, MailMessageRow.recipients, JobMailRow.sent_by_owner)
        .join(
            MailMessageRow,
            and_(
                MailMessageRow.space == JobMailRow.space,
                MailMessageRow.mailbox_id == JobMailRow.mailbox_id,
                MailMessageRow.provider_id == JobMailRow.provider_id,
            ),
        )
        .where(JobMailRow.space == space, JobMailRow.application_id == application_id)
        .order_by(JobMailRow.occurred_at, JobMailRow.provider_id)
        .limit(limit)
    )
    return [
        Party(sender=row.sender, recipients=tuple(row.recipients), sent_by_owner=row.sent_by_owner)
        for row in rows
    ]


async def add_application(
    conn: AsyncConnection,
    space: Space,
    application_id: UUID,
    *,
    company: str,
    role: str,
    needs_review: bool,
) -> None:
    await conn.execute(
        insert(JobApplicationRow).values(
            space=space,
            id=application_id,
            company=company,
            role=role,
            needs_review=needs_review,
        )
    )


async def touch_application(
    conn: AsyncConnection,
    space: Space,
    application_id: UUID,
    *,
    role: str,
    needs_review: bool,
) -> None:
    """Give an application the role a later message named, if it had none, and mark it
    for the owner if this message says so. A mark is never taken away here."""
    known = and_(JobApplicationRow.space == space, JobApplicationRow.id == application_id)
    if role:
        await conn.execute(
            update(JobApplicationRow).where(known, JobApplicationRow.role == "").values(role=role)
        )
    if needs_review:
        await conn.execute(update(JobApplicationRow).where(known).values(needs_review=True))


async def store_reading(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    provider_id: str,
    task_id: UUID,
    reading: Reading,
    *,
    application_id: UUID | None,
    needs_review: bool,
) -> bool:
    """Store what the reader said for the attempt `task_id`, with the application the
    message belongs to. False, and nothing is changed, if that attempt is not awaited."""
    stored = await conn.execute(
        update(JobMailRow)
        .where(
            _is(space, mailbox_id, provider_id),
            JobMailRow.state == ASKED,
            JobMailRow.task_id == task_id,
        )
        .values(
            state=READ,
            decided_at=func.now(),
            reason=None,
            is_job=reading.is_job_related,
            event=reading.event.value,
            company=reading.company,
            role=reading.role,
            location=reading.location,
            source=reading.source,
            contact=reading.contact,
            link=reading.link,
            reference=reading.reference,
            next_step=reading.next_step,
            deadline=reading.deadline,
            confidence=reading.confidence,
            application_id=application_id,
            needs_review=needs_review,
        )
    )
    return bool(_changed(stored))


@dataclass(frozen=True)
class JobMessage:
    """One message of the tracker as it was read. Every text is a model's words about
    mail, or text out of the mail itself."""

    mailbox_id: str
    provider_id: str
    event: JobEvent
    occurred_at: datetime
    sent_by_owner: bool
    company: str
    role: str
    location: str
    source: str
    contact: str
    link: str
    reference: str
    next_step: str
    deadline: date | None
    confidence: float
    cv_file: str | None
    needs_review: bool
    # What the message is called, while the copy holds it.
    subject: str | None


@dataclass(frozen=True)
class JobApplication:
    id: UUID
    company: str
    role: str
    needs_review: bool
    messages: tuple[JobMessage, ...]
    # What the owner said this application is, and when, if he has said anything.
    owner_status: Status | None = None
    owner_status_at: datetime | None = None


def _message(row: Any) -> JobMessage:
    return JobMessage(
        mailbox_id=row.mailbox_id,
        provider_id=row.provider_id,
        event=JobEvent(row.event),
        occurred_at=row.occurred_at,
        sent_by_owner=row.sent_by_owner,
        company=row.company or "",
        role=row.role or "",
        location=row.location or "",
        source=row.source or "",
        contact=row.contact or "",
        link=row.link or "",
        reference=row.reference or "",
        next_step=row.next_step or "",
        deadline=row.deadline,
        confidence=row.confidence,
        cv_file=row.cv_file,
        needs_review=row.needs_review,
        subject=row.subject,
    )


async def tracked(
    conn: AsyncConnection, space: Space
) -> tuple[list[JobApplication], list[JobMessage]]:
    """Everything the tracker holds: each application with its messages in the order
    they happened, and the job-related messages that belong to none (approaches)."""
    applications = await conn.execute(
        select(
            JobApplicationRow.id,
            JobApplicationRow.company,
            JobApplicationRow.role,
            JobApplicationRow.needs_review,
            JobApplicationRow.owner_status,
            JobApplicationRow.owner_status_at,
        )
        .where(JobApplicationRow.space == space)
        .order_by(JobApplicationRow.created_at, JobApplicationRow.id)
    )
    rows = await conn.execute(
        select(
            JobMailRow.mailbox_id,
            JobMailRow.provider_id,
            JobMailRow.event,
            JobMailRow.occurred_at,
            JobMailRow.sent_by_owner,
            JobMailRow.company,
            JobMailRow.role,
            JobMailRow.location,
            JobMailRow.source,
            JobMailRow.contact,
            JobMailRow.link,
            JobMailRow.reference,
            JobMailRow.next_step,
            JobMailRow.deadline,
            JobMailRow.confidence,
            JobMailRow.cv_file,
            JobMailRow.needs_review,
            JobMailRow.application_id,
            MailMessageRow.subject,
        )
        .outerjoin(
            MailMessageRow,
            and_(
                MailMessageRow.space == JobMailRow.space,
                MailMessageRow.mailbox_id == JobMailRow.mailbox_id,
                MailMessageRow.provider_id == JobMailRow.provider_id,
            ),
        )
        .where(JobMailRow.space == space, JobMailRow.state == READ, JobMailRow.is_job.is_(True))
        .order_by(JobMailRow.occurred_at, JobMailRow.provider_id)
    )
    of: dict[UUID, list[JobMessage]] = {}
    loose: list[JobMessage] = []
    for row in rows:
        if row.application_id is None:
            loose.append(_message(row))
        else:
            of.setdefault(row.application_id, []).append(_message(row))
    found = [
        JobApplication(
            id=row.id,
            company=row.company,
            role=row.role,
            needs_review=row.needs_review,
            messages=tuple(of.get(row.id, ())),
            owner_status=Status(row.owner_status) if row.owner_status else None,
            owner_status_at=row.owner_status_at,
        )
        for row in applications
    ]
    # An application whose every message turned out not to be about a job has none left.
    return [application for application in found if application.messages], loose
