"""Following a mail server's record of changes over IMAP (RFC 7162, SPEC 3), against an IMAP
server on a local socket that numbers its changes the way Apple's does.

A mailbox on such a server is copied once and then asked what changed. Its copy keeps the
messages that grow older than the first 30 days. A server that keeps no such record, or
that announces one and does not answer for it, is kept up to date by passes instead.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from imapclient import IMAPClient

from core.mail.models import SyncPhase, SyncState
from core.mail.provider import CursorExpiredError, MailUnavailableError, PageExpiredError
from core.mail.sync import SyncLimits, SyncReport, sync_mailbox
from integrations.mail.imap import (
    MAX_UID_SET_CHARS,
    FolderStatus,
    ImapAccount,
    ImapProvider,
    ImapServer,
    ImapSession,
    followed_cursor,
    parse_followed,
    sent_key,
    uid_sets,
)
from tests.fixtures.imap_fake import (
    LOGIN,
    NOW,
    PASSWORD,
    READING,
    SENT,
    WITHOUT_RECORD,
    FakeImap,
    plain_connect,
)
from tests.unit.mail_fakes import MemoryStore

SENT_KEY = sent_key(SENT)
# What a run that finds nothing changed may send: the login and where the folders stand.
QUIET = {"CAPABILITY", "LOGIN", "LIST", "STATUS", "LOGOUT"}


@pytest.fixture
def fake() -> Iterator[FakeImap]:
    with FakeImap() as server:
        yield server


class Asked:
    """Counts how often the provider asked what the copy holds."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.times = 0

    async def __call__(self) -> set[str]:
        self.times += 1
        return self.store.present()


@asynccontextmanager
async def following(
    fake: FakeImap, store: MemoryStore, *, known: bool = True, **sizes: int
) -> AsyncIterator[tuple[ImapProvider, Asked]]:
    held = ImapAccount(ImapServer("127.0.0.1", fake.port), LOGIN, PASSWORD)
    asked = Asked(store)
    provider = ImapProvider(
        ImapSession(held, plain_connect()), known=asked if known else None, **sizes
    )
    try:
        yield provider, asked
    finally:
        await provider.close()


async def run(
    fake: FakeImap,
    store: MemoryStore,
    *,
    now: datetime = NOW,
    max_fetches: int = 100,
    **how: Any,
) -> SyncReport:
    """One run of the sync from where the store stands, as the worker makes it: on a
    connection of its own, logged in before the sync begins."""
    state = store.states[-1] if store.states else SyncState()
    async with following(fake, store, **how) as (provider, _):
        await provider.prepare()
        limits = SyncLimits(max_fetches=max_fetches)
        return await sync_mailbox(provider, store, state, now=now, limits=limits)


def since(fake: FakeImap, mark: int) -> list[str]:
    return fake.commands[mark:]


def verbs(commands: list[str]) -> set[str]:
    return {" ".join(c.split(" ")[: 2 if c.startswith("UID ") else 1]) for c in commands}


def headers_read(commands: list[str]) -> int:
    return sum(1 for command in commands if "BODY" in command)


def looked_for_kept(commands: list[str]) -> list[str]:
    """The searches for kept messages by their UIDs, which are made when one has left. The
    search for what arrived is by UID too, and ends with `:*`."""
    return [c for c in commands if c.startswith("UID SEARCH UID") and not c.endswith(":*")]


# Which way a mailbox is kept up to date


async def test_a_server_that_numbers_its_changes_is_followed(fake: FakeImap) -> None:
    fake.deliver()
    fake.deliver(SENT)
    async with following(fake, MemoryStore()) as (provider, _):
        # Nobody knows before the login.
        assert provider.follows_changes is False
        await provider.prepare()
        assert provider.follows_changes is True
        assert provider.ids_last is False
        assert (await provider.facts()).follows is True
        # Where each folder stands: its numbering, the number of its last change, the
        # next UID and how many messages it holds.
        assert await provider.current_cursor() == f"inbox.7.101.2.1;{SENT_KEY}.9.101.2.1"
    assert fake.count("STATUS") == 2
    assert 'STATUS "INBOX" (UIDVALIDITY UIDNEXT MESSAGES HIGHESTMODSEQ)' in fake.commands


async def test_following_takes_a_way_to_ask_what_the_copy_holds(fake: FakeImap) -> None:
    async with following(fake, MemoryStore(), known=False) as (provider, _):
        await provider.prepare()
        assert provider.follows_changes is False
        assert await provider.current_cursor() == f"inbox.7;{SENT_KEY}.9"
        with pytest.raises(MailUnavailableError, match="no record of changes"):
            await provider.changes(cursor="inbox.7.100.1.0", page=None)


async def test_a_server_without_the_record_is_kept_up_to_date_by_passes() -> None:
    with FakeImap(after_login=WITHOUT_RECORD) as fake:
        fake.deliver()
        store = MemoryStore()
        async with following(fake, store) as (provider, _):
            await provider.prepare()
            assert provider.follows_changes is False
            assert (await provider.facts()).follows is False
        report = await run(fake, store)
        assert report.state == SyncState(
            phase=SyncPhase.INCREMENTAL, cursor=f"inbox.7;{SENT_KEY}.9"
        )
        # It is not even asked where it stands: it would not understand the question.
        assert fake.count("STATUS") == 0


@pytest.mark.parametrize(
    "server",
    [
        # It announces the record and refuses to say where a folder stands in it.
        {"status_refuses_modseq": True},
        # RFC 7162: a folder for which the server keeps no numbers answers 0.
        {"unnumbered": {"INBOX"}},
        {"unnumbered": {SENT}},
    ],
)
async def test_a_record_that_cannot_be_asked_for_both_folders_is_not_followed(
    server: dict[str, Any],
) -> None:
    with FakeImap(**server) as fake:
        fake.deliver()
        fake.deliver(SENT)
        store = MemoryStore()
        first = await run(fake, store)
        assert (first.fetched, first.state.cursor) == (2, f"inbox.7;{SENT_KEY}.9")
        # And the passes work as they did.
        fake.deliver()
        second = await run(fake, store, now=NOW + timedelta(minutes=5))
        assert (second.fetched, second.resynced) == (1, False)
        assert not any("MODSEQ " in command for command in fake.commands if "SEARCH" in command)


async def test_a_connection_that_breaks_while_asking_where_a_folder_stands_is_no_answer(
    fake: FakeImap,
) -> None:
    """Not "this server keeps no record". The run ends, and the next one asks again."""
    fake.deliver()
    fake.drop_at = "STATUS"
    async with following(fake, MemoryStore()) as (provider, _):
        with pytest.raises(MailUnavailableError, match="no answer"):
            await provider.prepare()
    fake.drop_at = None
    async with following(fake, MemoryStore()) as (provider, _):
        await provider.prepare()
        assert provider.follows_changes is True


async def test_an_answer_that_leaves_a_number_out_is_not_followed(
    fake: FakeImap, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        IMAPClient, "folder_status", lambda *_, **__: {b"MESSAGES": 1, b"UIDNEXT": 2}
    )
    async with following(fake, MemoryStore()) as (provider, _):
        await provider.prepare()
        assert provider.follows_changes is False
        assert await provider.current_cursor() == f"inbox.7;{SENT_KEY}.9"


async def test_what_changed_cannot_be_asked_of_a_server_that_keeps_no_record() -> None:
    with FakeImap(after_login=WITHOUT_RECORD) as fake:
        async with following(fake, MemoryStore()) as (provider, _):
            await provider.prepare()
            with pytest.raises(CursorExpiredError, match="no record of changes"):
                await provider.changes(cursor=f"inbox.7.100.1.0;{SENT_KEY}.9.100.1.0", page=None)


# Following


async def test_the_first_copy_is_followed_by_asking_what_changed(fake: FakeImap) -> None:
    old = fake.deliver(days_old=45)
    kept = [fake.deliver(days_old=days) for days in (20, 2, 1)]
    sent = fake.deliver(SENT)
    store = MemoryStore()

    first = await run(fake, store)
    assert (first.fetched, first.stored, first.gone, first.more) == (4, 4, 0, False)
    assert store.present() == {*(f"inbox.7.{uid}" for uid in kept), f"{SENT_KEY}.9.{sent}"}
    # The cursor is where the folders stood before the listing began.
    assert first.state == SyncState(
        phase=SyncPhase.INCREMENTAL, cursor=f"inbox.7.104.5.4;{SENT_KEY}.9.101.2.1"
    )

    # Nothing changed: the run asks where the two folders stand, and that is all.
    mark = len(fake.commands)
    async with following(fake, store) as (provider, asked):
        await provider.prepare()
        quiet = await sync_mailbox(provider, store, store.states[-1], now=NOW)
    assert (quiet.fetched, quiet.gone, quiet.resynced) == (0, 0, False)
    assert verbs(since(fake, mark)) == QUIET
    assert asked.times == 0

    # Read in another mail program, deleted there, a new one arrived, and an old message
    # that was never copied was touched too.
    fake.flag("INBOX", kept[1], "\\Seen")
    fake.remove("INBOX", kept[2])
    new = fake.deliver(days_old=0.01)
    fake.flag("INBOX", old, "\\Seen")
    mark = len(fake.commands)
    third = await run(fake, store, now=NOW + timedelta(minutes=5))
    assert (third.fetched, third.stored, third.gone) == (2, 2, 1)
    assert store.rows[f"inbox.7.{kept[1]}"].message.unread is False
    assert store.gone() == {f"inbox.7.{kept[2]}"}
    assert f"inbox.7.{new}" in store.present()
    # The old message is not copied because somebody touched it.
    assert f"inbox.7.{old}" not in store.rows
    assert headers_read(since(fake, mark)) == 2
    assert f"UID SEARCH MODSEQ {104 + 1}" in since(fake, mark)
    assert third.state.cursor == f"inbox.7.108.6.4;{SENT_KEY}.9.101.2.1"
    assert fake.verbs() <= READING


async def test_a_message_that_grows_older_than_the_window_stays_in_the_copy(
    fake: FakeImap,
) -> None:
    """The point of following: the copy knows what happens to a message for as long as it
    exists, so it has no reason to let go of one that is still there."""
    aging = fake.deliver(days_old=29)
    fake.deliver(days_old=1)
    store = MemoryStore()
    await run(fake, store)
    later = NOW + timedelta(days=15)
    report = await run(fake, store, now=later)
    assert (report.fetched, report.gone) == (0, 0)
    assert f"inbox.7.{aging}" in store.present()
    # And it is still followed: read on a phone six weeks after it arrived.
    fake.flag("INBOX", aging, "\\Seen")
    await run(fake, store, now=later + timedelta(minutes=5))
    assert store.rows[f"inbox.7.{aging}"].message.unread is False


async def test_a_message_that_left_is_found_by_the_count_whatever_the_server_numbers() -> None:
    """Not every server gives a removal a number of change. That a message left shows in
    how many there are: fewer than before, with the new ones counted in."""
    with FakeImap(removal_is_numbered=False) as fake:
        kept = [fake.deliver(days_old=days) for days in (3, 2, 1)]
        store = MemoryStore()
        await run(fake, store)
        fake.remove("INBOX", kept[0])
        mark = len(fake.commands)
        report = await run(fake, store, now=NOW + timedelta(minutes=5))
        assert (report.fetched, report.gone) == (0, 1)
        assert store.gone() == {f"inbox.7.{kept[0]}"}
        # The kept messages were looked for, as one set.
        assert "UID SEARCH UID 1:3" in since(fake, mark)
        # One left and one arrived: the count is what it was, and still it is found.
        fake.remove("INBOX", kept[1])
        fake.deliver(days_old=0.01)
        both = await run(fake, store, now=NOW + timedelta(minutes=10))
        assert (both.fetched, both.gone) == (1, 1)


async def test_a_removal_of_something_never_copied_marks_nothing(fake: FakeImap) -> None:
    old = fake.deliver(days_old=45)
    fake.deliver(days_old=1)
    store = MemoryStore()
    await run(fake, store)
    fake.remove("INBOX", old)
    async with following(fake, store) as (provider, asked):
        await provider.prepare()
        report = await sync_mailbox(provider, store, store.states[-1], now=NOW)
    assert (report.fetched, report.gone) == (0, 0)
    assert store.gone() == set()
    # What the copy holds was asked once, to see whether one of its messages had left.
    assert asked.times == 1


async def test_changes_in_both_folders_are_reported_one_folder_after_the_other(
    fake: FakeImap,
) -> None:
    fake.deliver()
    fake.deliver(SENT)
    store = MemoryStore()
    await run(fake, store)
    new_in = fake.deliver(days_old=0.01)
    new_sent = fake.deliver(SENT, days_old=0.01)
    async with following(fake, store) as (provider, _):
        await provider.prepare()
        cursor = store.states[-1].cursor or ""
        first = await provider.changes(cursor=cursor, page=None)
        target = f"inbox.7.102.3.2;{SENT_KEY}.9.102.3.2"
        assert first.changed == (f"inbox.7.{new_in}",)
        # The cursor moves when all of it has been reported, and not before.
        assert (first.next_page, first.cursor) == (f"{SENT_KEY}:|{target}", None)
        second = await provider.changes(cursor=cursor, page=first.next_page)
        assert second.changed == (f"{SENT_KEY}.9.{new_sent}",)
        assert (second.next_page, second.cursor) == (None, target)


async def test_many_changes_are_reported_in_pages_and_continue_in_the_next_run(
    fake: FakeImap,
) -> None:
    fake.deliver()
    store = MemoryStore()
    await run(fake, store)
    arrived = [fake.deliver(days_old=0.01) for _ in range(7)]
    mark = len(fake.commands)
    first = await run(fake, store, now=NOW + timedelta(minutes=5), max_fetches=3, changes_size=2)
    # Two pages of two: the limit of three is reached on the second, which is finished.
    assert (first.fetched, first.more) == (4, True)
    assert first.state.page == f"inbox:{arrived[3]}|inbox.7.108.9.8;{SENT_KEY}.9.100.1.0"
    # Where the sync stands has not moved: a run that is cut off loses nothing.
    assert first.state.cursor == f"inbox.7.101.2.1;{SENT_KEY}.9.100.1.0"

    # One more arrives before the next run. The run takes it along, and still ends at
    # the place the first run was heading for.
    late = fake.deliver(days_old=0.01)
    second = await run(fake, store, now=NOW + timedelta(minutes=6), changes_size=2)
    assert (second.fetched, second.more) == (4, False)
    assert second.state == SyncState(
        phase=SyncPhase.INCREMENTAL, cursor=f"inbox.7.108.9.8;{SENT_KEY}.9.100.1.0"
    )
    # Each of the eight was read once.
    assert headers_read(since(fake, mark)) == 8
    assert store.present() == {"inbox.7.1", *(f"inbox.7.{uid}" for uid in [*arrived, late])}
    # The late one lies beyond that place, so the round after reads it once more. Storing
    # a message twice changes nothing.
    third = await run(fake, store, now=NOW + timedelta(minutes=10))
    assert (third.fetched, third.gone) == (1, 0)
    assert third.state.cursor == f"inbox.7.109.10.9;{SENT_KEY}.9.100.1.0"


async def test_what_the_copy_holds_is_asked_only_when_something_changed(fake: FakeImap) -> None:
    fake.deliver()
    store = MemoryStore()
    await run(fake, store)
    async with following(fake, store) as (provider, asked):
        await provider.prepare()
        await sync_mailbox(provider, store, store.states[-1], now=NOW)
        assert asked.times == 0
    fake.deliver(days_old=0.01)
    mark = len(fake.commands)
    async with following(fake, store) as (provider, asked):
        await provider.prepare()
        await sync_mailbox(provider, store, store.states[-1], now=NOW)
        assert asked.times == 1
    # Mail arrived and none left: the kept messages are not looked for.
    assert looked_for_kept(since(fake, mark)) == []


async def test_new_mail_is_found_by_its_uid_and_not_by_the_record_of_changes(
    fake: FakeImap,
) -> None:
    """Finding new mail is not left to an extension. A server whose record of changes
    misses an arrival, against RFC 7162, still hands the message over: the next UID and
    the count come from plain IMAP, and so does the search that finds it."""
    fake.deliver(days_old=1)
    store = MemoryStore()
    await run(fake, store)
    inbox = fake.folders["INBOX"]
    last_change = inbox.modseq
    arrived = fake.deliver(days_old=0.01)
    # The record knows nothing of it: no new number of change, and none on the message.
    inbox.modseq = last_change
    inbox.messages[arrived].modseq = 1
    mark = len(fake.commands)
    report = await run(fake, store, now=NOW + timedelta(minutes=5))
    assert (report.fetched, report.stored, report.resynced) == (1, 1, False)
    assert f"inbox.7.{arrived}" in store.present()
    assert f"UID SEARCH UID {arrived}:*" in since(fake, mark)


async def test_a_message_that_left_is_found_without_the_record_of_changes(
    fake: FakeImap,
) -> None:
    """Nor is finding a message that left: the count says that one did, and a search by
    UID says which."""
    left = fake.deliver(days_old=2)
    fake.deliver(days_old=1)
    store = MemoryStore()
    await run(fake, store)
    inbox = fake.folders["INBOX"]
    last_change = inbox.modseq
    fake.remove("INBOX", left)
    inbox.modseq = last_change
    report = await run(fake, store, now=NOW + timedelta(minutes=5))
    assert (report.fetched, report.gone, report.resynced) == (0, 1, False)
    assert store.gone() == {f"inbox.7.{left}"}


async def test_an_id_from_an_older_numbering_names_no_message_of_the_folder_as_it_is(
    fake: FakeImap,
) -> None:
    """An ID carries the UIDVALIDITY it was given under. One from an older numbering says
    nothing about the message that has its UID today."""
    old = fake.deliver(days_old=45)
    fake.deliver(days_old=1)
    store = MemoryStore()
    await run(fake, store)
    cursor = store.states[-1].cursor
    assert cursor is not None
    fake.flag("INBOX", old, "\\Seen")

    async def from_before() -> set[str]:
        return {f"inbox.6.{old}"}

    held = ImapAccount(ImapServer("127.0.0.1", fake.port), LOGIN, PASSWORD)
    provider = ImapProvider(ImapSession(held, plain_connect()), known=from_before)
    try:
        await provider.prepare()
        mark = len(fake.commands)
        changes = await provider.changes(cursor=cursor, page=None)
    finally:
        await provider.close()
    assert (changes.changed, changes.removed) == ((), ())
    assert looked_for_kept(since(fake, mark)) == []


async def test_two_folders_with_the_same_numbering_are_not_mixed_up() -> None:
    """A UID belongs to its folder. Two folders can carry the same UIDVALIDITY and the
    same UIDs, and what the copy holds of one says nothing about the other."""
    with FakeImap() as fake:
        fake.folders[SENT].uidvalidity = fake.folders["INBOX"].uidvalidity
        old = fake.deliver(days_old=45)
        recent = fake.deliver(days_old=1)
        in_sent = [fake.deliver(SENT, days_old=1) for _ in range(3)]
        store = MemoryStore()
        await run(fake, store)
        assert in_sent[0] == old
        assert store.present() == {f"inbox.7.{recent}", *(f"{SENT_KEY}.7.{uid}" for uid in in_sent)}
        # An old message of the inbox is touched. Its UID is one the copy holds, of sent
        # mail. It is not copied for that.
        fake.flag("INBOX", old, "\\Seen")
        report = await run(fake, store, now=NOW + timedelta(minutes=5))
        assert report.fetched == 0
        assert f"inbox.7.{old}" not in store.rows
        # A message leaves the inbox. Sent mail with the same UID stays.
        fake.remove("INBOX", recent)
        report = await run(fake, store, now=NOW + timedelta(minutes=10))
        assert store.gone() == {f"inbox.7.{recent}"}
        assert len(store.present()) == 3


# When the record cannot be followed any more


async def test_a_folder_numbered_anew_is_copied_again_and_leaves_nothing_older(
    fake: FakeImap,
) -> None:
    """RFC 3501: with a new UIDVALIDITY no old UID means anything. Everything is looked at
    again, and a kept message from before the window goes too: its name is a dead one."""
    aging = fake.deliver(days_old=29)
    fake.deliver(days_old=1)
    in_sent = fake.deliver(SENT)
    store = MemoryStore()
    await run(fake, store)
    later = NOW + timedelta(days=10)
    await run(fake, store, now=later)
    assert f"inbox.7.{aging}" in store.present()

    fake.rebuild("INBOX")
    again = await run(fake, store, now=later + timedelta(minutes=5))
    assert again.resynced is True
    # The one still inside the window is copied under its new number.
    assert (again.fetched, again.gone) == (1, 2)
    assert store.present() == {"inbox.1007.2", f"{SENT_KEY}.9.{in_sent}"}
    assert store.gone() == {f"inbox.7.{aging}", "inbox.7.2"}
    assert again.state.phase is SyncPhase.INCREMENTAL
    assert (again.state.cursor or "").startswith("inbox.1007.")
    # And it is followed from there.
    fake.deliver(days_old=0.01)
    after = await run(fake, store, now=later + timedelta(minutes=10))
    assert (after.resynced, after.fetched) == (False, 1)


async def test_a_mailbox_that_was_kept_by_passes_is_taken_over_without_reading_it_again(
    fake: FakeImap,
) -> None:
    """What happens on the day this is installed: the copy exists, made by passes, and its
    cursor is not one of the record. Everything is looked at once, by its flags alone."""
    for days in (3, 2, 1):
        fake.deliver(days_old=days)
    fake.deliver(SENT)
    store = MemoryStore()
    passes = await run(fake, store, known=False)
    assert passes.state.cursor == f"inbox.7;{SENT_KEY}.9"
    mark = len(fake.commands)
    taken = await run(fake, store, now=NOW + timedelta(minutes=5))
    assert taken.resynced is True
    assert (taken.fetched, taken.gone) == (0, 0)
    assert headers_read(since(fake, mark)) == 0
    assert len(store.present()) == 4
    assert taken.state == SyncState(
        phase=SyncPhase.INCREMENTAL, cursor=f"inbox.7.103.4.3;{SENT_KEY}.9.101.2.1"
    )


async def test_a_server_that_refuses_to_be_asked_what_changed_is_looked_at_instead(
    fake: FakeImap,
) -> None:
    """Apple's server could not be tried while this was written. If a server announces the
    record and then refuses the question, the same run goes on by looking at the mailbox,
    and the copy is as right as it was before there was any following."""
    fake.deliver()
    store = MemoryStore()
    await run(fake, store)
    fake.failing = {"UID SEARCH MODSEQ": "BAD Unknown search key"}
    new = fake.deliver(days_old=0.01)
    async with following(fake, store) as (provider, _):
        await provider.prepare()
        report = await sync_mailbox(provider, store, store.states[-1], now=NOW)
        assert provider.gave_up_following is True
        assert provider.follows_changes is False
    assert (report.resynced, report.fetched, report.more) == (True, 1, False)
    assert f"inbox.7.{new}" in store.present()
    assert report.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor=f"inbox.7;{SENT_KEY}.9")
    # The run after it finds the copy in order, and the one after a change still works.
    fake.deliver(days_old=0.01)
    again = await run(fake, store, now=NOW + timedelta(minutes=5))
    assert (again.fetched, again.gone) == (1, 0)
    assert len(store.present()) == 3


async def test_a_connection_that_breaks_while_asking_is_not_a_refusal(fake: FakeImap) -> None:
    fake.deliver()
    store = MemoryStore()
    await run(fake, store)
    fake.deliver(days_old=0.01)
    fake.drop_at = "UID SEARCH"
    async with following(fake, store) as (provider, _):
        await provider.prepare()
        with pytest.raises(MailUnavailableError, match="no answer"):
            await sync_mailbox(provider, store, store.states[-1], now=NOW)
        assert provider.gave_up_following is False
    fake.drop_at = None
    assert (await run(fake, store, now=NOW + timedelta(minutes=5))).fetched == 1


async def test_a_cursor_or_a_page_that_is_not_of_this_record_is_not_followed(
    fake: FakeImap,
) -> None:
    fake.deliver()
    store = MemoryStore()
    good = f"inbox.7.100.1.0;{SENT_KEY}.9.100.1.0"
    async with following(fake, store) as (provider, _):
        await provider.prepare()
        for cursor in (
            f"inbox.7;{SENT_KEY}.9",  # a cursor of the passes
            "inbox.7.100.1.0;sent-00000000.9.100.1.0",  # another folder held sent mail
            "inbox.7.100.1.0",  # one folder only
            f"inbox.6.100.1.0;{SENT_KEY}.9.100.1.0",  # an older numbering
            "5000",
            "",
        ):
            with pytest.raises(CursorExpiredError):
                await provider.changes(cursor=cursor, page=None)
        elsewhere = "inbox.7.100.1.0;sent-00000000.9.100.1.0"
        for page in (
            "inbox:2",
            f"inbox:x|{good}",
            f"other:1|{good}",
            "inbox:1|inbox.7",
            # Heading for a time when another folder held sent mail.
            f"inbox:1|{elsewhere}",
            "|",
        ):
            with pytest.raises(PageExpiredError):
                await provider.changes(cursor=good, page=page)
        # A page whose goal is of an older numbering: everything is looked at again.
        stale = f"inbox.6.100.1.0;{SENT_KEY}.9.100.1.0"
        with pytest.raises(CursorExpiredError):
            await provider.changes(cursor=good, page=f"inbox:|{stale}")


async def test_a_folder_numbered_anew_between_the_login_and_the_question(
    fake: FakeImap,
) -> None:
    fake.deliver()
    store = MemoryStore()
    await run(fake, store)
    fake.deliver(days_old=0.01)
    async with following(fake, store) as (provider, _):
        await provider.prepare()
        fake.rebuild("INBOX")
        with pytest.raises(CursorExpiredError, match="numbering changed"):
            await provider.changes(cursor=store.states[-1].cursor or "", page=None)


# The pieces


def test_where_the_folders_stand_goes_into_a_cursor_and_comes_out_of_it() -> None:
    statuses = {
        "inbox": FolderStatus(1700000000, 9223372036854775807, 4127, 3980),
        SENT_KEY: FolderStatus(9, 1, 1, 0),
    }
    cursor = followed_cursor(statuses)
    assert cursor == f"inbox.1700000000.9223372036854775807.4127.3980;{SENT_KEY}.9.1.1.0"
    assert parse_followed(cursor) == statuses
    # With every number at its limit, it still fits where a cursor is stored, and so
    # does a page of changes, which carries one.
    most = FolderStatus(4294967295, 9223372036854775807, 4294967295, 4294967295)
    longest = followed_cursor({"inbox": most, SENT_KEY: most})
    assert parse_followed(longest) == {"inbox": most, SENT_KEY: most}
    SyncState(phase=SyncPhase.INCREMENTAL, cursor=longest, page=f"{SENT_KEY}:4294967295|{longest}")
    for other in (
        "",
        "inbox.7",
        f"inbox.7;{SENT_KEY}.9",
        "inbox.7.1.1",
        "inbox.7.1.1.x",
        "x.1.1.1.1",
    ):
        assert parse_followed(other) is None


def test_uids_are_written_as_sets_that_fit_a_command() -> None:
    assert list(uid_sets([])) == []
    assert list(uid_sets([5])) == ["5"]
    assert list(uid_sets([1, 2, 3, 5, 7, 8])) == ["1:3,5,7:8"]
    # Thousands that do not follow each other take several commands, and lose none.
    scattered = list(range(1_000_000, 1_012_000, 2))
    sets = list(uid_sets(scattered))
    assert len(sets) > 1
    assert all(len(one) <= MAX_UID_SET_CHARS for one in sets)
    assert [int(uid) for one in sets for uid in one.split(",")] == scattered
