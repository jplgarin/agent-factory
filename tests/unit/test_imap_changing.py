"""Changing one message of a mailbox on an IMAP server (SPEC 5.1, ADR 0006), against an
IMAP server on a local socket: marking it as read, and moving it out of the inbox into the
folder of its label.

What matters most here is what never happens. No message is lost: one leaves the inbox
only after the server has confirmed its copy. No other message is touched: the fake does
what EXPUNGE and CLOSE do to a folder, so a message somebody else marked for deletion would
be gone if either were sent. And nothing names a folder but a label of this system. Every
message is synthetic.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import pytest
from imapclient import IMAPClient

from core.mail.provider import (
    MailCredentialRefusedError,
    MailNotPossibleError,
    MailUnavailableError,
    MailWriter,
)
from integrations.mail.imap import ImapAccount, ImapServer, sent_key
from integrations.mail.imap_changes import ChangingSession, ImapWriter
from tests.fixtures.imap_fake import (
    AFTER_LOGIN,
    CHANGING,
    DELETED,
    DRAFTS,
    LOGIN,
    PASSWORD,
    READING,
    SENT,
    FakeFolder,
    FakeImap,
    plain_connect,
)

SEEN = "\\Seen"
FINANCE = "AF/finance"
SENT_KEY = sent_key(SENT)
WITH_MOVE = (*AFTER_LOGIN, "MOVE")
WITHOUT_EITHER = tuple(name for name in AFTER_LOGIN if name != "UIDPLUS")
# What a connection sends before it does anything to a message.
OPENING = ["CAPABILITY", "LOGIN", 'LIST "" "*"', "CAPABILITY"]


@pytest.fixture
def fake() -> Iterator[FakeImap]:
    with FakeImap() as server:
        yield server


@asynccontextmanager
async def changing(
    fake: FakeImap, *, password: str = PASSWORD, read_s: float = 5.0
) -> AsyncIterator[ImapWriter]:
    """A connection for one change, closed after it, as a mail tool uses one."""
    account = ImapAccount(ImapServer("127.0.0.1", fake.port), LOGIN, password)
    writer = ImapWriter(ChangingSession(account, plain_connect(read_s)))
    try:
        yield writer
    finally:
        await writer.close()


def inbox(uid: int, validity: int = 7) -> str:
    return f"inbox.{validity}.{uid}"


def flags_in(fake: FakeImap, folder: str) -> dict[int, set[str]]:
    with fake.lock:
        return {uid: set(found.flags) for uid, found in fake.folders[folder].messages.items()}


def subjects_in(fake: FakeImap, folder: str) -> list[bytes]:
    with fake.lock:
        return [
            dict(found.headers)["Subject"]
            for _, found in sorted(fake.folders[folder].messages.items())
        ]


def after_opening(fake: FakeImap) -> list[str]:
    """The commands of one connection, without the ones every connection begins with."""
    with fake.lock:
        assert fake.commands[: len(OPENING)] == OPENING
        return fake.commands[len(OPENING) :]


# Marking as read


async def test_marking_as_read_adds_one_flag_and_keeps_the_others(fake: FakeImap) -> None:
    uid = fake.deliver(flags=("\\Flagged", "$NotJunk"))
    other = fake.deliver()
    async with changing(fake) as writer:
        as_writer: MailWriter = writer
        assert await as_writer.mark_read(inbox(uid)) is True
    assert flags_in(fake, "INBOX") == {uid: {"\\Flagged", "$NotJunk", SEEN}, other: set()}
    assert after_opening(fake) == [
        'SELECT "INBOX"',
        f"UID FETCH {uid} (FLAGS)",
        f"UID STORE {uid} +FLAGS.SILENT (\\Seen)",
        "LOGOUT",
    ]


async def test_a_message_that_is_read_already_is_left_as_it_is(fake: FakeImap) -> None:
    uid = fake.deliver(flags=(SEEN,))
    async with changing(fake) as writer:
        assert await writer.mark_read(inbox(uid)) is True
    assert fake.count("UID STORE") == 0
    assert flags_in(fake, "INBOX") == {uid: {SEEN}}


async def test_sent_mail_can_be_marked_as_read_too(fake: FakeImap) -> None:
    uid = fake.deliver(SENT)
    async with changing(fake) as writer:
        assert await writer.mark_read(f"{SENT_KEY}.9.{uid}") is True
    assert flags_in(fake, SENT) == {uid: {SEEN}}
    assert f'SELECT "{SENT}"' in after_opening(fake)


async def test_a_message_that_is_gone_is_said_to_be_gone(fake: FakeImap) -> None:
    uid = fake.deliver()
    fake.remove("INBOX", uid)
    kept = fake.deliver()
    async with changing(fake) as writer:
        assert await writer.mark_read(inbox(uid)) is False
        assert await writer.add_labels(inbox(uid), [FINANCE]) is False
        assert await writer.archive(inbox(uid), FINANCE) is False
    assert flags_in(fake, "INBOX") == {kept: set()}
    assert {"UID STORE", "UID COPY", "CREATE"}.isdisjoint(fake.verbs())


async def test_an_id_from_before_the_folder_was_numbered_anew_names_nothing(
    fake: FakeImap,
) -> None:
    uid = fake.deliver()
    old = inbox(uid)
    fake.rebuild("INBOX")
    # The same number now belongs to whatever message the server gave it to.
    async with changing(fake) as writer:
        assert await writer.mark_read(old) is False
        assert await writer.add_labels(old, [FINANCE]) is False
        assert await writer.archive(old, FINANCE) is False
    assert flags_in(fake, "INBOX") == {1: set()}
    assert {"UID STORE", "UID COPY", "CREATE"}.isdisjoint(fake.verbs())


@pytest.mark.parametrize(
    "provider_id",
    ["", "m1", "inbox.7", "inbox.7.x", "inbox.7.1 ", "INBOX.7.1", "trash.7.1", "inbox.7.1.2"],
)
async def test_what_is_no_id_of_a_message_does_not_open_a_connection(
    fake: FakeImap, provider_id: str
) -> None:
    fake.deliver()
    async with changing(fake) as writer:
        assert await writer.mark_read(provider_id) is False
        assert await writer.add_labels(provider_id, [FINANCE]) is False
        assert await writer.archive(provider_id, FINANCE) is False
    assert fake.connections == 0


async def test_an_id_of_a_folder_that_is_not_the_one_for_sent_mail_names_nothing(
    fake: FakeImap,
) -> None:
    fake.deliver()
    other = f"sent-00000000.9.{fake.deliver(SENT)}"
    async with changing(fake) as writer:
        assert await writer.mark_read(other) is False
        assert await writer.add_labels(other, [FINANCE]) is False
        assert await writer.archive(other, FINANCE) is False
    assert fake.verbs() <= READING - {"EXAMINE"}


# A label


async def test_a_label_changes_nothing_at_the_server(fake: FakeImap) -> None:
    """An IMAP server has no labels. All it is asked is whether the message is there."""
    uid = fake.deliver(flags=("\\Flagged",))
    async with changing(fake) as writer:
        assert await writer.add_labels(inbox(uid), [FINANCE, "AF/travel"]) is True
    assert fake.verbs() <= READING
    assert after_opening(fake) == ['EXAMINE "INBOX"', f"UID FETCH {uid} (FLAGS)", "LOGOUT"]
    assert flags_in(fake, "INBOX") == {uid: {"\\Flagged"}}
    assert sorted(fake.folders) == ["Archive", DRAFTS, "INBOX", SENT]


# Filing


async def test_archiving_moves_the_message_into_the_folder_of_its_label(fake: FakeImap) -> None:
    before = fake.deliver(subject="Before")
    uid = fake.deliver(subject="Invoice", flags=(SEEN, "\\Flagged"))
    after = fake.deliver(subject="After")
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
    # The folder was made, and asked to be shown.
    assert sorted(fake.folders) == [FINANCE, "Archive", DRAFTS, "INBOX", SENT]
    assert fake.subscribed == {FINANCE}
    # The message is there as it was, read and flagged, and not marked for deletion.
    assert subjects_in(fake, FINANCE) == [b"Invoice"]
    assert list(flags_in(fake, FINANCE).values()) == [{SEEN, "\\Flagged"}]
    # And out of the inbox, where the others are as they were.
    assert subjects_in(fake, "INBOX") == [b"Before", b"After"]
    assert flags_in(fake, "INBOX") == {before: set(), after: set()}
    assert after_opening(fake) == [
        'SELECT "INBOX"',
        f"UID FETCH {uid} (FLAGS)",
        f'CREATE "{FINANCE}"',
        f'SUBSCRIBE "{FINANCE}"',
        f'UID COPY {uid} "{FINANCE}"',
        f"UID STORE {uid} +FLAGS.SILENT (\\Deleted)",
        f"UID EXPUNGE {uid}",
        "LOGOUT",
    ]


async def test_a_folder_that_is_there_is_used_in_whatever_letters_it_is_written(
    fake: FakeImap,
) -> None:
    with fake.lock:
        fake.folders["af/Finance"] = FakeFolder("af/Finance", uidvalidity=31)
    uid = fake.deliver(subject="Invoice")
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
    assert subjects_in(fake, "af/Finance") == [b"Invoice"]
    assert {"CREATE", "SUBSCRIBE"}.isdisjoint(fake.verbs())
    assert FINANCE not in fake.folders


async def test_the_folders_name_is_put_together_the_way_the_server_does(fake: FakeImap) -> None:
    fake.separator = "."
    uid = fake.deliver(subject="Invoice")
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
    assert subjects_in(fake, "AF.finance") == [b"Invoice"]
    assert FINANCE not in fake.folders


async def test_a_server_that_keeps_no_list_of_shown_folders_is_no_obstacle(fake: FakeImap) -> None:
    fake.failing["SUBSCRIBE"] = "NO Not supported"
    uid = fake.deliver(subject="Invoice")
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
    assert subjects_in(fake, FINANCE) == [b"Invoice"]
    assert subjects_in(fake, "INBOX") == []


async def test_a_connection_lost_while_the_folder_is_made_leaves_the_message(
    fake: FakeImap,
) -> None:
    fake.drop_at = "SUBSCRIBE"
    uid = fake.deliver(subject="Invoice")
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^no answer$"):
            await writer.archive(inbox(uid), FINANCE)
    assert subjects_in(fake, "INBOX") == [b"Invoice"]
    assert fake.count("UID COPY") == 0
    # The folder is there, and the next call files the message into it.
    fake.drop_at = None
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
    assert subjects_in(fake, FINANCE) == [b"Invoice"]
    assert fake.count("CREATE") == 1


async def test_two_messages_filed_one_after_the_other_share_the_folder(fake: FakeImap) -> None:
    first, second = fake.deliver(subject="One"), fake.deliver(subject="Two")
    for uid in (first, second):
        async with changing(fake) as writer:
            assert await writer.archive(inbox(uid), FINANCE) is True
    assert subjects_in(fake, FINANCE) == [b"One", b"Two"]
    assert fake.count("CREATE") == 1


async def test_what_somebody_else_marked_for_deletion_is_still_there_afterwards(
    fake: FakeImap,
) -> None:
    """Another mail program marks a message for deletion and removes it later, or its
    owner changes their mind. A plain EXPUNGE, or a CLOSE, would remove it now."""
    theirs = fake.deliver(subject="Theirs", flags=(DELETED,))
    uid = fake.deliver(subject="Invoice")
    also_theirs = fake.deliver(subject="Also theirs", flags=(DELETED, SEEN))
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
        assert await writer.mark_read(inbox(theirs)) is True
    assert flags_in(fake, "INBOX") == {theirs: {DELETED, SEEN}, also_theirs: {DELETED, SEEN}}
    assert subjects_in(fake, FINANCE) == [b"Invoice"]
    assert {"EXPUNGE", "CLOSE"}.isdisjoint(fake.verbs())


async def test_a_message_marked_for_deletion_is_not_filed(fake: FakeImap) -> None:
    """Whoever marked it decides what becomes of it. Copied, it would carry the mark into
    the folder, and the copy would be the one that is removed."""
    uid = fake.deliver(flags=(DELETED,))
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is False
    assert flags_in(fake, "INBOX") == {uid: {DELETED}}
    assert {"UID COPY", "UID STORE", "UID EXPUNGE", "CREATE"}.isdisjoint(fake.verbs())


async def test_sent_mail_is_not_in_the_inbox_and_stays_where_it_is(fake: FakeImap) -> None:
    uid = fake.deliver(SENT, subject="Sent")
    async with changing(fake) as writer:
        # No label is needed for it either: there is nowhere to file it.
        assert await writer.archive(f"{SENT_KEY}.9.{uid}") is True
        assert await writer.archive(f"{SENT_KEY}.9.{uid}", FINANCE) is True
        assert await writer.archive(f"{SENT_KEY}.9.{uid + 1}", FINANCE) is False
        assert await writer.archive(f"{SENT_KEY}.8.{uid}", FINANCE) is False
    assert subjects_in(fake, SENT) == [b"Sent"]
    assert fake.verbs() <= READING


@pytest.mark.parametrize(
    "label",
    [
        None,
        "",
        "Trash",
        "INBOX",
        "Deleted Messages",
        "Archive",
        "Drafts",
        "finance",
        "AF/",
        "AF/Finance",
        "AF/finance/2026",
        "AF/../Trash",
        "af/finance",
        " AF/finance",
        "AF/finance\n",
        'AF/fin"ance',
        "AF/" + "x" * 41,
    ],
)
async def test_nothing_but_a_label_of_this_system_names_a_folder(
    fake: FakeImap, label: str | None
) -> None:
    """Whatever asks for a message to be filed: it cannot end in the bin, which would be
    deleting it, or in a folder of the owner's."""
    uid = fake.deliver()
    async with changing(fake) as writer:
        with pytest.raises(MailNotPossibleError, match=r"^no label to file under$"):
            await writer.archive(inbox(uid), label)
    assert flags_in(fake, "INBOX") == {uid: set()}
    assert sorted(fake.folders) == ["Archive", DRAFTS, "INBOX", SENT]
    assert fake.verbs() <= READING - {"EXAMINE"}


# A copy the server did not confirm


async def test_without_the_servers_word_that_the_copy_exists_the_message_stays(
    fake: FakeImap,
) -> None:
    fake.confirms_copies = False
    uid = fake.deliver(flags=(SEEN,))
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^a copy that was not confirmed$"):
            await writer.archive(inbox(uid), FINANCE)
    assert flags_in(fake, "INBOX") == {uid: {SEEN}}
    assert {"UID STORE", "UID EXPUNGE"}.isdisjoint(fake.verbs())


async def test_a_confirmation_that_names_another_message_is_none(fake: FakeImap) -> None:
    uid = fake.deliver()
    fake.copy_names = uid + 1
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^a copy that was not confirmed$"):
            await writer.archive(inbox(uid), FINANCE)
    assert flags_in(fake, "INBOX") == {uid: set()}
    assert {"UID STORE", "UID EXPUNGE"}.isdisjoint(fake.verbs())


async def test_a_confirmation_that_was_lying_around_is_not_taken_for_this_copy(
    fake: FakeImap,
) -> None:
    """The connection keeps what the server said about a copy until somebody asks. Here
    the server said it before any copy was asked for, naming this very message, and then
    does not confirm the copy."""
    uid = fake.deliver(flags=(SEEN,))
    fake.said_on_opening = (f"* OK [COPYUID 21 {uid} 1] Left over",)
    fake.confirms_copies = False
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^a copy that was not confirmed$"):
            await writer.archive(inbox(uid), FINANCE)
    assert flags_in(fake, "INBOX") == {uid: {SEEN}}
    assert {"UID STORE", "UID EXPUNGE"}.isdisjoint(fake.verbs())
    # Confirmed for real, the same message is filed.
    fake.confirms_copies = True
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
    assert flags_in(fake, "INBOX") == {}


async def test_the_confirmation_of_one_copy_does_not_count_for_the_next(
    fake: FakeImap,
) -> None:
    """Two messages filed on one connection: the first copy is confirmed, the second is
    not."""
    first, second = fake.deliver(subject="One"), fake.deliver(subject="Two")
    async with changing(fake) as writer:
        assert await writer.archive(inbox(first), FINANCE) is True
        fake.confirms_copies = False
        with pytest.raises(MailUnavailableError, match=r"^a copy that was not confirmed$"):
            await writer.archive(inbox(second), FINANCE)
    assert subjects_in(fake, "INBOX") == [b"Two"]
    assert flags_in(fake, "INBOX") == {second: set()}


@pytest.mark.parametrize(
    ("command", "refusal"),
    [
        ("CREATE", "NO [OVERQUOTA] Too many mailboxes"),
        ("UID COPY", "NO [OVERQUOTA] Quota exceeded"),
        ("UID COPY", "NO [TRYCREATE] No such mailbox"),
        ("UID COPY", "BAD Could not parse command"),
        ("SELECT", "NO [UNAVAILABLE] Busy"),
        ("UID FETCH", "NO Try later"),
    ],
)
async def test_a_step_the_server_refuses_before_the_copy_leaves_everything_as_it_was(
    fake: FakeImap, command: str, refusal: str
) -> None:
    fake.failing[command] = refusal
    uid = fake.deliver(flags=(SEEN,))
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^no answer$") as raised:
            await writer.archive(inbox(uid), FINANCE)
    # Nothing of what the server said travels with the error.
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True
    assert flags_in(fake, "INBOX") == {uid: {SEEN}}
    assert {"UID STORE", "UID EXPUNGE"}.isdisjoint(fake.verbs())


async def test_a_mark_the_server_refuses_after_the_copy_leaves_the_message_twice_and_never_lost(
    fake: FakeImap,
) -> None:
    fake.failing["UID STORE"] = "NO Try later"
    uid = fake.deliver(subject="Invoice")
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^no answer$"):
            await writer.archive(inbox(uid), FINANCE)
    assert subjects_in(fake, "INBOX") == [b"Invoice"]
    assert flags_in(fake, "INBOX") == {uid: set()}
    assert subjects_in(fake, FINANCE) == [b"Invoice"]
    assert fake.count("UID EXPUNGE") == 0
    # The call is made again, as a call that failed is: the message leaves the inbox, and
    # the folder holds it twice. Twice is the price of never once too few.
    del fake.failing["UID STORE"]
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
    assert subjects_in(fake, "INBOX") == []
    assert subjects_in(fake, FINANCE) == [b"Invoice", b"Invoice"]


async def test_a_connection_lost_before_the_last_step_loses_no_message(fake: FakeImap) -> None:
    uid = fake.deliver(subject="Invoice")
    fake.drop_at = "UID EXPUNGE"
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^no answer$"):
            await writer.archive(inbox(uid), FINANCE)
    # Copied, and marked in the inbox, where it still is.
    assert subjects_in(fake, FINANCE) == [b"Invoice"]
    assert flags_in(fake, "INBOX") == {uid: {DELETED}}
    # Asked again, it is taken for a message on its way out, and nothing more is copied.
    fake.drop_at = None
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is False
    assert subjects_in(fake, FINANCE) == [b"Invoice"]
    assert flags_in(fake, "INBOX") == {uid: {DELETED}}


# Other servers


async def test_a_server_that_can_move_is_asked_to_move(fake: FakeImap) -> None:
    fake.after_login = WITH_MOVE
    theirs = fake.deliver(subject="Theirs", flags=(DELETED,))
    uid = fake.deliver(subject="Invoice", flags=(SEEN,))
    async with changing(fake) as writer:
        assert await writer.archive(inbox(uid), FINANCE) is True
    assert subjects_in(fake, FINANCE) == [b"Invoice"]
    assert list(flags_in(fake, FINANCE).values()) == [{SEEN}]
    assert flags_in(fake, "INBOX") == {theirs: {DELETED}}
    assert after_opening(fake) == [
        'SELECT "INBOX"',
        f"UID FETCH {uid} (FLAGS)",
        f'CREATE "{FINANCE}"',
        f'SUBSCRIBE "{FINANCE}"',
        f'UID MOVE {uid} "{FINANCE}"',
        "LOGOUT",
    ]


async def test_a_move_the_server_refuses_leaves_the_message(fake: FakeImap) -> None:
    fake.after_login = WITH_MOVE
    fake.failing["UID MOVE"] = "NO [OVERQUOTA] Quota exceeded"
    uid = fake.deliver()
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^no answer$"):
            await writer.archive(inbox(uid), FINANCE)
    assert flags_in(fake, "INBOX") == {uid: set()}


async def test_a_server_with_no_safe_way_to_move_is_not_asked_to(fake: FakeImap) -> None:
    """Without MOVE and without UID EXPUNGE, taking a message out of a folder means
    removing everything in it that is marked for deletion."""
    fake.after_login = WITHOUT_EITHER
    theirs = fake.deliver(flags=(DELETED,))
    uid = fake.deliver()
    async with changing(fake) as writer:
        with pytest.raises(MailNotPossibleError, match=r"^no safe way to move$"):
            await writer.archive(inbox(uid), FINANCE)
        # Marking as read needs neither.
        assert await writer.mark_read(inbox(uid)) is True
    assert flags_in(fake, "INBOX") == {theirs: {DELETED}, uid: {SEEN}}
    assert sorted(fake.folders) == ["Archive", DRAFTS, "INBOX", SENT]
    assert {"UID COPY", "UID EXPUNGE", "EXPUNGE", "CLOSE", "CREATE"}.isdisjoint(fake.verbs())


# The connection


async def test_a_wrong_password_is_a_refused_credential(fake: FakeImap) -> None:
    uid = fake.deliver()
    async with changing(fake, password="wxyz-wxyz-wxyz-wxyz") as writer:
        with pytest.raises(MailCredentialRefusedError):
            await writer.mark_read(inbox(uid))
    assert fake.logins == 1
    assert flags_in(fake, "INBOX") == {uid: set()}


async def test_a_server_in_trouble_is_no_answer_and_changes_nothing(fake: FakeImap) -> None:
    uid = fake.deliver()
    fake.bye_at = "SELECT"
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError):
            await writer.mark_read(inbox(uid))
    fake.bye_at = None
    fake.failing["UID STORE"] = "NO [UNAVAILABLE] Busy"
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^no answer$"):
            await writer.mark_read(inbox(uid))
    assert flags_in(fake, "INBOX") == {uid: set()}


async def test_a_folder_without_a_numbering_is_not_changed(
    fake: FakeImap, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a UIDVALIDITY there is no telling whether a number still means the message
    it meant."""
    uid = fake.deliver()
    monkeypatch.setattr(IMAPClient, "select_folder", lambda *_, **__: {b"EXISTS": 1})
    async with changing(fake) as writer:
        with pytest.raises(MailUnavailableError, match=r"^no UIDVALIDITY$"):
            await writer.mark_read(inbox(uid))
        with pytest.raises(MailUnavailableError, match=r"^no UIDVALIDITY$"):
            await writer.archive(inbox(uid), FINANCE)
    assert flags_in(fake, "INBOX") == {uid: set()}


async def test_a_change_does_not_ask_where_the_folders_stand(fake: FakeImap) -> None:
    uid = fake.deliver()
    async with changing(fake) as writer:
        assert await writer.mark_read(inbox(uid)) is True
    # That is for a sync to know.
    assert fake.count("STATUS") == 0


async def test_everything_a_change_can_send_is_on_a_short_list(fake: FakeImap) -> None:
    """Each change once, on each kind of server. Nothing is sent that removes what is
    marked for deletion, deletes or renames a folder, or adds a message."""
    for offered in (AFTER_LOGIN, WITH_MOVE):
        fake.after_login = offered
        read, filed, sent = fake.deliver(), fake.deliver(), fake.deliver(SENT)
        async with changing(fake) as writer:
            assert await writer.mark_read(inbox(read)) is True
            assert await writer.add_labels(inbox(filed), [FINANCE]) is True
            assert await writer.archive(inbox(filed), FINANCE) is True
            assert await writer.archive(f"{SENT_KEY}.9.{sent}") is True
    assert fake.verbs() <= READING | CHANGING
    assert fake.verbs() >= CHANGING
    never = {"EXPUNGE", "CLOSE", "DELETE", "RENAME", "APPEND", "STORE", "COPY", "MOVE"}
    assert never.isdisjoint(fake.verbs())
