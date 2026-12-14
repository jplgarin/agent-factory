"""The IMAP adapter (ADR 0006), against an IMAP server on a local socket: what it reads, how
it keeps a copy up to date without a record of changes, that it never sends a command which
changes the mailbox, and how a refused password is told from a connection that broke."""

import asyncio
import ssl
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.policy import EmailPolicy
from typing import Any

import pytest
from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError, LoginError

from core.mail.models import (
    MAX_HEADER_CHARS,
    MAX_RECIPIENTS,
    MAX_SUBJECT_CHARS,
    SenderCheck,
    SyncPhase,
    SyncState,
)
from core.mail.provider import (
    MailCredentialRefusedError,
    MailError,
    MailProvider,
    MailUnavailableError,
    PageExpiredError,
)
from core.mail.sync import sync_mailbox
from integrations.mail import imap
from integrations.mail.imap import (
    ICLOUD,
    ImapAccount,
    ImapProvider,
    ImapServer,
    ImapSession,
    connect_tls,
    flag_names,
    parse_headers,
    parse_results,
    sent_key,
    stamp_of,
)
from tests.fixtures.imap_fake import (
    ADDRESS,
    AFTER_LOGIN,
    DRAFTS,
    LOGIN,
    NOW,
    PASSWORD,
    READING,
    SENT,
    FakeFolder,
    FakeImap,
    plain_connect,
)
from tests.unit.mail_fakes import MemoryStore

SINCE = NOW - timedelta(days=30)
LATER = NOW + timedelta(minutes=5)
SENT_KEY = sent_key(SENT)


@pytest.fixture
def fake() -> Iterator[FakeImap]:
    with FakeImap() as server:
        yield server


def account(
    fake: FakeImap,
    *,
    password: str = PASSWORD,
    sent_folder: str | None = None,
    drafts_folder: str | None = None,
) -> ImapAccount:
    server = ImapServer("127.0.0.1", fake.port, ICLOUD.results_written_by)
    return ImapAccount(server, LOGIN, password, sent_folder, drafts_folder)


@asynccontextmanager
async def reading(
    fake: FakeImap,
    *,
    password: str = PASSWORD,
    sent_folder: str | None = None,
    drafts_folder: str | None = None,
    page_size: int = 100,
    read_s: float = 5.0,
) -> AsyncIterator[ImapProvider]:
    session = ImapSession(
        account(fake, password=password, sent_folder=sent_folder, drafts_folder=drafts_folder),
        plain_connect(read_s),
    )
    provider = ImapProvider(session, page_size=page_size)
    try:
        yield provider
    finally:
        await provider.close()


async def one_pass(fake: FakeImap, store: MemoryStore, *, now: datetime = NOW, **how: Any) -> Any:
    """One run of the sync from where the store stands, on a connection of its own."""
    state = store.states[-1] if store.states else SyncState()
    async with reading(fake, **how) as provider:
        return await sync_mailbox(provider, store, state, now=now)


# What it reads


async def test_it_is_a_mail_provider_without_a_record_of_changes(fake: FakeImap) -> None:
    async with reading(fake) as provider:
        as_provider: MailProvider = provider
        assert as_provider.follows_changes is False
        with pytest.raises(MailUnavailableError, match="no record of changes"):
            await provider.changes(cursor="x", page=None)


async def test_the_cursor_says_both_folders_numbering(fake: FakeImap) -> None:
    async with reading(fake) as provider:
        assert await provider.current_cursor() == f"inbox.7;{SENT_KEY}.9"
    fake.rebuild("INBOX")
    async with reading(fake) as provider:
        assert await provider.current_cursor() == f"inbox.1007;{SENT_KEY}.9"


async def test_the_listing_is_the_inbox_and_then_sent_mail_newest_first(fake: FakeImap) -> None:
    for days in (3, 2, 1):
        fake.deliver(days_old=days)
    fake.deliver(SENT, days_old=1)
    fake.deliver("Archive", days_old=1)
    async with reading(fake, page_size=2) as provider:
        first = await provider.list_recent(since=SINCE, page=None)
        assert (first.ids, first.next_page) == (("inbox.7.3", "inbox.7.2"), "inbox:2")
        second = await provider.list_recent(since=SINCE, page=first.next_page)
        assert (second.ids, second.next_page) == (("inbox.7.1",), f"{SENT_KEY}:")
        third = await provider.list_recent(since=SINCE, page=second.next_page)
        assert (third.ids, third.next_page) == ((f"{SENT_KEY}.9.1",), None)
    # A stamp for every message, and nothing of a third folder.
    assert len(first.stamps) == 2
    assert fake.count("EXAMINE") == 2
    assert '"Archive"' not in " ".join(fake.commands)


async def test_an_inbox_whose_last_page_is_full_still_goes_on_to_sent_mail(fake: FakeImap) -> None:
    fake.deliver()
    fake.deliver()
    fake.deliver(SENT)
    async with reading(fake, page_size=2) as provider:
        first = await provider.list_recent(since=SINCE, page=None)
        assert (len(first.ids), first.next_page) == (2, f"{SENT_KEY}:")


async def test_only_the_days_of_the_window_are_listed(fake: FakeImap) -> None:
    recent = fake.deliver(days_old=29)
    fake.deliver(days_old=31)
    # A window that starts late on a day in another time zone still starts on the UTC day.
    since = (NOW - timedelta(days=30)).astimezone(UTC)
    async with reading(fake) as provider:
        listing = await provider.list_recent(since=since, page=None)
    assert listing.ids == (f"inbox.7.{recent}",)
    assert "UID SEARCH SINCE 07-Nov-2026" in fake.commands


async def test_a_folder_is_searched_once_per_connection(fake: FakeImap) -> None:
    for _ in range(5):
        fake.deliver()
    async with reading(fake, page_size=2) as provider:
        page: str | None = None
        while True:
            listing = await provider.list_recent(since=SINCE, page=page)
            page = listing.next_page
            if page is None:
                break
    # Once for the inbox and once for sent mail, however many pages there were.
    assert fake.count("UID SEARCH") == 2


async def test_a_message_is_read_without_its_body(fake: FakeImap) -> None:
    uid = fake.deliver(
        subject="=?utf-8?q?Caf=C3=A9_on_Friday?=",
        sender="=?utf-8?b?U8OhbQ==?= Sender <sam@example.com>",
        cc='"Doe, Jane" <jane@example.com>, bo@example.net',
        message_id="<lunch-1@mail.example>",
        flags=("\\Seen", "$Forwarded"),
        days_old=2,
        size=4096,
    )
    async with reading(fake) as provider:
        listing = await provider.list_recent(since=SINCE, page=None)
        found = await provider.fetch(f"inbox.7.{uid}")
    assert found is not None
    assert found.provider_id == f"inbox.7.{uid}"
    assert found.subject == "Café on Friday"
    assert found.sender == "Sám Sender <sam@example.com>"
    assert found.recipients == (ADDRESS, '"Doe, Jane" <jane@example.com>', "bo@example.net")
    assert found.message_id == "<lunch-1@mail.example>"
    assert found.received_at == NOW - timedelta(days=2)
    assert found.received_at.utcoffset() == timedelta(0)
    assert (found.in_inbox, found.in_sent, found.unread) == (True, False, False)
    assert found.labels == ("$Forwarded", "\\Seen")
    assert (found.size_bytes, found.snippet, found.thread_id) == (4096, "", None)
    # The stamp the listing gave is the stamp of what was fetched.
    assert listing.stamps == (found.stamp,)
    # The server wrote nothing about this sender, so there is no verdict to keep.
    assert found.sender_check is None


def travelled(*results: str, sender: str = "Sam Sender <sam@example.com>") -> bytes:
    """A message with the results the servers on its way wrote, topmost first."""
    lines = [f"Authentication-Results: {result}" for result in results]
    lines += [f"From: {sender}", f"To: {ADDRESS}", "Subject: Your account", "", "Hello."]
    return "\r\n".join(lines).encode()


@pytest.mark.parametrize(
    ("results", "found"),
    [
        (
            (
                'bimi.icloud.com; bimi=skipped reason="insufficient dmarc"',
                "dmarc.icloud.com; dmarc=pass header.from=example.com",
                "spf.icloud.com; spf=pass smtp.mailfrom=sam@example.com",
            ),
            SenderCheck.PASSED,
        ),
        # A long header is folded over lines on its way.
        (("dmarc.icloud.com;\r\n\tdmarc=fail\r\n header.from=example.com",), SenderCheck.FAILED),
        (("spf.icloud.com; spf=none smtp.mailfrom=sam@example.com",), SenderCheck.SILENT),
        # The server's own is the topmost. One the message brought with it stands below.
        (
            (
                "dmarc.icloud.com; dmarc=fail header.from=example.com",
                "mail.example.net; dmarc=pass header.from=example.com",
                "dmarc.icloud.com; dmarc=pass header.from=example.com",
            ),
            SenderCheck.FAILED,
        ),
        (("mail.example.net; dmarc=pass header.from=example.com",), None),
    ],
)
async def test_what_the_server_found_out_about_the_sender_is_kept_as_one_word(
    fake: FakeImap, results: tuple[str, ...], found: SenderCheck | None
) -> None:
    uid = fake.deliver(raw=travelled(*results))
    async with reading(fake) as provider:
        message = await provider.fetch(f"inbox.7.{uid}")
    assert message is not None
    assert message.sender == "Sam Sender <sam@example.com>"
    assert message.sender_check is found
    # Asked for with the other headers, in the one call that reads no body.
    (fetched,) = [command for command in fake.commands if "HEADER.FIELDS" in command]
    assert "AUTHENTICATION-RESULTS" in fetched


async def test_a_server_whose_names_are_not_known_has_its_results_left_unread(
    fake: FakeImap,
) -> None:
    uid = fake.deliver(raw=travelled("dmarc.icloud.com; dmarc=fail header.from=example.com"))
    session = ImapSession(
        ImapAccount(ImapServer("127.0.0.1", fake.port), LOGIN, PASSWORD), plain_connect()
    )
    provider = ImapProvider(session)
    try:
        message = await provider.fetch(f"inbox.7.{uid}")
    finally:
        await provider.close()
    assert message is not None
    assert message.sender_check is None


async def test_sent_mail_is_marked_as_sent_and_an_unseen_message_as_unread(fake: FakeImap) -> None:
    uid = fake.deliver(SENT, sender=ADDRESS, to="sam@example.com")
    async with reading(fake) as provider:
        found = await provider.fetch(f"{SENT_KEY}.9.{uid}")
    assert found is not None
    assert (found.in_inbox, found.in_sent, found.unread) == (False, True, True)


@pytest.mark.parametrize(
    "provider_id",
    [
        "inbox.7.99",  # no such message
        "inbox.6.1",  # a number from before the folder was numbered anew
        "sent-00000000.9.1",  # another folder was sent mail then
        "inbox.7",
        "inbox.7.1.1",
        "INBOX.7.1",
        "inbox.7.1 (FLAGS)",
        "inbox.7.12345678901",
        "",
    ],
)
async def test_a_message_that_is_not_there_is_none(fake: FakeImap, provider_id: str) -> None:
    fake.deliver()
    async with reading(fake) as provider:
        assert await provider.fetch(provider_id) is None


async def test_a_name_that_is_not_a_message_is_not_sent_to_the_server(fake: FakeImap) -> None:
    async with reading(fake) as provider:
        assert await provider.fetch("1:* (BODY[])") is None
    assert fake.commands == []


async def test_the_stamp_follows_the_flags_and_nothing_else(fake: FakeImap) -> None:
    uid = fake.deliver()
    async with reading(fake) as provider:
        unread = (await provider.list_recent(since=SINCE, page=None)).stamps
    fake.flag("INBOX", uid, "\\Seen")
    async with reading(fake) as provider:
        read = (await provider.list_recent(since=SINCE, page=None)).stamps
    # The server marks a message as recent for one session. That is not a change.
    fake.flag("INBOX", uid, "\\Seen", "\\Recent")
    async with reading(fake) as provider:
        recent = (await provider.list_recent(since=SINCE, page=None)).stamps
    assert unread != read
    assert read == recent == (stamp_of(("\\Seen",)),)


def test_flags_that_are_not_plain_text_are_left_out() -> None:
    flags = [b"\\Seen", b"$Label one", b"caf\xc3\xa9", b"x" * 101, b"\\Recent", b"NonJunk", b""]
    assert flag_names(flags) == ("NonJunk", "\\Seen")
    assert len(flag_names([f"k{n}".encode() for n in range(500)])) == 100


# Headers are whatever their sender wrote


def test_missing_headers_are_empty() -> None:
    assert parse_headers(b"X-Other: 1\r\n\r\n") == (None, "", (), "")
    assert parse_headers(b"") == (None, "", (), "")


def test_the_first_of_a_repeated_header_counts_and_a_folded_one_is_one_line() -> None:
    raw = (
        b"Subject: The first\r\n and its second line\r\nSubject: Another\r\n"
        b"From: sam@example.com\r\nMessage-ID:   <a@mail.example>  \r\n\r\n"
    )
    message_id, sender, _, subject = parse_headers(raw)
    assert subject == "The first and its second line"
    assert (message_id, sender) == ("<a@mail.example>", "sam@example.com")


def test_a_sender_with_a_name_too_long_to_keep_keeps_its_address() -> None:
    name = "Northbank Security " + "y" * 1500
    raw = f"From: {name} <someone@collector.example>\r\nSubject: Hello\r\n\r\n".encode()
    _, sender, _, _ = parse_headers(raw)
    assert len(sender) <= MAX_HEADER_CHARS
    assert sender.endswith("<someone@collector.example>")
    assert sender.startswith("Northbank Security y")


def test_headers_as_long_as_their_sender_made_them_are_cut() -> None:
    many = ", ".join(f"person{n}@example.com" for n in range(300))
    raw = (
        f"Subject: {'s' * 5000}\r\nFrom: {'f' * 5000}@example.com\r\nTo: {many}\r\n"
        f"Message-ID: <{'m' * 5000}@mail.example>\r\n\r\n"
    ).encode()
    message_id, sender, recipients, subject = parse_headers(raw)
    assert len(subject) == MAX_SUBJECT_CHARS
    assert len(sender) <= MAX_HEADER_CHARS
    assert message_id is not None
    assert len(message_id) == MAX_HEADER_CHARS
    assert len(recipients) == MAX_RECIPIENTS
    assert recipients[0] == "person0@example.com"


def test_the_results_of_a_header_block_are_read_in_the_order_they_stand_in() -> None:
    raw = (
        b"Authentication-Results: dmarc.icloud.com;\r\n\tdmarc=fail\r\n header.from=example.com\r\n"
        b"From: Sam <sam@example.com>\r\n"
        b"authentication-results: mail.example.net; dmarc=pass\r\n"
        b"Subject: Authentication-Results: dmarc.icloud.com; dmarc=pass\r\n\r\n"
        b"Authentication-Results: dmarc.icloud.com; dmarc=pass\r\n"
    )
    assert parse_results(raw) == (
        "dmarc.icloud.com; dmarc=fail header.from=example.com",
        "mail.example.net; dmarc=pass",
    )
    assert parse_results(b"From: sam@example.com\r\n\r\n") == ()
    # Bytes that are no text do not stop it, and no more is kept than is read.
    odd = b"Authentication-Results: \xff\xfe; dmarc=pass\r\n" * (imap.MAX_RESULT_HEADERS + 5)
    assert len(parse_results(odd)) == imap.MAX_RESULT_HEADERS
    long = b"Authentication-Results: spf.icloud.com; spf=pass (" + b"x" * 9000 + b")\r\n\r\n"
    assert len(parse_results(long)[0]) == imap.MAX_RESULT_CHARS


def test_bytes_that_are_no_text_do_not_stop_a_message_from_being_read() -> None:
    raw = (
        b"Subject: caf\xe9 \x00 and \xff\xfe\r\nFrom: S\xe1m <sam@example.com>\r\n"
        b"To: =?utf-8?b?not-base64?= <x@example.com>, \xff@example.com\r\n\r\n"
    )
    message_id, sender, recipients, subject = parse_headers(raw)
    for text in (sender, subject, *recipients):
        # Storable: no NUL, and it can be written as UTF-8.
        assert "\x00" not in text
        text.encode("utf-8")
    assert "sam@example.com" in sender
    assert subject.startswith("caf")
    assert message_id is None


def test_a_header_the_newer_parser_fails_on_is_read_the_plain_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The standard library's parser has raised on odd headers before. One such header
    must not stop the sync of the whole mailbox."""

    def fails(self: EmailPolicy, name: str, value: str) -> Any:
        raise IndexError("a parser that gave up")

    monkeypatch.setattr(EmailPolicy, "header_fetch_parse", fails)
    raw = (
        b"Subject: Plain\r\nFrom: sam@example.com\r\n"
        b'To: "A, B" <ab@example.com>, c@example.com\r\n\r\n'
    )
    assert parse_headers(raw) == (
        None,
        "sam@example.com",
        ('"A, B" <ab@example.com>', "c@example.com"),
        "Plain",
    )


async def test_a_message_with_odd_headers_is_fetched_like_any_other(fake: FakeImap) -> None:
    uid = fake.deliver(
        headers=[
            ("From", b"S\xe1m \x00 <sam@example.com>"),
            ("Subject", b"=?utf-8?q?broken"),
            ("To", ("x" * 70_000).encode()),
        ]
    )
    async with reading(fake) as provider:
        found = await provider.fetch(f"inbox.7.{uid}")
    assert found is not None
    assert "sam@example.com" in found.sender
    assert found.message_id is None
    assert len(found.recipients) <= 1


# It only reads


async def test_a_sync_sends_no_command_that_changes_the_mailbox(fake: FakeImap) -> None:
    for days in (3, 2, 1):
        fake.deliver(days_old=days)
    fake.deliver(SENT)
    store = MemoryStore()
    await one_pass(fake, store, page_size=2)
    fake.flag("INBOX", 2, "\\Seen")
    fake.remove("INBOX", 1)
    await one_pass(fake, store, now=LATER, page_size=2)
    assert fake.verbs() <= READING
    # Never SELECT, which opens a folder for writing, and never a bare EXPUNGE (ADR 0006).
    assert {"SELECT", "EXPUNGE", "STORE", "UID STORE", "UID EXPUNGE"}.isdisjoint(fake.verbs())
    assert fake.count("EXAMINE") > 0
    # A header is only peeked at: reading it must not mark the message as read.
    bodies = [command for command in fake.commands if "BODY" in command]
    assert bodies
    assert all("BODY.PEEK[HEADER.FIELDS" in command for command in bodies)
    assert all("BODY[" not in command and "RFC822 " not in command for command in bodies)


async def test_reading_a_message_leaves_it_unread(fake: FakeImap) -> None:
    uid = fake.deliver()
    async with reading(fake) as provider:
        await provider.fetch(f"inbox.7.{uid}")
    assert fake.folders["INBOX"].messages[uid].flags == set()


def test_the_way_in_is_encrypted_and_checks_the_servers_certificate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: dict[str, Any] = {}

    def client(host: str, **how: Any) -> str:
        made.update(how, host=host)
        return "a client"

    monkeypatch.setattr(imap, "IMAPClient", client)
    assert connect_tls(ImapAccount(ICLOUD, LOGIN, PASSWORD)) == "a client"
    assert (made["host"], made["port"], made["ssl"]) == ("imap.mail.me.com", 993, True)
    context = made["ssl_context"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert (made["timeout"].connect, made["timeout"].read) == (10.0, 30.0)


def test_the_password_is_not_shown_with_the_account() -> None:
    held = ImapAccount(ICLOUD, LOGIN, PASSWORD)
    assert PASSWORD not in repr(held)
    assert PASSWORD not in repr(ImapSession(held))


# Keeping a copy up to date


async def test_passes_keep_the_copy_up_to_date(fake: FakeImap) -> None:
    kept = [fake.deliver(days_old=days) for days in (3, 2, 1)]
    sent = fake.deliver(SENT)
    store = MemoryStore()
    first = await one_pass(fake, store)
    assert (first.fetched, first.stored, first.more) == (4, 4, False)
    assert first.state.phase is SyncPhase.INCREMENTAL
    assert first.state.cursor == f"inbox.7;{SENT_KEY}.9"
    assert store.present() == {*(f"inbox.7.{uid}" for uid in kept), f"{SENT_KEY}.9.{sent}"}

    # Nothing changed: the pass looks, and reads no message.
    before = len(fake.commands)
    quiet = await one_pass(fake, store, now=LATER)
    assert (quiet.fetched, quiet.gone) == (0, 0)
    assert not any("BODY" in command for command in fake.commands[before:])
    assert any(command.startswith("UID FETCH") for command in fake.commands[before:])

    # Read in another mail program, deleted there, and a new one arrived.
    fake.flag("INBOX", kept[1], "\\Seen")
    fake.remove("INBOX", kept[0])
    new = fake.deliver(days_old=0.01)
    third = await one_pass(fake, store, now=LATER + timedelta(minutes=5))
    assert (third.fetched, third.stored, third.gone) == (2, 2, 1)
    assert store.rows[f"inbox.7.{kept[1]}"].message.unread is False
    assert store.gone() == {f"inbox.7.{kept[0]}"}
    assert f"inbox.7.{new}" in store.present()


async def test_a_folder_numbered_anew_is_copied_again_and_matched_by_message_id(
    fake: FakeImap,
) -> None:
    """ADR 0006: when UIDVALIDITY changes, the old numbers mean nothing. The Message-ID
    header is what stays the same."""
    fake.deliver(days_old=2)
    fake.deliver(days_old=1)
    in_sent = fake.deliver(SENT)
    store = MemoryStore()
    await one_pass(fake, store)
    before = {kept.message.message_id for kept in store.rows.values() if kept.message.in_inbox}
    fake.rebuild("INBOX")
    again = await one_pass(fake, store, now=LATER)
    assert again.resynced is True
    assert (again.fetched, again.gone) == (2, 2)
    assert store.gone() == {"inbox.7.1", "inbox.7.2"}
    assert store.present() == {"inbox.1007.1", "inbox.1007.2", f"{SENT_KEY}.9.{in_sent}"}
    after = {store.rows[pid].message.message_id for pid in ("inbox.1007.1", "inbox.1007.2")}
    assert after == before
    assert again.state.cursor == f"inbox.1007;{SENT_KEY}.9"


async def test_a_message_that_went_away_while_it_was_being_listed_is_left_out(
    fake: FakeImap, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.deliver()
    gone = fake.deliver()
    searched = IMAPClient.search

    def search_then_lose(self: IMAPClient, *args: Any, **more: Any) -> Any:
        found = searched(self, *args, **more)
        if gone in fake.folders["INBOX"].messages:
            fake.remove("INBOX", gone)
        return found

    monkeypatch.setattr(IMAPClient, "search", search_then_lose)
    async with reading(fake) as provider:
        listing = await provider.list_recent(since=SINCE, page=None)
    assert listing.ids == ("inbox.7.1",)


# The folder of sent mail


async def test_the_sent_folder_is_the_one_the_server_marks(fake: FakeImap) -> None:
    async with reading(fake) as provider:
        facts = await provider.facts()
    assert (facts.sent, facts.folders) == ("marked", ())
    assert facts.capabilities == tuple(name.upper() for name in AFTER_LOGIN)


async def test_a_sent_folder_named_in_the_configuration_counts_for_more(fake: FakeImap) -> None:
    fake.deliver("Archive")
    async with reading(fake, sent_folder="Archive") as provider:
        facts = await provider.facts()
        listing = await provider.list_recent(since=SINCE, page=f"{sent_key('Archive')}:")
    assert facts.sent == "named"
    assert listing.ids == (f"{sent_key('Archive')}.11.1",)


async def test_a_configured_name_that_does_not_exist_falls_back_to_the_mark(
    fake: FakeImap,
) -> None:
    async with reading(fake, sent_folder="No such folder") as provider:
        assert (await provider.facts()).sent == "marked"


async def test_without_a_sent_folder_nothing_is_synced_and_the_folders_are_shown() -> None:
    folders = {
        "INBOX": FakeFolder("INBOX"),
        "Sent Messages": FakeFolder("Sent Messages"),
        "n" * 300: FakeFolder("n" * 300),
    }
    with FakeImap(folders=folders) as fake:
        async with reading(fake) as provider:
            facts = await provider.facts()
            assert facts.sent == "missing"
            assert facts.folders == ("INBOX", "Sent Messages", "n" * 100)
            # Half a copy would look like a whole one. It says what is missing instead.
            with pytest.raises(MailUnavailableError, match="no sent folder"):
                await provider.current_cursor()
            with pytest.raises(MailUnavailableError, match="no sent folder"):
                await provider.list_recent(since=SINCE, page=None)
            with pytest.raises(MailUnavailableError, match="no sent folder"):
                await provider.fetch("inbox.7.1")
        # Named in the configuration, it is found.
        async with reading(fake, sent_folder="Sent Messages") as provider:
            assert (await provider.facts()).sent == "named"
            assert await provider.current_cursor() == f"inbox.7;{sent_key('Sent Messages')}.7"


async def test_the_drafts_folder_is_the_one_the_owner_names_or_else_the_one_the_server_marks(
    fake: FakeImap,
) -> None:
    async def found(drafts_folder: str | None = None) -> tuple[str, tuple[str, ...]]:
        async with reading(fake, drafts_folder=drafts_folder) as provider:
            facts = await provider.facts()
        return facts.drafts, facts.folders

    assert await found() == ("marked", ())
    # What the owner wrote down counts for more than the server's mark.
    assert await found("Archive") == ("named", ())
    # A name the server does not have is no folder. The marked one is used.
    assert await found("No such folder") == ("marked", ())
    # Never the inbox and never the folder of sent mail, whoever says so.
    for unusable in ("INBOX", SENT):
        drafts, folders = await found(unusable)
        assert drafts == "missing"
        assert set(folders) == {"INBOX", SENT, "Archive", DRAFTS}
    with fake.lock:
        fake.folders[SENT].marks = ("\\Sent", "\\Drafts")
        fake.folders[DRAFTS].marks = ()
    assert (await found())[0] == "missing"


async def test_without_a_drafts_folder_the_folders_are_shown_and_the_sync_goes_on() -> None:
    folders = {
        "INBOX": FakeFolder("INBOX"),
        SENT: FakeFolder(SENT, marks=("\\Sent",), uidvalidity=9),
        # A folder that is only called like one.
        "Drafts": FakeFolder("Drafts", uidvalidity=13),
    }
    with FakeImap(folders=folders) as fake:
        fake.deliver()
        async with reading(fake) as provider:
            facts = await provider.facts()
            assert (facts.sent, facts.drafts) == ("marked", "missing")
            # Shown so that the owner can name the one that is for drafts.
            assert facts.folders == ("INBOX", SENT, "Drafts")
            # Mail is read all the same. Only a draft has nowhere to go.
            assert (await provider.list_recent(since=SINCE, page=None)).ids == ("inbox.7.1",)
        async with reading(fake, drafts_folder="Drafts") as provider:
            facts = await provider.facts()
            assert (facts.drafts, facts.folders) == ("named", ())


async def test_a_page_of_another_sent_folder_is_not_continued(fake: FakeImap) -> None:
    async with reading(fake) as provider:
        for page in ("sent-00000000:", "inbox", "inbox:x", "other:1", "inbox:12345678901"):
            with pytest.raises(PageExpiredError):
                await provider.list_recent(since=SINCE, page=page)


async def test_the_capabilities_are_those_after_the_login() -> None:
    with FakeImap(
        announce_after_login=True, after_login=("IMAP4rev1", "MOVE", "ODD(NAME", "A" * 70)
    ) as fake:
        async with reading(fake) as provider:
            facts = await provider.facts()
    # In the server's words, and only what is a word.
    assert facts.capabilities == ("IMAP4REV1", "MOVE")


# A refused password, and a connection that broke


async def test_a_wrong_password_is_a_refused_credential_and_is_tried_once(fake: FakeImap) -> None:
    async with reading(fake, password="not-the-password") as provider:
        with pytest.raises(MailCredentialRefusedError) as refused:
            await provider.current_cursor()
    assert str(refused.value) == "AUTHENTICATIONFAILED"
    assert fake.logins == 1
    # Nothing of what was sent or answered travels with the error.
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__


async def test_a_refusal_without_a_code_is_taken_at_its_word(fake: FakeImap) -> None:
    fake.login_refusal = "LOGIN failed for alex.example with abcd-efgh"
    async with reading(fake) as provider:
        with pytest.raises(MailCredentialRefusedError) as refused:
            await provider.current_cursor()
    assert str(refused.value) == "login refused"


@pytest.mark.parametrize("code", ["UNAVAILABLE", "INUSE", "SERVERBUG"])
async def test_a_refusal_that_is_the_servers_own_trouble_is_not_about_the_password(
    fake: FakeImap, code: str
) -> None:
    fake.login_refusal = f"[{code}] Try again later"
    async with reading(fake) as provider:
        with pytest.raises(MailUnavailableError) as failed:
            await provider.current_cursor()
    assert str(failed.value) == code


@pytest.mark.parametrize(
    "trouble",
    [
        {"failing": {"LOGIN": "BAD Command not understood"}},
        {"drop_at": "LOGIN"},
        {"stall_at": "LOGIN"},
        {"failing": {"LOGIN": "BAD [AUTHENTICATIONFAILED] in the wrong kind of answer"}},
        # The server ends the session and refuses the command on its way out.
        {"bye_at": "LOGIN"},
    ],
)
async def test_a_login_that_got_no_proper_answer_is_not_a_refused_password(
    trouble: dict[str, Any],
) -> None:
    """A laptop that wakes up, a server that restarts: the password is as good as before.
    Taking these for a refusal would stop the sync until the owner steps in."""
    with FakeImap(**trouble) as fake:
        async with reading(fake, read_s=0.3) as provider:
            with pytest.raises(MailUnavailableError) as failed:
                await provider.current_cursor()
    assert not isinstance(failed.value, MailCredentialRefusedError)
    assert str(failed.value) in ("no login", "no answer")
    assert fake.logins <= 1


async def test_a_connection_that_broke_is_never_a_refused_password_whatever_it_carried(
    fake: FakeImap, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The library wraps a broken connection the same way as a refusal. Which of the two
    it was is told by what it wrapped, and not by the words that came with it."""

    def breaks(self: IMAPClient, username: str, password: str) -> Any:
        try:
            raise IMAPClientAbortError(b"[AUTHENTICATIONFAILED] said just before the line broke")
        except IMAPClientError as error:
            raise LoginError(str(error))  # noqa: B904 - the way the library itself raises it

    monkeypatch.setattr(IMAPClient, "login", breaks)
    async with reading(fake) as provider:
        with pytest.raises(MailUnavailableError) as failed:
            await provider.current_cursor()
    assert not isinstance(failed.value, MailCredentialRefusedError)
    assert str(failed.value) == "no login"


async def test_a_server_that_is_not_there_is_unavailable() -> None:
    with FakeImap() as fake:
        port = fake.port
    session = ImapSession(
        ImapAccount(ImapServer("127.0.0.1", port), LOGIN, PASSWORD), plain_connect()
    )
    provider = ImapProvider(session)
    with pytest.raises(MailUnavailableError, match="no connection"):
        await provider.current_cursor()
    await provider.close()


@pytest.mark.parametrize(
    ("trouble", "step"),
    [
        ({"failing": {"LIST": "NO [UNAVAILABLE] Busy"}}, "cursor"),
        ({"failing": {"EXAMINE": "NO Subject: a secret of the mailbox"}}, "cursor"),
        ({"drop_at": "EXAMINE"}, "cursor"),
        ({"failing": {"UID SEARCH": "BAD Could not parse"}}, "listing"),
        ({"stall_at": "UID SEARCH"}, "listing"),
        ({"failing": {"UID FETCH": "NO [SERVERBUG] Internal error"}}, "fetch"),
        ({"drop_at": "UID FETCH"}, "fetch"),
    ],
)
async def test_whatever_goes_wrong_later_is_unavailable_and_quotes_nothing(
    trouble: dict[str, Any], step: str
) -> None:
    async def take(provider: ImapProvider) -> object:
        if step == "cursor":
            return await provider.current_cursor()
        if step == "listing":
            return await provider.list_recent(since=SINCE, page=None)
        return await provider.fetch("inbox.7.1")

    with FakeImap(**trouble) as fake:
        fake.deliver(subject="A secret of the mailbox")
        async with reading(fake, read_s=0.3) as provider:
            with pytest.raises(MailError) as failed:
                await take(provider)
    assert type(failed.value) is MailUnavailableError
    assert str(failed.value) == "no answer"
    assert failed.value.__suppress_context__


async def test_a_folder_without_a_numbering_cannot_be_kept(
    fake: FakeImap, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(IMAPClient, "select_folder", lambda *_, **__: {b"EXISTS": 1})
    async with reading(fake) as provider:
        with pytest.raises(MailUnavailableError, match="no UIDVALIDITY"):
            await provider.current_cursor()


@pytest.mark.parametrize(
    "answer",
    [
        {b"FLAGS": (), b"RFC822.SIZE": 1},  # no date and no header
        {
            b"FLAGS": (),
            b"RFC822.SIZE": 1,
            b"INTERNALDATE": "yesterday",
            b"BODY[HEADER.FIELDS (X)]": b"",
        },
        {b"FLAGS": (), b"INTERNALDATE": NOW, b"BODY[HEADER.FIELDS (X)]": b""},  # no size
        {b"FLAGS": (), b"RFC822.SIZE": -5, b"INTERNALDATE": NOW, b"BODY[HEADER.FIELDS (X)]": b""},
    ],
)
async def test_an_answer_that_is_not_a_message_is_unavailable(
    fake: FakeImap, monkeypatch: pytest.MonkeyPatch, answer: dict[bytes, Any]
) -> None:
    fake.deliver()
    monkeypatch.setattr(IMAPClient, "fetch", lambda *_, **__: {1: answer})
    async with reading(fake) as provider:
        with pytest.raises(MailUnavailableError, match="cannot be read"):
            await provider.fetch("inbox.7.1")


async def test_a_time_without_an_offset_is_taken_as_utc(
    fake: FakeImap, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.deliver()
    naive = {
        b"FLAGS": (b"\\Seen",),
        b"RFC822.SIZE": 10,
        b"INTERNALDATE": datetime(2026, 12, 1, 8, 0),
        b"BODY[HEADER.FIELDS (FROM)]": b"From: sam@example.com\r\n\r\n",
    }
    monkeypatch.setattr(IMAPClient, "fetch", lambda *_, **__: {1: naive})
    async with reading(fake) as provider:
        found = await provider.fetch("inbox.7.1")
    assert found is not None
    assert found.received_at == datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


# Closing


async def test_closing_logs_out_and_can_be_done_twice(fake: FakeImap) -> None:
    session = ImapSession(account(fake), plain_connect())
    provider = ImapProvider(session)
    await provider.current_cursor()
    await provider.close()
    await provider.close()
    assert fake.commands[-1] == "LOGOUT"
    assert fake.count("LOGOUT") == 1
    # A closed session makes no new connection, not even one it would drop at once.
    with pytest.raises(MailUnavailableError, match="closed"):
        await provider.current_cursor()
    assert (fake.connections, fake.logins) == (1, 1)


async def test_closing_what_was_never_opened_does_nothing(fake: FakeImap) -> None:
    await ImapProvider(ImapSession(account(fake), plain_connect())).close()
    assert fake.commands == []


async def test_a_logout_the_server_does_not_answer_still_closes(fake: FakeImap) -> None:
    session = ImapSession(account(fake), plain_connect())
    provider = ImapProvider(session)
    await provider.current_cursor()
    fake.drop_at = "LOGOUT"
    await provider.close()
    assert fake.commands[-1] == "LOGOUT"


async def test_a_run_that_is_cut_off_does_not_leave_its_connection_waiting(
    fake: FakeImap,
) -> None:
    """The run's time is up while the server is silent. Closing must not wait for the
    server, and the thread that was waiting must come back at once."""
    fake.deliver()
    fake.stall_at = "UID SEARCH"
    session = ImapSession(account(fake), plain_connect(read_s=30.0))
    provider = ImapProvider(session)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.3):
            await provider.list_recent(since=SINCE, page=None)
    await provider.close()
    # The thread gives the connection back long before the 30 seconds it would wait.
    for _ in range(100):
        if session._busy.acquire(blocking=False):  # pyright: ignore[reportPrivateUsage]
            break
        await asyncio.sleep(0.02)
    else:
        pytest.fail("the exchange that was cut off is still waiting")
    assert time.monotonic() - started < 5.0


async def test_closing_while_the_connection_is_being_made_does_not_leave_it_open(
    fake: FakeImap,
) -> None:
    release = asyncio.Event()
    loop = asyncio.get_running_loop()
    made: list[Any] = []
    arrived = asyncio.Event()

    def slow(held: ImapAccount) -> Any:
        client = plain_connect()(held)
        made.append(client)
        loop.call_soon_threadsafe(arrived.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5)
        return client

    session = ImapSession(account(fake), slow)
    provider = ImapProvider(session)
    opening = asyncio.create_task(provider.current_cursor())
    await arrived.wait()
    await provider.close()
    release.set()
    with pytest.raises(MailUnavailableError, match="closed"):
        await opening
    assert fake.logins == 0
    # The socket was shut, not left for the server to time out.
    with pytest.raises((OSError, IMAPClientError)):
        made[0].noop()
