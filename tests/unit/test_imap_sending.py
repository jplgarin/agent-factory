"""Sending a draft of a mailbox on an IMAP server (SPEC 5.1, ADR 0006): against an IMAP
server and an SMTP server on local sockets.

What a mail program does around a send is done here. The draft is read and compared with
the reply before anything goes out. The reply is handed to the SMTP server for one
recipient. Then the message is put into the folder of sent mail and the draft taken out of
the drafts: moved, and never only removed. Every message is synthetic.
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
    MailDraftGoneError,
    MailError,
    MailNotSentError,
    MailUnavailableError,
)
from core.mail.reply import ReplyDraft, as_message, build_reply, says_the_same
from integrations.mail.imap import ImapAccount, ImapServer
from integrations.mail.imap_changes import ChangingSession, ImapSender, ImapWriter
from integrations.mail.smtp import SmtpAccount, SmtpServer
from tests.fixtures import smtp_fake
from tests.fixtures.imap_fake import (
    ADDRESS,
    CHANGING,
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
from tests.fixtures.smtp_fake import FakeSmtp

SEEN, DELETED = "\\Seen", "\\Deleted"
WRITTEN_AT = datetime(2026, 12, 9, 22, 30, 5, tzinfo=UTC)
SENT_AT = datetime(2026, 12, 10, 21, 5, 40, tzinfo=UTC)
SAM = "sam@example.com"


@pytest.fixture
def imap() -> Iterator[FakeImap]:
    with FakeImap() as server:
        yield server


@pytest.fixture
def smtp() -> Iterator[FakeSmtp]:
    with FakeSmtp(login=ADDRESS) as server:
        yield server


def account(imap: FakeImap, **settings: str | None) -> ImapAccount:
    return ImapAccount(ImapServer("127.0.0.1", imap.port), LOGIN, PASSWORD, **settings)


@asynccontextmanager
async def sending(
    imap: FakeImap, smtp: FakeSmtp, **settings: str | None
) -> AsyncIterator[ImapSender]:
    """A connection for one send, closed after it, as the owner's send uses one."""
    sender = ImapSender(
        ChangingSession(account(imap, **settings), plain_connect()),
        SmtpAccount(SmtpServer("127.0.0.1", smtp.port), ADDRESS, PASSWORD),
        smtp_fake.plain_connect(1.0),
        lambda: SENT_AT,
    )
    try:
        yield sender
    finally:
        await sender.close()


def reply_to(body: str = "Friday works for me.") -> ReplyDraft:
    original = MessageMeta(
        provider_id="inbox.7.1",
        message_id="<m1@mail.example>",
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


async def drafted(imap: FakeImap, reply: ReplyDraft) -> str:
    """The draft of the reply in the mailbox, written the way the tool writes it."""
    writer = ImapWriter(ChangingSession(account(imap), plain_connect()), lambda: WRITTEN_AT)
    try:
        draft_id = await writer.create_draft(reply)
    finally:
        await writer.close()
    assert draft_id is not None
    with imap.lock:
        imap.commands.clear()
    return draft_id


def kept(imap: FakeImap, folder: str) -> dict[int, tuple[bytes, set[str]]]:
    """The messages of a folder, byte for byte, with their flags."""
    with imap.lock:
        return {
            uid: (message.raw or b"", set(message.flags))
            for uid, message in imap.folders[folder].messages.items()
        }


def crlf(message: EmailMessage) -> bytes:
    return message.as_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def changed(reply: ReplyDraft, **headers: str) -> bytes:
    """The draft as a mail program saves it after somebody changed it: under the same
    Message-ID, with something else in it."""
    message = message_from_bytes(as_message(reply, date=WRITTEN_AT), policy=default)
    assert isinstance(message, EmailMessage)
    for name, value in headers.items():
        del message[name]
        message[name] = value
    return crlf(message)


# Looking at the draft before anything goes out


async def test_a_draft_nobody_touched_is_held_and_looking_changes_nothing(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    before = kept(imap, DRAFTS)
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
    # Read-only: the folder was not opened for writing, and nothing was stored.
    assert imap.verbs() <= READING
    assert kept(imap, DRAFTS) == before
    assert smtp.commands == []


async def test_a_draft_that_was_sent_or_thrown_away_by_hand_is_not_held(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    with imap.lock:
        imap.folders[DRAFTS].messages.clear()
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) == "gone"
        # And what was not found is not sent, whoever asks.
        with pytest.raises(MailDraftGoneError):
            await sender.send_draft(reply, draft_id)
        assert await sender.file_sent(reply, draft_id) is False
    assert smtp.commands == []


@pytest.mark.parametrize(
    ("headers", "word"),
    [
        ({"To": "eve@example.net"}, "recipient"),
        ({"Cc": "eve@example.net"}, "other headers"),
        ({"Subject": "Re: Other"}, "subject"),
    ],
)
async def test_a_draft_saved_again_with_something_changed_is_not_held(
    imap: FakeImap, smtp: FakeSmtp, headers: dict[str, str], word: str
) -> None:
    """A mail program that saves a changed draft may keep its Message-ID. Finding the
    name is not enough: what is found is read."""
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    with imap.lock:
        imap.folders[DRAFTS].messages.clear()
    imap.deliver(DRAFTS, raw=changed(reply, **headers), flags=(DRAFT, SEEN), days_old=0)
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) == word
    assert smtp.commands == []


async def test_of_a_changed_copy_and_the_draft_itself_the_draft_is_the_one_held(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    with imap.lock:
        imap.folders[DRAFTS].messages.clear()
    other = imap.deliver(
        DRAFTS, raw=changed(reply, Cc="eve@example.net"), flags=(DRAFT,), days_old=0
    )
    await drafted(imap, reply)
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, "drafts.13.1") is None
        await sender.send_draft(reply, "drafts.13.1")
        assert await sender.file_sent(reply, "drafts.13.1") is True
    # The changed copy is somebody's own work. It stays, and it was not what went out.
    assert list(kept(imap, DRAFTS)) == [other]
    assert smtp.taken[0].recipients == (SAM,)


async def test_a_folder_that_was_numbered_anew_still_holds_the_draft(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    with imap.lock:
        imap.folders[DRAFTS].uidvalidity += 1
    async with sending(imap, smtp) as sender:
        # Not where the record says, and there all the same.
        assert await sender.draft_differs(reply, draft_id) is None
        await sender.send_draft(reply, draft_id)
        assert await sender.file_sent(reply, draft_id) is True
    assert kept(imap, DRAFTS) == {}


async def test_a_mailbox_without_a_folder_for_drafts_holds_none(smtp: FakeSmtp) -> None:
    folders = {"INBOX": FakeFolder("INBOX"), SENT: FakeFolder(SENT, marks=("\\Sent",))}
    with FakeImap(folders=folders) as imap:
        async with sending(imap, smtp) as sender:
            with pytest.raises(MailError):
                await sender.draft_differs(reply_to(), "drafts.13.1")
    assert smtp.commands == []


# Sending it


async def test_the_reply_goes_out_to_the_one_it_was_written_to_as_it_was_shown(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to("Friday works for me.\nSee you at one.")
    draft_id = await drafted(imap, reply)
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        assert await sender.send_draft(reply, draft_id) is None
    (taken,) = smtp.taken
    # One recipient, named by code when the draft was written. From the mailbox itself.
    assert (taken.sender, taken.recipients) == (ADDRESS, (SAM,))
    assert says_the_same(taken.message, reply)
    went = message_from_bytes(taken.message, policy=default)
    assert (str(went["To"]), str(went["From"])) == (SAM, ADDRESS)
    assert went["Cc"] is None
    assert went["Bcc"] is None
    # It carries the draft's own name, the message it answers, and the moment it left.
    assert str(went["Message-ID"]) == reply.message_id
    assert str(went["In-Reply-To"]) == "<m1@mail.example>"
    assert parsedate_to_datetime(str(went["Date"])) == SENT_AT
    assert smtp.verbs() == ["EHLO", "AUTH", "MAIL", "RCPT", "DATA", "QUIT"]


async def test_a_send_that_was_not_preceded_by_a_look_sends_nothing(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    async with sending(imap, smtp) as sender:
        with pytest.raises(MailDraftGoneError):
            await sender.send_draft(reply, draft_id)
    assert smtp.commands == []


async def test_a_refusal_by_the_sending_server_is_certain_and_leaves_the_mailbox_alone(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    before = kept(imap, DRAFTS), kept(imap, SENT)
    smtp.refuse = smtp_fake.RECIPIENT
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        with pytest.raises(MailNotSentError, match="recipient refused 550"):
            await sender.send_draft(reply, draft_id)
        # Nothing went out, so there is nothing to file: the draft stays a draft.
        assert await sender.file_sent(reply, draft_id) is False
    assert (kept(imap, DRAFTS), kept(imap, SENT)) == before
    assert smtp.taken == []


async def test_no_answer_from_the_sending_server_is_not_called_a_refusal(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    smtp.silent = smtp_fake.TAKEN_AND_SILENT
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        with pytest.raises(MailUnavailableError) as cut_off:
            await sender.send_draft(reply, draft_id)
        assert not isinstance(cut_off.value, MailNotSentError)
        assert await sender.file_sent(reply, draft_id) is False
    # It went out. Nobody here knows, and the draft is left where it is.
    assert len(smtp.taken) == 1
    assert len(kept(imap, DRAFTS)) == 1


# Tidying the mailbox after it


async def test_after_a_send_the_message_is_in_sent_mail_and_the_draft_out_of_the_drafts(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    # Other things in the drafts: a draft of the owner's, and one that another mail
    # program marked for deletion and did not remove yet.
    own = imap.deliver(DRAFTS, subject="My own draft", flags=(DRAFT,), days_old=0)
    marked = imap.deliver(DRAFTS, subject="On its way out", flags=(DRAFT, DELETED), days_old=0)
    draft_id = await drafted(imap, reply)
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        await sender.send_draft(reply, draft_id)
        assert await sender.file_sent(reply, draft_id) is True
    # In sent mail: what went out, byte for byte, marked as read and not as a draft.
    ((filed, flags),) = kept(imap, SENT).values()
    assert filed == smtp.taken[0].message
    assert flags == {SEEN}
    # Out of the drafts: this draft and no other. A plain EXPUNGE would have taken the
    # marked one with it.
    assert list(kept(imap, DRAFTS)) == [own, marked]
    # Nothing but what reading, changing one message and appending one take.
    assert imap.verbs() <= READING | CHANGING | DRAFTING
    assert not imap.verbs() & {"EXPUNGE", "CLOSE", "DELETE", "RENAME", "UID COPY", "UID MOVE"}
    assert imap.count("APPEND") == 1
    assert imap.count("UID EXPUNGE") == 1


async def test_a_server_that_kept_what_it_sent_is_not_given_a_second_copy(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        await sender.send_draft(reply, draft_id)
        # The server files what it sends, as some do.
        imap.deliver(SENT, raw=smtp.taken[0].message, flags=(SEEN,), days_old=0)
        assert await sender.file_sent(reply, draft_id) is True
    assert len(kept(imap, SENT)) == 1
    assert imap.count("APPEND") == 0
    assert kept(imap, DRAFTS) == {}


async def test_a_server_that_cannot_remove_one_message_keeps_the_draft(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    """Without UID EXPUNGE the only way to take a message out removes every message that
    is marked for deletion. So the draft stays, and the owner is told."""
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    marked = imap.deliver(DRAFTS, subject="On its way out", flags=(DRAFT, DELETED), days_old=0)
    imap.after_login = tuple(word for word in imap.after_login if word != "UIDPLUS")
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        await sender.send_draft(reply, draft_id)
        assert await sender.file_sent(reply, draft_id) is False
    # The message is in sent mail all the same.
    assert len(kept(imap, SENT)) == 1
    assert sorted(kept(imap, DRAFTS)) == sorted([int(draft_id.rpartition(".")[2]), marked])
    assert "UID STORE" not in imap.verbs()
    assert not imap.verbs() & {"EXPUNGE", "CLOSE", "UID EXPUNGE"}


async def test_a_draft_is_not_taken_out_while_the_message_is_not_in_sent_mail(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    imap.failing["APPEND"] = "NO [OVERQUOTA] Quota exceeded"
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        await sender.send_draft(reply, draft_id)
        with pytest.raises(MailError):
            await sender.file_sent(reply, draft_id)
    assert kept(imap, SENT) == {}
    assert len(kept(imap, DRAFTS)) == 1
    assert "UID EXPUNGE" not in imap.verbs()


async def test_a_mailbox_without_a_folder_of_sent_mail_keeps_the_draft(smtp: FakeSmtp) -> None:
    """Nowhere to put what went out, so the draft is the one copy there is. It stays."""
    folders = {
        "INBOX": FakeFolder("INBOX"),
        DRAFTS: FakeFolder(DRAFTS, marks=("\\Drafts",), uidvalidity=13),
    }
    reply = reply_to()
    with FakeImap(folders=folders) as imap:
        draft_id = await drafted(imap, reply)
        async with sending(imap, smtp) as sender:
            assert await sender.draft_differs(reply, draft_id) is None
            await sender.send_draft(reply, draft_id)
            assert await sender.file_sent(reply, draft_id) is False
        assert len(kept(imap, DRAFTS)) == 1
        assert imap.count("APPEND") == 0
        assert "UID EXPUNGE" not in imap.verbs()
    assert len(smtp.taken) == 1


async def test_a_draft_somebody_took_out_meanwhile_is_tidied_all_the_same(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        await sender.send_draft(reply, draft_id)
        with imap.lock:
            imap.folders[DRAFTS].messages.clear()
        assert await sender.file_sent(reply, draft_id) is True
    assert len(kept(imap, SENT)) == 1
    assert "UID EXPUNGE" not in imap.verbs()


async def test_a_folder_numbered_anew_after_the_look_keeps_its_messages(
    imap: FakeImap, smtp: FakeSmtp
) -> None:
    reply = reply_to()
    draft_id = await drafted(imap, reply)
    async with sending(imap, smtp) as sender:
        assert await sender.draft_differs(reply, draft_id) is None
        await sender.send_draft(reply, draft_id)
        with imap.lock:
            imap.folders[DRAFTS].uidvalidity += 1
        # The number no longer names the draft for certain. Nothing is removed by it.
        assert await sender.file_sent(reply, draft_id) is False
    assert len(kept(imap, DRAFTS)) == 1
    assert "UID EXPUNGE" not in imap.verbs()
