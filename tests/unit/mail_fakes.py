"""A mailbox and a store in memory, for tests of the sync that need no provider and no
database. The mailbox keeps a record of changes the way a provider does, and can forget
the older part of it."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from core.mail.models import Changes, Listing, MessageMeta, SyncState
from core.mail.provider import CursorExpiredError, MailError, PageExpiredError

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
    # False: a provider that keeps no record of changes, like plain IMAP. Its listing says
    # what state each message is in, and `changes` must never be called.
    follows_changes: bool = True
    # False: every message can get a new ID, as on an IMAP server (see `rename_all`).
    ids_last: bool = True
    # What `current_cursor` answers for a provider without a record of changes. It changes
    # when the provider starts to name its messages differently.
    naming: str = "names-1"
    # A page token is "<generation>:<offset>". `expire_pages` starts a new generation, and
    # a token of an older one is refused from then on.
    generation: int = 0
    # Refuse every page token, also the ones just handed out.
    refuse_all_pages: bool = False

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

    def rename_all(self) -> None:
        """Every message gets a new ID, as on an IMAP server whose folder was rebuilt. A
        record of changes that was being followed ends there."""
        self.naming = f"names-{int(self.naming.rpartition('-')[2]) + 1}"
        self.sequence += 1
        self.forgotten = self.sequence
        self.messages = {
            f"{pid}*": found.model_copy(update={"provider_id": f"{pid}*"})
            for pid, found in self.messages.items()
        }

    def expire_pages(self) -> None:
        """Every page token handed out so far stops working. New ones work."""
        self.generation += 1

    def _page(self, page: str | None) -> int:
        if page is None:
            return 0
        generation, _, offset = page.partition(":")
        if self.refuse_all_pages or int(generation) != self.generation:
            raise PageExpiredError("page token refused")
        return int(offset)

    def _next(self, rest: int, total: int) -> str | None:
        return f"{self.generation}:{rest}" if rest < total else None

    async def current_cursor(self) -> str:
        return str(self.sequence) if self.follows_changes else self.naming

    @staticmethod
    def stamp_of(found: MessageMeta) -> str:
        return f"{int(found.unread)}{int(found.in_inbox)}{int(found.in_sent)}"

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
        start = self._page(page)
        rest = start + self.page_size
        page_of = recent[start:rest]
        return Listing(
            ids=tuple(m.provider_id for m in page_of),
            stamps=() if self.follows_changes else tuple(self.stamp_of(m) for m in page_of),
            next_page=self._next(rest, len(recent)),
        )

    async def fetch(self, provider_id: str) -> MessageMeta | None:
        if self.fail_at_fetch is not None and len(self.fetched) + 1 == self.fail_at_fetch:
            self.fail_at_fetch = None
            raise self.failure or MailError("failed")
        self.fetched.append(provider_id)
        found = self.messages.get(provider_id)
        if found is None or self.follows_changes:
            return found
        return found.model_copy(update={"stamp": self.stamp_of(found)})

    async def changes(self, *, cursor: str, page: str | None) -> Changes:
        assert self.follows_changes, "a provider without a record of changes was asked for one"
        if int(cursor) < self.forgotten:
            raise CursorExpiredError("history is gone")
        records = [record for record in self.history if record[0] > int(cursor)]
        start = self._page(page)
        rest = start + self.page_size
        chunk = records[start:rest]
        changed = tuple(dict.fromkeys(pid for _, pid, deleted in chunk if not deleted))
        removed = tuple(dict.fromkeys(pid for _, pid, deleted in chunk if deleted))
        last = rest >= len(records)
        return Changes(
            changed=changed,
            removed=removed,
            next_page=self._next(rest, len(records)),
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

    async def unchanged(self, stamps: Mapping[str, str], *, now: datetime) -> set[str]:
        same = {
            pid
            for pid, stamp in stamps.items()
            if pid in self.rows
            and self.rows[pid].gone_at is None
            and self.rows[pid].message.stamp == stamp
        }
        for pid in same:
            self.rows[pid].seen_at = now
        return same

    async def mark_unseen_gone(
        self, *, received_since: datetime | None, seen_before: datetime, now: datetime
    ) -> int:
        unseen = [
            pid
            for pid, kept in self.rows.items()
            if kept.gone_at is None
            and (received_since is None or kept.message.received_at > received_since)
            and kept.seen_at < seen_before
        ]
        return await self.mark_gone(unseen, now=now)
