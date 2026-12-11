"""What was recorded in shadow mode, read for the owner (SPEC 5.2, PLAN M5b-4).

Everything here runs on a connection of one space's worker role and only reads.
"""

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from db.models import MailActionRow, MailDraftRow, MailMessageRow, MessageContentRow


@dataclass
class ShadowEntry:
    """One message and everything recorded for it in shadow mode."""

    mailbox_id: str
    provider_id: str
    last_at: datetime
    actions: list[str] = field(default_factory=list[str])
    labels: list[str] = field(default_factory=list[str])
    # The text of each reply that would have been drafted. None once it is not kept.
    drafts: list[str | None] = field(default_factory=list[str | None])
    # Of the message, while the copy holds it. Text written by other people.
    sender: str | None = None
    subject: str | None = None
    received_at: datetime | None = None


async def shadow_entries(conn: AsyncConnection, space: Space, *, limit: int) -> list[ShadowEntry]:
    """The messages something was recorded for in shadow mode, the latest first: the
    changes a tool or a rule would have made, and the replies it would have drafted."""
    found: dict[tuple[str, str], ShadowEntry] = {}

    def entry(mailbox_id: str, provider_id: str, at: datetime) -> ShadowEntry:
        known = found.setdefault(
            (mailbox_id, provider_id), ShadowEntry(mailbox_id, provider_id, at)
        )
        known.last_at = max(known.last_at, at)
        return known

    actions = await conn.execute(
        select(
            MailActionRow.mailbox_id,
            MailActionRow.provider_id,
            MailActionRow.action,
            MailActionRow.labels,
            MailActionRow.last_at,
        )
        .where(MailActionRow.space == space, MailActionRow.shadow.is_(True))
        .order_by(MailActionRow.last_at.desc(), MailActionRow.provider_id)
        # A message has a few rows at most. This is more than enough to fill the answer.
        .limit(limit * 6)
    )
    for row in actions:
        known = entry(row.mailbox_id, row.provider_id, row.last_at)
        if row.action not in known.actions:
            known.actions.append(row.action)
        known.labels.extend(label for label in row.labels if label not in known.labels)
    drafts = await conn.execute(
        select(
            MailDraftRow.mailbox_id,
            MailDraftRow.reply_to,
            MailDraftRow.last_at,
            MessageContentRow.content,
        )
        .outerjoin(
            MessageContentRow,
            and_(
                MessageContentRow.space == MailDraftRow.space,
                MessageContentRow.content_hash == MailDraftRow.body_hash,
            ),
        )
        .where(MailDraftRow.space == space, MailDraftRow.shadow.is_(True))
        .order_by(MailDraftRow.last_at.desc(), MailDraftRow.draft_key)
        .limit(limit)
    )
    for row in drafts:
        known = entry(row.mailbox_id, row.reply_to, row.last_at)
        known.drafts.append(None if row.content is None else bytes(row.content).decode())
    latest = sorted(found.values(), key=lambda e: (e.last_at, e.provider_id), reverse=True)
    latest = latest[:limit]
    for known in latest:
        message = (
            await conn.execute(
                select(
                    MailMessageRow.sender, MailMessageRow.subject, MailMessageRow.received_at
                ).where(
                    MailMessageRow.space == space,
                    MailMessageRow.mailbox_id == known.mailbox_id,
                    MailMessageRow.provider_id == known.provider_id,
                )
            )
        ).one_or_none()
        if message is not None:
            known.sender, known.subject, known.received_at = (
                message.sender,
                message.subject,
                message.received_at,
            )
    return latest
