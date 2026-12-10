"""Writing a reply into the drafts of a mailbox on an IMAP server (SPEC 5.1, ADR 0006), and
finding it there again, against an IMAP server on a local socket.

A reply is one new message in the folder the server marks as the one for drafts. Nothing is
sent, no other folder is appended to, and no message that is there is touched. Every message
is synthetic.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default
from email.utils import parsedate_to_datetime

import pytest

from core.domain.space import Space
from core.mail.models import MessageMeta
from core.mail.provider import (
    MailCredentialRefusedError,
    MailDrafter,
    MailNoDraftsFolderError,
    MailUnavailableError,
)
from core.mail.reply import ReplyDraft, build_reply
from integrations.mail.imap import ImapAccount, ImapServer
from integrations.mail.imap_changes import ChangingSession, ImapWriter
from tests.fixtures.imap_fake import (
    ADDRESS,
    DRAFT,
    DRAFTING,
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
WRITTEN_AT = datetime(2026, 12, 9, 22, 30, 5, tzinfo=UTC)
# What a connection sends before it does anything to a message.
OPENING = ["CAPABILITY", "LOGIN", 'LIST "" "*"', "CAPABILITY"]


@pytest.fixture
def fake() -> Iterator[FakeImap]:
    with FakeImap() as server:
        yield server


@asynccontextmanager
async def drafting(
    fake: FakeImap,
    *,
    password: str = PASSWORD,
    drafts_folder: str | None = None,
    read_s: float = 5.0,
) -> AsyncIterator[MailDrafter]:
    """A connection for one draft, closed after it, as a mail tool uses one."""
    server = ImapServer("127.0.0.1", fake.port)
    account = ImapAccount(server, LOGIN, password, drafts_folder=drafts_folder)
    writer = ImapWriter(ChangingSession(account, plain_connect(read_s)), lambda: WRITTEN_AT)
    try:
        yield writer
    finally:
        await writer.close()


def reply_to(body: str = "Friday works for me.", message_id: str = "m1") -> ReplyDraft:
    original = MessageMeta(
        provider_id=f"inbox.7.{message_id}",
        message_id=f"<{message_id}@mail.example>",
        sender="Sam Sender <sam@example.com>",
        recipients=(ADDRESS,),
        subject="Lunch on Friday?",
        snippet="Are you free on Friday?",
        received_at=datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
        labels=(),
        in_inbox=True,
        in_sent=False,
        unread=True,
        size_bytes=2048,
    )
    reply = build_reply(
        space=Space.PERSONAL,
        mailbox_id="personal_icloud",
        owner=ADDRESS,
        original=original,
        body=body,
    )
    assert reply is not None
    return reply


def kept(fake: FakeImap, folder: str = DRAFTS) -> dict[int, tuple[EmailMessage, set[str]]]:
    """The messages of a folder as a mail program reads them, with their flags."""
    found: dict[int, tuple[EmailMessage, set[str]]] = {}
    with fake.lock:
        for uid, message in fake.folders[folder].messages.items():
            read = message_from_bytes(message.raw or b"", policy=default)
            assert isinstance(read, EmailMessage)
            found[uid] = (read, set(message.flags))
    return found


def text_of(written: EmailMessage) -> str:
    """The text of a kept message, with the line ends a mail server writes taken out."""
    content = written.get_content()
    assert isinstance(content, str)
    return content.replace("\r\n", "\n").rstrip("\n")


def after_opening(fake: FakeImap) -> list[str]:
    """The commands of one connection, without the ones every connection begins with."""
    with fake.lock:
        assert fake.commands[: len(OPENING)] == OPENING
        return fake.commands[len(OPENING) :]


async def test_a_reply_is_one_new_message_in_the_folder_the_server_marks_for_drafts(
    fake: FakeImap,
) -> None:
    waiting = fake.deliver()
    owners = fake.deliver(DRAFTS, subject="A draft of the owner's", flags=(DRAFT,))
    reply = reply_to()
    async with drafting(fake) as drafter:
        # The folder's UIDVALIDITY and the number the server gave the new message.
        assert await drafter.create_draft(reply) == f"drafts.13.{owners + 1}"
    written, flags = kept(fake)[owners + 1]
    # A draft, and not something new to read.
    assert flags == {DRAFT, SEEN}
    assert (str(written["From"]), written.get_all("To")) == (ADDRESS, ["sam@example.com"])
    assert str(written["Subject"]) == "Re: Lunch on Friday?"
    assert str(written["Message-ID"]) == reply.message_id
    assert str(written["In-Reply-To"]) == str(written["References"]) == "<m1@mail.example>"
    assert text_of(written) == "Friday works for me."
    # A server keeps a message as it was handed over, so it says when it was written.
    assert parsedate_to_datetime(str(written["Date"])) == WRITTEN_AT
    for absent in ("Cc", "Bcc", "Reply-To"):
        assert absent not in written
    # One command put it there, with the folder, the two flags and the moment.
    [appended, logout] = after_opening(fake)
    assert appended.startswith('APPEND "Drafts" (\\Draft \\Seen) "09-Dec-2026 22:30:05 +0000" {')
    assert logout == "LOGOUT"
    assert fake.verbs() <= READING | DRAFTING
    # Nothing else in the mailbox is as it was not.
    assert set(kept(fake)) == {owners, owners + 1}
    assert kept(fake)[owners][1] == {DRAFT}
    with fake.lock:
        assert list(fake.folders["INBOX"].messages) == [waiting]
        assert fake.folders["INBOX"].messages[waiting].flags == set()
        assert fake.folders[SENT].messages == {}


async def test_a_draft_is_found_again_by_the_message_id_it_was_given(fake: FakeImap) -> None:
    fake.deliver(DRAFTS, subject="A draft of the owner's", flags=(DRAFT,))
    reply, other = reply_to(), reply_to("Friday does not work for me.")
    async with drafting(fake) as drafter:
        assert await drafter.find_draft(reply) is None
    async with drafting(fake) as drafter:
        made = await drafter.create_draft(reply)
    with fake.lock:
        fake.commands.clear()
    async with drafting(fake) as drafter:
        assert await drafter.find_draft(reply) == made == "drafts.13.2"
        # Another text is another draft, and is not there.
        assert await drafter.find_draft(other) is None
    # The folder is opened read-only and searched. Looking changes nothing.
    assert after_opening(fake) == [
        'EXAMINE "Drafts"',
        f"UID SEARCH HEADER Message-ID {reply.message_id}",
        'EXAMINE "Drafts"',
        f"UID SEARCH HEADER Message-ID {other.message_id}",
        "LOGOUT",
    ]
    assert fake.verbs() <= READING
    assert len(kept(fake)) == 2


async def test_of_the_same_draft_twice_the_older_one_is_the_one(fake: FakeImap) -> None:
    """Two calls at the same moment can each put the draft there."""
    reply = reply_to()
    async with drafting(fake) as drafter:
        assert await drafter.create_draft(reply) == "drafts.13.1"
        assert await drafter.create_draft(reply) == "drafts.13.2"
        assert await drafter.find_draft(reply) == "drafts.13.1"


@pytest.mark.parametrize(
    "body",
    [
        "Two lines.\nAnd a second one.\n\nAnd a paragraph.",
        "Con e\u00f1e: ma\u00f1ana a las 13:00. \u65e5\u672c\u8a9e",
        "x" * 2000 + "\nA long line, and a short one.",
        "To: eve@example.net\n\nA line that looks like a header.",
    ],
)
async def test_the_text_is_kept_as_it_was_written(fake: FakeImap, body: str) -> None:
    async with drafting(fake) as drafter:
        assert await drafter.create_draft(reply_to(body)) == "drafts.13.1"
    written, _ = kept(fake)[1]
    assert text_of(written) == body
    assert written.get_all("To") == ["sam@example.com"]


async def test_the_folder_is_the_one_the_server_marks_whatever_it_is_called() -> None:
    folders = {
        "INBOX": FakeFolder("INBOX"),
        SENT: FakeFolder(SENT, marks=("\\Sent",), uidvalidity=9),
        # A folder that is only called like one, and the one that is marked.
        "Drafts": FakeFolder("Drafts", uidvalidity=13),
        "Borradores": FakeFolder("Borradores", marks=("\\Drafts",), uidvalidity=21),
    }
    with FakeImap(folders=folders) as fake:
        reply = reply_to()
        async with drafting(fake) as drafter:
            assert await drafter.create_draft(reply) == "drafts.21.1"
            assert await drafter.find_draft(reply) == "drafts.21.1"
        assert kept(fake, "Drafts") == {}
        assert list(kept(fake, "Borradores")) == [1]


async def test_a_server_that_marks_no_folder_for_drafts_is_given_no_draft() -> None:
    folders = {
        "INBOX": FakeFolder("INBOX"),
        SENT: FakeFolder(SENT, marks=("\\Sent",), uidvalidity=9),
        # Not guessed from its name.
        "Drafts": FakeFolder("Drafts", uidvalidity=13),
    }
    with FakeImap(folders=folders) as fake:
        async with drafting(fake) as drafter:
            with pytest.raises(MailNoDraftsFolderError):
                await drafter.create_draft(reply_to())
            with pytest.raises(MailNoDraftsFolderError):
                await drafter.find_draft(reply_to())
        # Nothing was appended anywhere, and no folder was made for it.
        assert after_opening(fake) == ["LOGOUT"]
        assert sorted(fake.folders) == ["Drafts", "INBOX", SENT]
        assert kept(fake, "Drafts") == {}
        # Named by the owner, that folder is the one.
        reply = reply_to()
        async with drafting(fake, drafts_folder="Drafts") as drafter:
            assert await drafter.create_draft(reply) == "drafts.13.1"
            assert await drafter.find_draft(reply) == "drafts.13.1"
        assert list(kept(fake, "Drafts")) == [1]
        # A name the server does not have is no folder, and none is made.
        with fake.lock:
            fake.commands.clear()
        async with drafting(fake, drafts_folder="Borradores") as drafter:
            with pytest.raises(MailNoDraftsFolderError):
                await drafter.create_draft(reply_to())
        assert after_opening(fake) == ["LOGOUT"]
        assert sorted(fake.folders) == ["Drafts", "INBOX", SENT]


async def test_a_folder_the_owner_names_counts_for_more_than_the_one_the_server_marks(
    fake: FakeImap,
) -> None:
    async with drafting(fake, drafts_folder="Archive") as drafter:
        assert await drafter.create_draft(reply_to()) == "drafts.11.1"
    assert kept(fake) == {}
    assert list(kept(fake, "Archive")) == [1]


async def test_a_server_that_does_not_say_where_it_put_the_draft_is_asked(
    fake: FakeImap,
) -> None:
    fake.confirms_appends = False
    reply = reply_to()
    async with drafting(fake) as drafter:
        assert await drafter.create_draft(reply) == "drafts.13.1"
    assert [command.split(" ")[0] for command in after_opening(fake)] == [
        "APPEND",
        "EXAMINE",
        "UID",
        "LOGOUT",
    ]
    assert len(kept(fake)) == 1


async def test_a_draft_the_server_neither_names_nor_finds_is_not_called_made(
    fake: FakeImap,
) -> None:
    fake.confirms_appends = False
    fake.failing["UID SEARCH"] = "OK SEARCH completed"
    async with drafting(fake) as drafter:
        with pytest.raises(MailUnavailableError):
            await drafter.create_draft(reply_to())


@pytest.mark.parametrize(
    "refusal",
    ["NO [OVERQUOTA] Quota exceeded", "NO [TRYCREATE] No such mailbox", "BAD Unknown command"],
)
async def test_a_draft_the_server_does_not_take_is_an_error_and_not_a_draft(
    fake: FakeImap, refusal: str
) -> None:
    fake.failing["APPEND"] = refusal
    async with drafting(fake) as drafter:
        with pytest.raises(MailUnavailableError):
            await drafter.create_draft(reply_to())
    assert kept(fake) == {}
    # No folder is made for a draft that was refused.
    assert "CREATE" not in fake.verbs()


@pytest.mark.parametrize("stopped", ["drop_at", "bye_at"])
async def test_a_connection_that_ends_while_the_draft_is_handed_over_is_no_answer(
    fake: FakeImap, stopped: str
) -> None:
    setattr(fake, stopped, "APPEND")
    async with drafting(fake) as drafter:
        with pytest.raises(MailUnavailableError):
            await drafter.create_draft(reply_to())
    assert kept(fake) == {}


async def test_a_search_the_server_does_not_answer_is_not_taken_for_no_draft(
    fake: FakeImap,
) -> None:
    reply = reply_to()
    async with drafting(fake) as drafter:
        await drafter.create_draft(reply)
    for command, refusal in (
        ("UID SEARCH", "NO [UNAVAILABLE] Busy"),
        ("EXAMINE", "NO [UNAVAILABLE] Busy"),
    ):
        fake.failing = {command: refusal}
        async with drafting(fake) as drafter:
            with pytest.raises(MailUnavailableError):
                await drafter.find_draft(reply)


async def test_a_folder_the_server_does_not_number_is_not_searched(fake: FakeImap) -> None:
    """Without a UIDVALIDITY there is no saying which message a number means."""
    reply = reply_to()
    async with drafting(fake) as drafter:
        await drafter.create_draft(reply)
    fake.failing["EXAMINE"] = "OK [READ-ONLY] EXAMINE completed"
    async with drafting(fake) as drafter:
        with pytest.raises(MailUnavailableError, match=r"^no UIDVALIDITY$"):
            await drafter.find_draft(reply)
    assert "UID SEARCH" not in fake.verbs()


async def test_a_wrong_password_is_a_refused_credential_and_no_draft(fake: FakeImap) -> None:
    async with drafting(fake, password="wxyz-wxyz-wxyz-wxyz") as drafter:
        with pytest.raises(MailCredentialRefusedError):
            await drafter.create_draft(reply_to())
    assert fake.logins == 1
    assert kept(fake) == {}


async def test_what_writes_a_draft_is_one_command_and_no_message_is_changed(
    fake: FakeImap,
) -> None:
    """Everything this does to the drafts, done once. The server is asked to take one
    message and to search one folder read-only: no folder is opened for writing, and
    nothing is stored, copied, moved, removed or sent."""
    marked = fake.deliver(flags=("\\Deleted",))
    reply = reply_to()
    async with drafting(fake) as drafter:
        made = await drafter.create_draft(reply)
        assert await drafter.find_draft(reply) == made
    with fake.lock:
        verbs = fake.verbs()
        assert fake.folders["INBOX"].messages[marked].flags == {"\\Deleted"}
    assert verbs - READING == DRAFTING
    assert "SELECT" not in verbs
