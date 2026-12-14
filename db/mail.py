"""The stored copy of a mailbox and where its sync stands (SPEC 5.2).

Everything here runs on a connection of one space's worker role. `MailStore` is what the
sync in `core.mail.sync` writes through. Each of its steps is one transaction, and each is
an upsert or a mark, so a step that runs twice leaves the same rows.
"""

import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, Text, and_, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from core.domain.space import Space
from core.mail.models import DEFAULT_WINDOW_DAYS, MailAction, MessageMeta, SyncPhase, SyncState
from db.models import (
    MailActionRow,
    MailDraftRow,
    MailMessageRow,
    MailSendOrderRow,
    MailSendRow,
    MailSyncStateRow,
    MessageContentRow,
)

MESSAGES_TABLE = "mail_messages"
SYNC_STATE_TABLE = "mail_sync_state"
ACTIONS_TABLE = "mail_actions"


@dataclass(frozen=True)
class SyncSummary:
    """How the sync of a mailbox is doing, for the owner."""

    phase: SyncPhase
    last_run_at: datetime | None
    last_ok_at: datetime | None
    last_outcome: str | None
    last_detail: str | None
    # The server refused the credential, and the sync leaves the mailbox alone.
    refused: bool = False
    # How far back, in days, the mailbox has been copied from.
    window_days: int = DEFAULT_WINDOW_DAYS


def _own(space: Space, mailbox_id: str) -> ColumnElement[bool]:
    return and_(MailMessageRow.space == space, MailMessageRow.mailbox_id == mailbox_id)


def _changed(result: object) -> int:
    return result.rowcount if isinstance(result, CursorResult) else 0


async def load_state(conn: AsyncConnection, space: Space, mailbox_id: str) -> SyncState:
    """Where the sync of the mailbox stands. A mailbox never synced starts a full sync."""
    row = (
        await conn.execute(
            select(
                MailSyncStateRow.phase,
                MailSyncStateRow.cursor,
                MailSyncStateRow.page,
                MailSyncStateRow.full_started_at,
                MailSyncStateRow.window_days,
            ).where(MailSyncStateRow.space == space, MailSyncStateRow.mailbox_id == mailbox_id)
        )
    ).one_or_none()
    if row is None:
        return SyncState()
    return SyncState(
        phase=SyncPhase(row.phase),
        cursor=row.cursor,
        page=row.page,
        full_started_at=row.full_started_at,
        window_days=row.window_days,
    )


async def save_state(
    conn: AsyncConnection, space: Space, mailbox_id: str, state: SyncState
) -> None:
    position = {
        "phase": state.phase.value,
        "cursor": state.cursor,
        "page": state.page,
        "full_started_at": state.full_started_at,
        "window_days": state.window_days,
    }
    await conn.execute(
        insert(MailSyncStateRow)
        .values(space=space, mailbox_id=mailbox_id, **position)
        .on_conflict_do_update(
            index_elements=[MailSyncStateRow.space, MailSyncStateRow.mailbox_id], set_=position
        )
    )


async def record_run(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    *,
    outcome: str,
    ok: bool,
    detail: str | None = None,
) -> None:
    """Note how a run of the sync ended. The clock is the database's. Where the sync
    stands is not touched."""
    ran: dict[str, Any] = {
        "last_run_at": func.now(),
        "last_outcome": outcome,
        "last_detail": detail,
    }
    if ok:
        ran["last_ok_at"] = func.now()
    await conn.execute(
        insert(MailSyncStateRow)
        .values(space=space, mailbox_id=mailbox_id, phase=SyncPhase.FULL.value, **ran)
        .on_conflict_do_update(
            index_elements=[MailSyncStateRow.space, MailSyncStateRow.mailbox_id], set_=ran
        )
    )


async def sync_summaries(conn: AsyncConnection, space: Space) -> dict[str, SyncSummary]:
    rows = await conn.execute(
        select(
            MailSyncStateRow.mailbox_id,
            MailSyncStateRow.phase,
            MailSyncStateRow.last_run_at,
            MailSyncStateRow.last_ok_at,
            MailSyncStateRow.last_outcome,
            MailSyncStateRow.last_detail,
            MailSyncStateRow.refused_at,
            MailSyncStateRow.window_days,
        ).where(MailSyncStateRow.space == space)
    )
    return {
        row.mailbox_id: SyncSummary(
            phase=SyncPhase(row.phase),
            last_run_at=row.last_run_at,
            last_ok_at=row.last_ok_at,
            last_outcome=row.last_outcome,
            last_detail=row.last_detail,
            refused=row.refused_at is not None,
            window_days=row.window_days,
        )
        for row in rows
    }


async def is_refused(conn: AsyncConnection, space: Space, mailbox_id: str) -> bool:
    """Whether the server refused the mailbox's credential and nobody has had it checked
    since."""
    refused_at = await conn.scalar(
        select(MailSyncStateRow.refused_at).where(
            MailSyncStateRow.space == space, MailSyncStateRow.mailbox_id == mailbox_id
        )
    )
    return refused_at is not None


async def mark_refused(conn: AsyncConnection, space: Space, mailbox_id: str) -> bool:
    """Note that the server refuses the mailbox's credential. The clock is the database's.
    Returns False if that was noted already: the first refusal is the one that counts."""
    marked = await conn.execute(
        insert(MailSyncStateRow)
        .values(
            space=space, mailbox_id=mailbox_id, phase=SyncPhase.FULL.value, refused_at=func.now()
        )
        .on_conflict_do_update(
            index_elements=[MailSyncStateRow.space, MailSyncStateRow.mailbox_id],
            set_={"refused_at": func.now()},
            where=MailSyncStateRow.refused_at.is_(None),
        )
    )
    return _changed(marked) == 1


async def clear_refusal(conn: AsyncConnection, space: Space, mailbox_id: str) -> bool:
    """The server accepts the credential again. Returns whether a refusal was noted."""
    cleared = await conn.execute(
        update(MailSyncStateRow)
        .where(
            MailSyncStateRow.space == space,
            MailSyncStateRow.mailbox_id == mailbox_id,
            MailSyncStateRow.refused_at.is_not(None),
        )
        .values(refused_at=None)
    )
    return _changed(cleared) == 1


async def message_counts(conn: AsyncConnection, space: Space) -> dict[str, int]:
    """How many messages of each mailbox are kept and not gone."""
    rows = await conn.execute(
        select(MailMessageRow.mailbox_id, func.count())
        .where(MailMessageRow.space == space, MailMessageRow.gone_at.is_(None))
        .group_by(MailMessageRow.mailbox_id)
    )
    return {mailbox_id: count for mailbox_id, count in rows}


async def sender_check_counts(conn: AsyncConnection, space: Space) -> dict[str, dict[str, int]]:
    """For each mailbox, how many of its messages that are kept and not gone carry each
    verdict of the provider on their sender. Messages without one are not counted."""
    rows = await conn.execute(
        select(MailMessageRow.mailbox_id, MailMessageRow.sender_check, func.count())
        .where(
            MailMessageRow.space == space,
            MailMessageRow.gone_at.is_(None),
            MailMessageRow.sender_check.is_not(None),
        )
        .group_by(MailMessageRow.mailbox_id, MailMessageRow.sender_check)
    )
    counts: dict[str, dict[str, int]] = {}
    for mailbox_id, verdict, count in rows:
        counts.setdefault(mailbox_id, {})[str(verdict)] = count
    return counts


async def present_ids(conn: AsyncConnection, space: Space, mailbox_id: str) -> list[str]:
    """The provider's IDs of the mailbox's messages that are kept and not gone."""
    rows = await conn.execute(
        select(MailMessageRow.provider_id).where(
            _own(space, mailbox_id), MailMessageRow.gone_at.is_(None)
        )
    )
    return list(rows.scalars())


@dataclass(frozen=True)
class MessageFilter:
    """Which messages of the copy are wanted. Every condition that is given must hold."""

    # Each word must be found in the sender, the recipients, the subject or the snippet.
    # Upper and lower case count as the same.
    words: tuple[str, ...] = ()
    # Found in the sender.
    sender: str | None = None
    received_after: datetime | None = None
    received_before: datetime | None = None
    unread: bool | None = None
    in_inbox: bool | None = None
    in_sent: bool | None = None
    # Carried by the message, exactly as the provider writes it.
    label: str | None = None


_COLUMNS = (
    MailMessageRow.provider_id,
    MailMessageRow.thread_id,
    MailMessageRow.message_id,
    MailMessageRow.sender,
    MailMessageRow.recipients,
    MailMessageRow.subject,
    MailMessageRow.snippet,
    MailMessageRow.received_at,
    MailMessageRow.labels,
    MailMessageRow.in_inbox,
    MailMessageRow.in_sent,
    MailMessageRow.unread,
    MailMessageRow.size_bytes,
    MailMessageRow.sender_check,
)


def _meta(row: Any) -> MessageMeta:
    return MessageMeta(
        provider_id=row.provider_id,
        thread_id=row.thread_id,
        message_id=row.message_id,
        sender=row.sender,
        recipients=tuple(row.recipients),
        subject=row.subject,
        snippet=row.snippet,
        received_at=row.received_at,
        labels=tuple(row.labels),
        in_inbox=row.in_inbox,
        in_sent=row.in_sent,
        unread=row.unread,
        size_bytes=row.size_bytes,
        sender_check=row.sender_check,
    )


async def find_messages(
    conn: AsyncConnection, space: Space, mailbox_id: str, wanted: MessageFilter, *, limit: int
) -> list[MessageMeta]:
    """The newest messages of the copy that fit `wanted`, at most `limit`. Messages that
    are gone are not among them."""
    conditions: list[ColumnElement[bool]] = [
        _own(space, mailbox_id),
        MailMessageRow.gone_at.is_(None),
    ]
    recipients = func.array_to_string(MailMessageRow.recipients, " ", type_=Text)
    for word in wanted.words:
        # The word is text to look for, whatever is in it: a % or a _ stands for itself.
        conditions.append(
            or_(
                MailMessageRow.sender.icontains(word, autoescape=True),
                MailMessageRow.subject.icontains(word, autoescape=True),
                MailMessageRow.snippet.icontains(word, autoescape=True),
                recipients.icontains(word, autoescape=True),
            )
        )
    if wanted.sender is not None:
        conditions.append(MailMessageRow.sender.icontains(wanted.sender, autoescape=True))
    if wanted.received_after is not None:
        conditions.append(MailMessageRow.received_at > wanted.received_after)
    if wanted.received_before is not None:
        conditions.append(MailMessageRow.received_at < wanted.received_before)
    if wanted.unread is not None:
        conditions.append(MailMessageRow.unread.is_(wanted.unread))
    if wanted.in_inbox is not None:
        conditions.append(MailMessageRow.in_inbox.is_(wanted.in_inbox))
    if wanted.in_sent is not None:
        conditions.append(MailMessageRow.in_sent.is_(wanted.in_sent))
    if wanted.label is not None:
        conditions.append(MailMessageRow.labels.contains([wanted.label]))
    rows = await conn.execute(
        select(*_COLUMNS)
        .where(*conditions)
        # The ID settles the order of two messages of the same moment.
        .order_by(MailMessageRow.received_at.desc(), MailMessageRow.provider_id)
        .limit(limit)
    )
    return [_meta(row) for row in rows]


# For the modules that read the copy next to this one (the job tracker).
MESSAGE_COLUMNS = _COLUMNS
as_meta = _meta


async def get_message(
    conn: AsyncConnection, space: Space, mailbox_id: str, provider_id: str
) -> MessageMeta | None:
    """A message of the copy, or None if the copy holds none by this ID or it is gone."""
    rows = await conn.execute(
        select(*_COLUMNS).where(
            _own(space, mailbox_id),
            MailMessageRow.provider_id == provider_id,
            MailMessageRow.gone_at.is_(None),
        )
    )
    row = rows.first()
    return None if row is None else _meta(row)


async def labels_in_use(conn: AsyncConnection, space: Space, mailbox_id: str) -> list[str]:
    """Every label carried by a message of the copy that is not gone, in order."""
    label = func.unnest(MailMessageRow.labels).label("label")
    rows = await conn.execute(
        select(label)
        .where(_own(space, mailbox_id), MailMessageRow.gone_at.is_(None))
        .distinct()
        .order_by("label")
    )
    return list(rows.scalars())


async def record_action(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    provider_id: str,
    action: MailAction,
    *,
    labels: Sequence[str] = (),
    shadow: bool,
) -> None:
    """Note what a tool did to a message, or would have done. The same thing on the same
    message is noted once: asked for again, only the time of the last asking changes. The
    clock is the database's."""
    await conn.execute(
        insert(MailActionRow)
        .values(
            space=space,
            mailbox_id=mailbox_id,
            provider_id=provider_id,
            action=action.value,
            # In order and each once, so that the same labels are the same row.
            labels=sorted(set(labels)),
            shadow=shadow,
            last_at=func.now(),
        )
        .on_conflict_do_update(
            index_elements=[
                MailActionRow.space,
                MailActionRow.mailbox_id,
                MailActionRow.provider_id,
                MailActionRow.action,
                MailActionRow.labels,
                MailActionRow.shadow,
            ],
            set_={"last_at": func.now()},
        )
    )


async def label_given(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    provider_id: str,
    *,
    counting_shadow: bool,
) -> str | None:
    """The label a message was given last, or None if it was given none. This is for a
    mailbox that has folders and no labels, where the record of what the tools did is
    what keeps a message's label.

    Of several labels given in one call, the first by name. With `counting_shadow`, a
    label that was only recorded counts too: in shadow mode it is what tells where a
    message would be filed. Without it, only a label given outside shadow mode does."""
    query = select(MailActionRow.labels).where(
        MailActionRow.space == space,
        MailActionRow.mailbox_id == mailbox_id,
        MailActionRow.provider_id == provider_id,
        MailActionRow.action == MailAction.APPLY_LABELS.value,
    )
    if not counting_shadow:
        query = query.where(MailActionRow.shadow.is_(False))
    labels = (
        await conn.execute(
            query.order_by(MailActionRow.last_at.desc(), MailActionRow.labels).limit(1)
        )
    ).scalar_one_or_none()
    return labels[0] if labels else None


DRAFTS_TABLE = "mail_drafts"


@dataclass(frozen=True)
class DraftRecord:
    """What is on record about a draft that was to be put into a mailbox."""

    # The provider's ID of the draft. None while it is not known that the mailbox holds
    # it: an earlier call may have been cut off before it could say so.
    provider_draft_id: str | None


async def record_draft(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    *,
    reply_to: str,
    key: str,
    body: str,
    shadow: bool,
) -> None:
    """Write down a draft: the message it answers and its text. The same draft asked for
    again is the same row, and only the time it was last asked for moves. The text goes
    to `message_content`, where retention can delete it (PLAN G2).

    With `shadow` the draft was only recorded. Without it this says that the draft is to
    be in the mailbox, and `note_draft_made` says that it is."""
    content = body.encode()
    digest = hashlib.sha256(content).digest()
    await conn.execute(
        insert(MessageContentRow)
        .values(space=space, content_hash=digest, content=content)
        .on_conflict_do_nothing()
    )
    await conn.execute(
        insert(MailDraftRow)
        .values(
            space=space,
            mailbox_id=mailbox_id,
            draft_key=key,
            shadow=shadow,
            reply_to=reply_to,
            body_hash=digest,
            last_at=func.now(),
        )
        .on_conflict_do_update(
            index_elements=[
                MailDraftRow.space,
                MailDraftRow.mailbox_id,
                MailDraftRow.draft_key,
                MailDraftRow.shadow,
            ],
            set_={"last_at": func.now()},
        )
    )


async def draft_on_record(
    conn: AsyncConnection, space: Space, mailbox_id: str, key: str
) -> DraftRecord | None:
    """What is known about a draft that was to be put into the mailbox, or None if no
    call has got that far. A draft that was only recorded in shadow mode is not this."""
    row = (
        await conn.execute(
            select(MailDraftRow.provider_draft_id).where(
                MailDraftRow.space == space,
                MailDraftRow.mailbox_id == mailbox_id,
                MailDraftRow.draft_key == key,
                MailDraftRow.shadow.is_(False),
            )
        )
    ).one_or_none()
    return None if row is None else DraftRecord(provider_draft_id=row.provider_draft_id)


async def note_draft_made(
    conn: AsyncConnection, space: Space, mailbox_id: str, key: str, provider_draft_id: str
) -> None:
    """Write down that the mailbox holds the draft, and under which ID. An ID that is
    written down already stays: of two calls that each made the draft at the same
    moment, the first to say so is the one on record."""
    await conn.execute(
        update(MailDraftRow)
        .where(
            MailDraftRow.space == space,
            MailDraftRow.mailbox_id == mailbox_id,
            MailDraftRow.draft_key == key,
            MailDraftRow.shadow.is_(False),
            MailDraftRow.provider_draft_id.is_(None),
        )
        .values(provider_draft_id=provider_draft_id, last_at=func.now())
    )


SENDS_TABLE = "mail_sends"
# How far a send got. A send that stays `asked` is one nobody knows the end of.
ASKED = "asked"
SENT = "sent"
NOT_SENT = "not_sent"


@dataclass(frozen=True)
class DraftMade:
    """A draft the mailbox was given, as the record has it."""

    mailbox_id: str
    key: str
    # The provider's ID of the message it answers.
    reply_to: str
    body_hash: bytes
    provider_draft_id: str
    made_at: datetime
    # How far a send of it got, or None if the owner never asked for one.
    send_state: str | None


def _drafts_made(space: Space) -> Any:
    return (
        select(
            MailDraftRow.mailbox_id,
            MailDraftRow.draft_key,
            MailDraftRow.reply_to,
            MailDraftRow.body_hash,
            MailDraftRow.provider_draft_id,
            MailDraftRow.first_at,
            MailSendRow.state,
        )
        .outerjoin(
            MailSendRow,
            and_(
                MailSendRow.space == MailDraftRow.space,
                MailSendRow.mailbox_id == MailDraftRow.mailbox_id,
                MailSendRow.draft_key == MailDraftRow.draft_key,
            ),
        )
        .where(
            MailDraftRow.space == space,
            # A draft that was only recorded is not in a mailbox, and neither is one
            # the mailbox never said it took.
            MailDraftRow.shadow.is_(False),
            MailDraftRow.provider_draft_id.is_not(None),
        )
        .order_by(MailDraftRow.first_at.desc(), MailDraftRow.draft_key)
    )


def _made(row: Any) -> DraftMade:
    return DraftMade(
        mailbox_id=row.mailbox_id,
        key=row.draft_key,
        reply_to=row.reply_to,
        body_hash=bytes(row.body_hash),
        provider_draft_id=row.provider_draft_id,
        made_at=row.first_at,
        send_state=row.state,
    )


async def drafts_made(conn: AsyncConnection, space: Space, *, limit: int) -> list[DraftMade]:
    """The drafts the space's mailboxes were given, newest first."""
    return [_made(row) for row in await conn.execute(_drafts_made(space).limit(limit))]


async def drafts_called(
    conn: AsyncConnection, space: Space, start: str, *, limit: int
) -> list[DraftMade]:
    """The drafts whose key begins with `start`, which is in hexadecimal. A whole key
    names one draft."""
    rows = await conn.execute(
        _drafts_made(space).where(MailDraftRow.draft_key.startswith(start)).limit(limit)
    )
    return [_made(row) for row in rows]


async def draft_text(conn: AsyncConnection, space: Space, body_hash: bytes) -> str | None:
    """The text of a draft, or None once retention has deleted it."""
    content = await conn.scalar(
        select(MessageContentRow.content).where(
            MessageContentRow.space == space, MessageContentRow.content_hash == body_hash
        )
    )
    return None if content is None else bytes(content).decode()


async def order_send(
    conn: AsyncConnection, space: Space, key: str, *, seal: str, asked_by: str
) -> UUID:
    """Write down that the owner orders this draft sent, under the word for what he was
    shown. Only a connection of the space's gateway role can: it is how a worker knows
    that a request for a send came through the gateway, with the space's token."""
    order_id = uuid4()
    await conn.execute(
        insert(MailSendOrderRow).values(
            id=order_id, space=space, draft_key=key, seal=seal, asked_by=asked_by
        )
    )
    return order_id


def _open_orders(space: Space, key: str, seal: str, open_for: timedelta) -> Any:
    return (
        select(MailSendOrderRow.id, MailSendOrderRow.asked_by)
        .where(
            MailSendOrderRow.space == space,
            MailSendOrderRow.draft_key == key,
            MailSendOrderRow.seal == seal,
            MailSendOrderRow.used_at.is_(None),
            # By the database's own clock, which is the one that wrote `asked_at`.
            MailSendOrderRow.asked_at >= func.now() - open_for,
        )
        .order_by(MailSendOrderRow.asked_at.desc(), MailSendOrderRow.id)
        .limit(1)
    )


async def send_ordered(
    conn: AsyncConnection, space: Space, key: str, *, seal: str, open_for: timedelta
) -> bool:
    """Whether the owner ordered this draft sent under this seal no longer than `open_for`
    ago, in an order nothing has used yet."""
    return (await conn.execute(_open_orders(space, key, seal, open_for))).first() is not None


async def use_order(
    conn: AsyncConnection, space: Space, key: str, *, seal: str, open_for: timedelta
) -> str | None:
    """Use the owner's latest open order for this draft and seal, and say who gave it.
    None if there is none: then nothing may be sent. An order is used once, and of two
    callers at the same moment one gets it."""
    found = (
        await conn.execute(
            _open_orders(space, key, seal, open_for).with_for_update(skip_locked=True)
        )
    ).first()
    if found is None:
        return None
    used = await conn.execute(
        update(MailSendOrderRow)
        .where(MailSendOrderRow.id == found.id, MailSendOrderRow.used_at.is_(None))
        .values(used_at=func.now())
    )
    return str(found.asked_by) if _changed(used) else None


async def claim_send(
    conn: AsyncConnection, space: Space, mailbox_id: str, key: str, *, seal: str, asked_by: str
) -> bool:
    """Write down that the draft is about to be sent, under the word for what the owner
    approved. True for the one caller that may go on and ask the mailbox: for a draft
    that was never asked for, or one whose last send ended with nothing sent. False if a
    send of it is on record as done, or as begun with no end known."""
    begun = await conn.execute(
        insert(MailSendRow)
        .values(space=space, mailbox_id=mailbox_id, draft_key=key, seal=seal, asked_by=asked_by)
        .on_conflict_do_nothing()
    )
    if _changed(begun):
        return True
    again = await conn.execute(
        update(MailSendRow)
        .where(
            MailSendRow.space == space,
            MailSendRow.mailbox_id == mailbox_id,
            MailSendRow.draft_key == key,
            MailSendRow.state == NOT_SENT,
        )
        .values(state=ASKED, seal=seal, asked_by=asked_by, asked_at=func.now(), done_at=None)
    )
    return bool(_changed(again))


async def note_send(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    key: str,
    *,
    sent: bool,
    provider_message_id: str | None = None,
) -> None:
    """Write down how a send that was begun ended: the provider took the message, or it
    is certain that nothing went out."""
    await conn.execute(
        update(MailSendRow)
        .where(
            MailSendRow.space == space,
            MailSendRow.mailbox_id == mailbox_id,
            MailSendRow.draft_key == key,
            MailSendRow.state == ASKED,
        )
        .values(
            state=SENT if sent else NOT_SENT,
            done_at=func.now(),
            provider_message_id=provider_message_id if sent else None,
        )
    )


async def seen_since(
    conn: AsyncConnection, space: Space, mailbox_id: str, ids: Collection[str], since: datetime
) -> set[str]:
    if not ids:
        return set()
    rows = await conn.execute(
        select(MailMessageRow.provider_id).where(
            _own(space, mailbox_id),
            MailMessageRow.provider_id.in_(list(ids)),
            MailMessageRow.seen_at >= since,
        )
    )
    return set(rows.scalars())


async def known(
    conn: AsyncConnection, space: Space, mailbox_id: str, ids: Collection[str]
) -> set[str]:
    if not ids:
        return set()
    rows = await conn.execute(
        select(MailMessageRow.provider_id).where(
            _own(space, mailbox_id), MailMessageRow.provider_id.in_(list(ids))
        )
    )
    return set(rows.scalars())


async def put_message(
    conn: AsyncConnection, space: Space, mailbox_id: str, message: MessageMeta, *, now: datetime
) -> None:
    """Store a message, or refresh the one stored. A message that had been marked as gone
    and is found again is present again."""
    current = {
        "thread_id": message.thread_id,
        "message_id": message.message_id,
        "sender": message.sender,
        "recipients": list(message.recipients),
        "subject": message.subject,
        "snippet": message.snippet,
        "received_at": message.received_at,
        "labels": list(message.labels),
        "in_inbox": message.in_inbox,
        "in_sent": message.in_sent,
        "unread": message.unread,
        "size_bytes": message.size_bytes,
        "stamp": message.stamp,
        "sender_check": None if message.sender_check is None else message.sender_check.value,
        "seen_at": now,
    }
    await conn.execute(
        insert(MailMessageRow)
        .values(space=space, mailbox_id=mailbox_id, provider_id=message.provider_id, **current)
        .on_conflict_do_update(
            index_elements=[
                MailMessageRow.space,
                MailMessageRow.mailbox_id,
                MailMessageRow.provider_id,
            ],
            set_=current | {"gone_at": None},
        )
    )


async def mark_gone(
    conn: AsyncConnection, space: Space, mailbox_id: str, ids: Collection[str], *, now: datetime
) -> int:
    if not ids:
        return 0
    result = await conn.execute(
        update(MailMessageRow)
        .where(
            _own(space, mailbox_id),
            MailMessageRow.provider_id.in_(list(ids)),
            MailMessageRow.gone_at.is_(None),
        )
        .values(gone_at=now)
    )
    return _changed(result)


async def unchanged(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    stamps: Mapping[str, str],
    *,
    now: datetime,
) -> set[str]:
    """Which of these messages are stored, not gone, and carry this stamp. Each of them is
    marked as seen at `now`, in the same statement."""
    if not stamps:
        return set()
    rows = await conn.execute(
        update(MailMessageRow)
        .where(
            _own(space, mailbox_id),
            MailMessageRow.gone_at.is_(None),
            tuple_(MailMessageRow.provider_id, MailMessageRow.stamp).in_(list(stamps.items())),
        )
        .values(seen_at=now)
        .returning(MailMessageRow.provider_id)
    )
    return set(rows.scalars())


async def mark_unseen_gone(
    conn: AsyncConnection,
    space: Space,
    mailbox_id: str,
    *,
    received_since: datetime | None,
    seen_before: datetime,
    now: datetime,
) -> int:
    unseen = [
        _own(space, mailbox_id),
        MailMessageRow.gone_at.is_(None),
        MailMessageRow.seen_at < seen_before,
    ]
    if received_since is not None:
        unseen.append(MailMessageRow.received_at > received_since)
    result = await conn.execute(update(MailMessageRow).where(*unseen).values(gone_at=now))
    return _changed(result)


class MailStore:
    """The copy of one mailbox of one space. Implements `core.mail.sync.SyncStore`."""

    def __init__(self, engine: AsyncEngine, space: Space, mailbox_id: str) -> None:
        self._engine = engine
        self._space = space
        self._mailbox_id = mailbox_id

    async def load_state(self) -> SyncState:
        async with self._engine.connect() as conn:
            return await load_state(conn, self._space, self._mailbox_id)

    async def save_state(self, state: SyncState) -> None:
        async with self._engine.begin() as conn:
            await save_state(conn, self._space, self._mailbox_id, state)

    async def record_run(self, *, outcome: str, ok: bool, detail: str | None = None) -> None:
        async with self._engine.begin() as conn:
            await record_run(
                conn, self._space, self._mailbox_id, outcome=outcome, ok=ok, detail=detail
            )

    async def seen_since(self, ids: Collection[str], since: datetime) -> set[str]:
        async with self._engine.connect() as conn:
            return await seen_since(conn, self._space, self._mailbox_id, ids, since)

    async def known(self, ids: Collection[str]) -> set[str]:
        async with self._engine.connect() as conn:
            return await known(conn, self._space, self._mailbox_id, ids)

    async def put(self, message: MessageMeta, *, now: datetime) -> None:
        async with self._engine.begin() as conn:
            await put_message(conn, self._space, self._mailbox_id, message, now=now)

    async def mark_gone(self, ids: Collection[str], *, now: datetime) -> int:
        async with self._engine.begin() as conn:
            return await mark_gone(conn, self._space, self._mailbox_id, ids, now=now)

    async def unchanged(self, stamps: Mapping[str, str], *, now: datetime) -> set[str]:
        async with self._engine.begin() as conn:
            return await unchanged(conn, self._space, self._mailbox_id, stamps, now=now)

    async def is_refused(self) -> bool:
        async with self._engine.connect() as conn:
            return await is_refused(conn, self._space, self._mailbox_id)

    async def present_ids(self) -> list[str]:
        async with self._engine.connect() as conn:
            return await present_ids(conn, self._space, self._mailbox_id)

    async def mark_unseen_gone(
        self, *, received_since: datetime | None, seen_before: datetime, now: datetime
    ) -> int:
        async with self._engine.begin() as conn:
            return await mark_unseen_gone(
                conn,
                self._space,
                self._mailbox_id,
                received_since=received_since,
                seen_before=seen_before,
                now=now,
            )
