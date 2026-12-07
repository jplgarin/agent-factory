"""A mailbox and a store in memory, for tests of the sync that need no provider and no
database. The mailbox keeps a record of changes the way a provider does, and can forget
the older part of it."""

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from core.mail.models import Changes, Listing, MessageMeta, SyncState
from core.mail.provider import CursorExpiredError, MailError

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def message(
    provider_id: str,
    *,
    days_old: float = 1,
    inbox: bool = True,
    sent: bool = False,
    unread: bool = True,
    labels: tuple[str, ...] = (),
) -> MessageMeta:
    return MessageMeta(
        provider_id=provider_id,
        thread_id=f"t-{provider_id}",
        message_id=f"<{provider_id}@mail.example>",
        sender="Sam Sender <sam@example.com>",
        recipients=("alex.example@example.com",),
        subject=f"Subject of {provider_id}",
        snippet=f"Snippet of {provider_id}",
        received_at=NOW - timedelta(days=days_old),
        labels=labels,
        in_inbox=inbox,
        in_sent=sent,
        unread=unread,
        size_bytes=2048,
    )


@dataclass
class FakeMailbox:
    """Implements `MailProvider`."""

    page_size: int = 2
    messages: dict[str, MessageMeta] = field(default_factory=dict[str, MessageMeta])
    # (sequence number, message ID, deleted for good)
    history: list[tuple[int, str, bool]] = field(default_factory=list[tuple[int, str, bool]])
    sequence: int = 100
    # History up to and including this number is forgotten.
    forgotten: int = 0
    fetched: list[str] = field(default_factory=list[str])
    listed: list[str | None] = field(default_factory=list[str | None])
    # Raise this at the given fetch, counted from 1.
    fail_at_fetch: int | None = None
    failure: MailError | None = None

    def _record(self, provider_id: str, *, deleted: bool = False) -> None:
        self.sequence += 1
        self.history.append((self.sequence, provider_id, deleted))

    def deliver(self, new: MessageMeta) -> None:
        self.messages[new.provider_id] = new
        self._record(new.provider_id)

    def change(self, provider_id: str, **update: object) -> None:
        self.messages[provider_id] = self.messages[provider_id].model_copy(update=update)
        self._record(provider_id)

    def delete(self, provider_id: str) -> None:
        del self.messages[provider_id]
        self._record(provider_id, deleted=True)

    def forget_history(self) -> None:
        self.forgotten = self.sequence

    async def current_cursor(self) -> str:
        return str(self.sequence)

    async def list_recent(self, *, since: datetime, page: str | None) -> Listing:
        self.listed.append(page)
        recent = sorted(
            (
                m
                for m in self.messages.values()
                if (m.in_inbox or m.in_sent) and m.received_at > since
            ),
            key=lambda m: m.received_at,
            reverse=True,
        )
        start = int(page or 0)
        rest = start + self.page_size
        return Listing(
            ids=tuple(m.provider_id for m in recent[start:rest]),
            next_page=str(rest) if rest < len(recent) else None,
        )

    async def fetch(self, provider_id: str) -> MessageMeta | None:
        if self.fail_at_fetch is not None and len(self.fetched) + 1 == self.fail_at_fetch:
            self.fail_at_fetch = None
            raise self.failure or MailError("failed")
        self.fetched.append(provider_id)
        return self.messages.get(provider_id)

    async def changes(self, *, cursor: str, page: str | None) -> Changes:
        if int(cursor) < self.forgotten:
            raise CursorExpiredError("history is gone")
        records = [record for record in self.history if record[0] > int(cursor)]
        start = int(page or 0)
        rest = start + self.page_size
        chunk = records[start:rest]
        changed = tuple(dict.fromkeys(pid for _, pid, deleted in chunk if not deleted))
        removed = tuple(dict.fromkeys(pid for _, pid, deleted in chunk if deleted))
        last = rest >= len(records)
        return Changes(
            changed=changed,
            removed=removed,
            next_page=None if last else str(rest),
            cursor=str(self.sequence) if last else None,
        )


@dataclass
class Kept:
    message: MessageMeta
    seen_at: datetime
    gone_at: datetime | None = None


@dataclass
class MemoryStore:
    """Implements `SyncStore`."""

    rows: dict[str, Kept] = field(default_factory=dict[str, Kept])
    states: list[SyncState] = field(default_factory=list[SyncState])

    def present(self) -> set[str]:
        return {pid for pid, kept in self.rows.items() if kept.gone_at is None}

    def gone(self) -> set[str]:
        return {pid for pid, kept in self.rows.items() if kept.gone_at is not None}

    async def save_state(self, state: SyncState) -> None:
        self.states.append(state)

    async def seen_since(self, ids: Collection[str], since: datetime) -> set[str]:
        return {pid for pid in ids if pid in self.rows and self.rows[pid].seen_at >= since}

    async def known(self, ids: Collection[str]) -> set[str]:
        return {pid for pid in ids if pid in self.rows}

    async def put(self, message: MessageMeta, *, now: datetime) -> None:
        self.rows[message.provider_id] = Kept(message, now)

    async def mark_gone(self, ids: Collection[str], *, now: datetime) -> int:
        marked = [pid for pid in ids if pid in self.rows and self.rows[pid].gone_at is None]
        for pid in marked:
            self.rows[pid].gone_at = now
        return len(marked)

    async def mark_unseen_gone(
        self, *, received_since: datetime, seen_before: datetime, now: datetime
    ) -> int:
        unseen = [
            pid
            for pid, kept in self.rows.items()
            if kept.gone_at is None
            and kept.message.received_at > received_since
            and kept.seen_at < seen_before
        ]
        return await self.mark_gone(unseen, now=now)
