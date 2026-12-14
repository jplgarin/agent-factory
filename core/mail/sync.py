"""Keeping a copy of a mailbox's inbox and sent mail up to date (SPEC 5.2).

The same steps serve every provider. A sync is either looking at every message of the
window (the first time, or when the provider has lost track of changes) or following the
provider's record of changes. Each run does a bounded amount of work and stores where it
stands after every page, so a run that is cut off, by a limit or by an error, loses nothing
and repeats at most one page.

A provider that keeps no record of changes (`MailProvider.follows_changes` is false) is
kept up to date by looking at the window again, one pass after the other. Its listing
says what state each message is in, so a pass fetches only what is new or different, and
what a pass does not come across has left the copy.

Everything written is an upsert or a mark: running a step twice gives the same result.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from core.mail.models import DEFAULT_WINDOW_DAYS, MessageMeta, SyncPhase, SyncState
from core.mail.provider import (
    CursorExpiredError,
    MailProvider,
    MailUnavailableError,
    PageExpiredError,
)


@dataclass(frozen=True)
class SyncLimits:
    # How far back a full sync looks. The owner's own setting (AF_MAIL_WINDOW_DAYS):
    # what is older than this was never copied, so nothing can find it.
    window: timedelta = timedelta(days=DEFAULT_WINDOW_DAYS)
    # Messages fetched in one run before it stops at the end of the page it is on.
    max_fetches: int = 100
    # Pages of an incremental sync in one run. A page with nothing to fetch still counts.
    max_pages: int = 20


class SyncStore(Protocol):
    """Where the copy is kept. One mailbox of one space."""

    async def save_state(self, state: SyncState) -> None: ...

    async def seen_since(self, ids: Collection[str], since: datetime) -> set[str]:
        """Which of `ids` were stored or refreshed at or after `since`."""
        ...

    async def known(self, ids: Collection[str]) -> set[str]:
        """Which of `ids` are stored."""
        ...

    async def put(self, message: MessageMeta, *, now: datetime) -> None:
        """Store a message or refresh the one stored."""
        ...

    async def mark_gone(self, ids: Collection[str], *, now: datetime) -> int:
        """Record that these messages no longer exist. Returns how many were stored."""
        ...

    async def unchanged(self, stamps: Mapping[str, str], *, now: datetime) -> set[str]:
        """Which of these messages are stored, not gone, and carry this stamp. Each of them
        is marked as seen at `now`, as if it had been stored again."""
        ...

    async def mark_unseen_gone(
        self, *, received_since: datetime | None, seen_before: datetime, now: datetime
    ) -> int:
        """Record as gone every stored message received after `received_since` that a full
        sync did not come across: it has left the inbox and sent mail, or was deleted.
        Without `received_since`, every stored message it did not come across."""
        ...


@dataclass
class SyncReport:
    state: SyncState
    fetched: int = 0
    stored: int = 0
    gone: int = 0
    # The provider had lost track of changes, and a full sync was started again.
    resynced: bool = False
    # The copy was begun again because the owner asked to look further back.
    widened: bool = False
    # Times a listing was started again because the provider no longer took its page token.
    relisted: int = 0
    # There is more to do than one run may do. The next run continues.
    more: bool = False


def _wanted(message: MessageMeta) -> bool:
    return message.in_inbox or message.in_sent


async def _refresh(
    provider: MailProvider,
    store: SyncStore,
    ids: Collection[str],
    report: SyncReport,
    now: datetime,
    *,
    keep_known: bool,
) -> None:
    """Fetch each message as it is now and store it. A message that is neither in the
    inbox nor in sent mail is stored only if it already was: a draft or spam is not kept,
    and a message that was archived keeps its record with its new labels."""
    known = await store.known(ids) if keep_known else set[str]()
    for provider_id in ids:
        message = await provider.fetch(provider_id)
        report.fetched += 1
        if message is None:
            report.gone += await store.mark_gone([provider_id], now=now)
        elif _wanted(message) or provider_id in known:
            await store.put(message, now=now)
            report.stored += 1


async def _full_page(
    provider: MailProvider,
    store: SyncStore,
    state: SyncState,
    report: SyncReport,
    now: datetime,
    limits: SyncLimits,
) -> tuple[SyncState, bool]:
    """One page of a look at the whole window. Returns the new state and whether the
    mailbox is up to date with it."""
    if state.cursor is None or state.full_started_at is None:
        # The cursor is taken before the listing. What changes while the listing runs is
        # picked up by the incremental sync that follows.
        cursor = await provider.current_cursor()
        if state.cursor not in (None, cursor):
            # A pass begins and the provider no longer names the messages as it did.
            # Every one of them is new to the copy, and the old ones will not be found.
            # (With a record of changes a full sync always begins without a cursor.)
            report.resynced = True
        state = SyncState(
            phase=SyncPhase.FULL,
            cursor=cursor,
            full_started_at=now,
            window_days=limits.window.days,
        )
        await store.save_state(state)
    started = state.full_started_at or now
    # What this sync has seen is told apart by time. A clock that was set back between two
    # runs must not make a message look unseen, so nothing is stamped earlier than the start.
    now = max(now, started)
    listing = await provider.list_recent(since=started - limits.window, page=state.page)
    # After a run that was cut off in the middle of a page, only the rest is fetched.
    done = await store.seen_since(listing.ids, started)
    todo = [provider_id for provider_id in listing.ids if provider_id not in done]
    if listing.stamps:
        # The listing says what state each message is in. One that is stored in that
        # state is not fetched again.
        stamps = dict(zip(listing.ids, listing.stamps, strict=True))
        same = await store.unchanged({pid: stamps[pid] for pid in todo}, now=now)
        todo = [provider_id for provider_id in todo if provider_id not in same]
    await _refresh(provider, store, todo, report, now, keep_known=False)
    if listing.next_page is not None:
        return state.model_copy(update={"page": listing.next_page}), False
    # Where IDs last, a stored message outside the window still names a real message
    # and is followed again, so only the window is judged here. Where they do not, it
    # is either never looked at again (no record of changes) or may name nothing any
    # more (a folder numbered anew), and leaves the copy with everything else that this
    # look did not come across.
    report.gone += await store.mark_unseen_gone(
        received_since=started - limits.window if provider.ids_last else None,
        seen_before=started,
        now=now,
    )
    # With a record of changes, the run goes on to follow it. Without one, the mailbox
    # is up to date until the next pass.
    return SyncState(
        phase=SyncPhase.INCREMENTAL, cursor=state.cursor, window_days=state.window_days
    ), (not provider.follows_changes)


async def _incremental_page(
    provider: MailProvider, store: SyncStore, state: SyncState, report: SyncReport, now: datetime
) -> tuple[SyncState, bool]:
    """One page of changes. Returns the new state and whether the changes are caught up."""
    if state.cursor is None:  # pragma: no cover - an incremental state always has a cursor
        return SyncState(), False
    changes = await provider.changes(cursor=state.cursor, page=state.page)
    await _refresh(provider, store, changes.changed, report, now, keep_known=True)
    report.gone += await store.mark_gone(changes.removed, now=now)
    if changes.next_page is not None:
        return state.model_copy(update={"page": changes.next_page}), False
    return SyncState(
        phase=SyncPhase.INCREMENTAL,
        cursor=changes.cursor or state.cursor,
        window_days=state.window_days,
    ), True


async def sync_mailbox(
    provider: MailProvider,
    store: SyncStore,
    state: SyncState,
    *,
    now: datetime,
    limits: SyncLimits = SyncLimits(),
) -> SyncReport:
    """Do one run of a mailbox's sync from `state` and return where it stands.

    Errors of the provider are not caught here. Whatever was stored before one stays, and
    the state stored last says where the next run continues."""
    report = SyncReport(state=state)
    pages = 0
    if state.window_days < limits.window.days:
        # The owner asks for further back than this mailbox was copied from. What is
        # older was never in the copy, so nothing has ever looked at it: the mailbox is
        # copied again from the new day on. The rows already there are kept and
        # refreshed. Narrowing the window changes nothing and deletes nothing.
        state = SyncState()
        report.widened = True
    if (
        not provider.follows_changes
        and state.full_started_at is not None
        and await provider.current_cursor() != state.cursor
    ):
        # A pass is under way, and the provider has named its messages anew since it
        # began. Where the pass stood means nothing in the new naming: it begins again.
        state = SyncState(cursor=state.cursor)
    while True:
        if report.fetched >= limits.max_fetches or pages >= limits.max_pages:
            report.more = True
            break
        pages += 1
        try:
            if state.phase is SyncPhase.FULL or not provider.follows_changes:
                state, caught_up = await _full_page(provider, store, state, report, now, limits)
            else:
                state, caught_up = await _incremental_page(provider, store, state, report, now)
        except CursorExpiredError:
            # The safe resync: start over from a fresh cursor and look at everything.
            state, caught_up = SyncState(), False
            report.resynced = True
        except PageExpiredError:
            if state.page is None:
                # There was no page token to refuse. Starting again would ask the same.
                raise MailUnavailableError("a first page was refused") from None
            if report.relisted:
                # A token handed out since the listing was started again is refused too.
                # Starting again and again would look like work and never end.
                raise MailUnavailableError("page tokens keep being refused") from None
            # The listing starts again from its first page. A full sync keeps its start
            # time, so what it has already seen is not fetched a second time.
            state, caught_up = state.model_copy(update={"page": None}), False
            report.relisted += 1
        await store.save_state(state)
        report.state = state
        if caught_up:
            break
    return report
