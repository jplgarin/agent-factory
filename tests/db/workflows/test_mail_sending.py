"""The owner's send of a draft (SPEC 5.1, PLAN M5a-4d-3), inside a space's worker: the real
database behind it, and Google, Gmail, an IMAP server and an SMTP server played by fakes.
The fake Gmail and the SMTP server keep every message that leaves a mailbox, so each test
can say what went out and to whom.

No agent sends. An agent's tool writes the draft. What sends it is asked for by the owner
alone, under the seal of what he was shown, and it sends that one draft once. Every address
and text is synthetic."""

import asyncio
import json
import uuid
from datetime import timedelta
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default
from typing import Any

import asyncpg
import httpx
import pytest
from structlog.testing import capture_logs
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError

from apps.gateway.runs import TemporalRuns
from apps.shared.space_config import ConfigFileError
from apps.worker import mail_sending
from apps.worker.mail_messages import MailboxStatusRequest, SyncMailbox, SyncOutcome
from apps.worker.mail_send_messages import (
    DRAFTS_WORKFLOW,
    SEND_WORKFLOW,
    SHOW_WORKFLOW,
    DraftSent,
    DraftShown,
    DraftsListed,
    ListDrafts,
    SendDraft,
    SendOutcome,
    ShowDraft,
)
from apps.worker.mail_sending import ORDER_OPEN_FOR, MailSendActivities
from core.domain.mail import MailProviderKind
from core.domain.space import Space
from core.mail.reply import draft_key
from db.mail import claim_send, note_draft_made, record_draft
from integrations.mail.gmail import GmailProvider
from integrations.mail.imap_changes import ImapSender
from integrations.mail.tools import MAIL_TOOLS, CreateDraftInput
from tests.db.workflows.conftest import Bench, Harness, MailAuth
from tests.fixtures import imap_fake, smtp_fake
from tests.fixtures.gmail_fake import not_enabled

REPLY = "Friday works for me. See you at one."
EVE = "eve@example.net"
OWNER = "owner"
SEND = "drafts.send"
# Text that must stay out of every log line and out of the audit log.
PRIVATE = "The door code is 4471"


async def sync(mail: MailAuth, box: str) -> None:
    synced = await mail.sync.sync(SyncMailbox(space=mail.space, mailbox_id=box))
    assert synced.outcome is SyncOutcome.OK


@pytest.fixture
async def sends(mail_auth: MailAuth) -> str:
    """An authorised Gmail mailbox whose owner switched shadow mode off and sending on."""
    mailbox_id = mail_auth.add_mailbox(shadow=False)
    mail_auth.set_sending(mailbox_id, True)
    await mail_auth.authorise(mailbox_id)
    return mailbox_id


async def a_draft(mail: MailAuth, box: str, body: str = REPLY, message_id: str = "m1") -> str:
    """A message in the mailbox and in its copy, and an agent's draft of a reply to it,
    written with the tool an agent has. Returns the draft's ID."""
    if message_id not in mail.gmail.messages:
        mail.gmail.deliver(message_id)
    await sync(mail, box)
    wanted = CreateDraftInput(mailbox_id=box, message_id=message_id, body=body)
    answer = await mail.tools.create_draft(wanted)
    assert answer.is_error is False, answer.text
    return str(json.loads(answer.text)["draft_id"])


async def show(mail: MailAuth, draft_id: str) -> DraftShown:
    return await mail.sending.show(ShowDraft(space=mail.space, draft_id=draft_id))


async def send(
    mail: MailAuth,
    draft_id: str,
    seal: str | None = None,
    *,
    sending: MailSendActivities | None = None,
    ordered: bool = True,
) -> DraftSent:
    """What `af mail send` does once the owner has typed the word: the gateway writes his
    order down and asks the worker for the send, under the seal the draft was shown
    under. With `ordered=False` only the worker is asked, as by somebody who reached
    Temporal without going through the gateway."""
    if seal is None:
        shown = await show(mail, draft_id)
        assert shown.seal is not None, shown
        seal = shown.seal
    if ordered:
        await mail.order_send(draft_id, seal)
    request = SendDraft(space=mail.space, draft_id=draft_id, seal=seal, requested_by=OWNER)
    return await (sending or mail.sending).send(request)


async def on_record(bench: Bench, box: str) -> list[tuple[str, str | None]]:
    """What `mail_sends` holds for a mailbox: how far each send got, and what the provider
    calls the message."""
    rows = await bench.conn.fetch(
        "SELECT state, provider_message_id FROM mail_sends WHERE mailbox_id = $1 ORDER BY asked_at",
        box,
    )
    return [(row["state"], row["provider_message_id"]) for row in rows]


async def audited(bench: Bench, box: str) -> list[tuple[str, str]]:
    """The entries of the audit log about sends from a mailbox: who, and how far."""
    rows = await bench.conn.fetch(
        "SELECT actor, payload FROM audit_events WHERE event_type = 'mail_send' ORDER BY seq"
    )
    said = [(row["actor"], json.loads(row["payload"])) for row in rows]
    return [(actor, entry["stage"]) for actor, entry in said if entry["mailbox_id"] == box]


def went_out(mail: MailAuth) -> list[tuple[str, str]]:
    """Every message that left the mailbox: who it went to, and what it says."""
    return [(str(sent["To"]), sent.get_content().strip()) for sent in mail.gmail.sent]


# Looking at the drafts


async def test_the_owner_is_shown_a_draft_as_its_recipient_would_get_it(
    mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    assert draft_id == draft_key(mail_auth.space, sends, "m1", REPLY)
    asked = len(mail_auth.gmail.calls)
    shown = await show(mail_auth, draft_id)
    assert shown.outcome is SendOutcome.OK
    assert (shown.draft_id, shown.mailbox_id) == (draft_id, sends)
    # To the sender of the message it answers, from the mailbox, under its subject.
    assert (shown.sender, shown.to) == (f"{sends}@example.com", "sam@example.com")
    assert (shown.subject, shown.body) == ("Re: Lunch on Friday?", REPLY)
    assert (shown.shadow, shown.sending, shown.send_state) == (False, True, None)
    assert shown.seal is not None
    assert shown.made_at is not None
    # The beginning of its ID names it too, and it is the same draft under the same seal.
    assert await show(mail_auth, draft_id[:8]) == shown
    # Looking asks the mailbox nothing.
    assert len(mail_auth.gmail.calls) == asked
    listed = await mail_auth.sending.drafts(ListDrafts(space=mail_auth.space))
    assert listed.configured
    mine = [draft for draft in listed.drafts if draft.mailbox_id == sends]
    assert [(d.draft_id, d.to, d.subject, d.send_state) for d in mine] == [
        (draft_id, "sam@example.com", "Re: Lunch on Friday?", None)
    ]
    assert len(mail_auth.gmail.calls) == asked


async def test_two_drafts_have_two_seals_and_a_beginning_of_both_names_neither(
    mail_auth: MailAuth, sends: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await a_draft(mail_auth, sends)
    second = await a_draft(mail_auth, sends, "Not this week.")
    one, other = await show(mail_auth, first), await show(mail_auth, second)
    assert one.seal != other.seal
    assert (one.body, other.body) == (REPLY, "Not this week.")

    async def both(*_: object, **__: object) -> list[Any]:
        return [object(), object()]

    monkeypatch.setattr("apps.worker.mail_sending.drafts_called", both)
    assert (await show(mail_auth, first[:8])).outcome is SendOutcome.AMBIGUOUS


async def test_a_draft_that_was_only_recorded_in_shadow_mode_is_no_draft_to_send(
    mail_auth: MailAuth,
) -> None:
    box = mail_auth.add_mailbox()
    mail_auth.set_sending(box, True)
    await mail_auth.authorise(box)
    draft_id = await a_draft(mail_auth, box)
    assert mail_auth.gmail.drafts == {}
    assert (await show(mail_auth, draft_id)).outcome is SendOutcome.NO_SUCH_DRAFT
    assert (await send(mail_auth, draft_id, "0" * 64)).outcome is SendOutcome.NO_SUCH_DRAFT
    listed = await mail_auth.sending.drafts(ListDrafts(space=mail_auth.space))
    assert all(draft.mailbox_id != box for draft in listed.drafts)
    assert went_out(mail_auth) == []


async def test_a_draft_nobody_wrote_is_no_draft(mail_auth: MailAuth, sends: str) -> None:
    assert (await show(mail_auth, "0" * 12)).outcome is SendOutcome.NO_SUCH_DRAFT
    assert (await send(mail_auth, "0" * 64, "0" * 64)).outcome is SendOutcome.NO_SUCH_DRAFT


# Sending the one the owner approved


async def test_the_draft_the_owner_approved_is_sent_once_to_the_one_it_was_written_to(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    gmail = mail_auth.gmail
    draft_id = await a_draft(mail_auth, sends)
    gmail.writes.clear()
    with capture_logs() as logs:
        sent = await send(mail_auth, draft_id)
    assert sent == DraftSent(outcome=SendOutcome.SENT, mailbox_id=sends, filed=True)
    # One message left the mailbox: the reply, to the sender of the message it answers.
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]
    (went,) = gmail.sent
    assert isinstance(went, EmailMessage)
    assert (str(went["From"]), str(went["Subject"])) == (
        f"{sends}@example.com",
        "Re: Lunch on Friday?",
    )
    assert went["Cc"] is None
    assert went["Bcc"] is None
    # One request sent it, which named the draft and carried nothing else. The draft
    # left the drafts, and the message it answers is as it was.
    assert gmail.writes == [(SEND, {"id": "r1"})]
    assert gmail.drafts == {}
    assert gmail.messages["m1"]["labelIds"] == ["INBOX", "UNREAD", "CATEGORY_PERSONAL"]
    # Written down as begun, then as sent, with the owner's name to both, and under
    # the seal he was shown the draft under.
    assert await on_record(bench, sends) == [("sent", "sent1")]
    kept = await bench.conn.fetchrow(
        "SELECT asked_by, seal, draft_key FROM mail_sends WHERE mailbox_id = $1", sends
    )
    assert kept is not None
    assert (kept["asked_by"], kept["draft_key"]) == (OWNER, draft_id)
    assert kept["seal"] == (await show(mail_auth, draft_id)).seal
    assert await audited(bench, sends) == [(OWNER, "asked"), (OWNER, "sent")]
    assert (await show(mail_auth, draft_id)).send_state == "sent"
    said = [entry for entry in logs if entry["event"] == "mail_send"]
    assert [(e["mailbox_id"], e["outcome"], e["draft_id"]) for e in said] == [
        (sends, "sent", draft_id[:12])
    ]


async def test_a_draft_that_was_sent_is_not_sent_again(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.SENT
    asked = mail_auth.gmail.count(SEND)
    for _ in range(2):
        assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.ALREADY_SENT
    # Not even asked of Gmail, which no longer holds the draft anyway.
    assert mail_auth.gmail.count(SEND) == asked
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]
    assert await on_record(bench, sends) == [("sent", "sent1")]
    assert await audited(bench, sends) == [(OWNER, "asked"), (OWNER, "sent")]


async def test_of_two_requests_for_one_draft_at_the_same_moment_one_sends(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    ended = await asyncio.gather(*(send(mail_auth, draft_id, seal) for _ in range(4)))
    assert [sent.outcome for sent in ended].count(SendOutcome.SENT) == 1
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]
    assert await on_record(bench, sends) == [("sent", "sent1")]


async def test_a_request_that_comes_second_by_a_moment_sends_nothing(
    bench: Bench, mail_auth: MailAuth, sends: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests may both find the draft unsent and in its place. What decides is who
    writes down first that the send is begun. The other one stops there."""
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    assert seal is not None
    look = GmailProvider.draft_differs

    async def and_another_begins_meanwhile(
        self: GmailProvider, reply: Any, draft: str
    ) -> str | None:
        differs = await look(self, reply, draft)
        async with mail_auth.engine.begin() as conn:
            assert await claim_send(
                conn, mail_auth.space, sends, draft_id, seal=seal, asked_by="another request"
            )
        return differs

    monkeypatch.setattr(GmailProvider, "draft_differs", and_another_begins_meanwhile)
    assert await send(mail_auth, draft_id, seal) == DraftSent(
        outcome=SendOutcome.EARLIER_UNKNOWN, mailbox_id=sends
    )
    assert mail_auth.gmail.count(SEND) == 0
    assert went_out(mail_auth) == []
    # Nothing of this request was written down: not in the table, not in the audit log.
    assert await on_record(bench, sends) == [("asked", None)]
    assert await audited(bench, sends) == []


async def test_a_yes_from_gmail_that_names_no_message_is_written_down_as_sent(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.gmail.fail(SEND, httpx.Response(200, json={}))
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.SENT
    assert await on_record(bench, sends) == [("sent", None)]
    assert await audited(bench, sends) == [(OWNER, "asked"), (OWNER, "sent")]
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.ALREADY_SENT
    assert mail_auth.gmail.count(SEND) == 1


async def test_the_text_of_a_draft_reaches_no_log_and_not_the_audit_log(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends, f"{PRIVATE}. See you there.")
    with capture_logs() as logs:
        shown = await show(mail_auth, draft_id)
        assert (await send(mail_auth, draft_id, shown.seal)).outcome is SendOutcome.SENT
    assert shown.body is not None
    assert PRIVATE in shown.body
    rows = await bench.conn.fetch(
        "SELECT payload FROM audit_events WHERE event_type = 'mail_send'"
        " AND payload LIKE '%' || $1 || '%'",
        sends,
    )
    assert len(rows) == 2
    sends_rows = await bench.conn.fetch("SELECT * FROM mail_sends WHERE mailbox_id = $1", sends)
    for kept in (str(logs), str([dict(row) for row in rows]), str([dict(r) for r in sends_rows])):
        assert PRIVATE not in kept
        assert "sam@example.com" not in kept
        assert "Lunch" not in kept


# What stops a send before the mailbox is asked


async def test_nothing_is_sent_from_a_mailbox_in_shadow_mode(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    # The owner puts the mailbox back into shadow mode. Sending is still switched on.
    mail_auth.set_shadow(sends, True)
    asked = len(mail_auth.gmail.calls)
    assert await send(mail_auth, draft_id, seal) == DraftSent(
        outcome=SendOutcome.SHADOW_MODE, mailbox_id=sends
    )
    assert (await show(mail_auth, draft_id)).shadow is True
    assert len(mail_auth.gmail.calls) == asked
    assert went_out(mail_auth) == []
    assert await on_record(bench, sends) == []
    assert await audited(bench, sends) == []


async def test_nothing_is_sent_from_a_mailbox_whose_owner_did_not_switch_sending_on(
    bench: Bench, mail_auth: MailAuth
) -> None:
    box = mail_auth.add_mailbox(shadow=False)
    await mail_auth.authorise(box)
    draft_id = await a_draft(mail_auth, box)
    shown = await show(mail_auth, draft_id)
    assert (shown.outcome, shown.sending) == (SendOutcome.OK, False)
    asked = len(mail_auth.gmail.calls)
    assert (await send(mail_auth, draft_id, shown.seal)).outcome is SendOutcome.SENDING_OFF
    assert len(mail_auth.gmail.calls) == asked
    assert went_out(mail_auth) == []
    assert await on_record(bench, box) == []
    # Switched on, the same request goes through: the file is read each time.
    mail_auth.set_sending(box, True)
    assert (await send(mail_auth, draft_id, shown.seal)).outcome is SendOutcome.SENT
    # And switched off again, nothing more does.
    mail_auth.set_sending(box, False)
    other = await a_draft(mail_auth, box, "Not this week.")
    assert (await send(mail_auth, other)).outcome is SendOutcome.SENDING_OFF
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]


@pytest.mark.parametrize("seal", ["0" * 64, "f" * 64])
async def test_a_send_under_another_seal_than_the_drafts_sends_nothing(
    bench: Bench, mail_auth: MailAuth, sends: str, seal: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    asked = len(mail_auth.gmail.calls)
    assert await send(mail_auth, draft_id, seal) == DraftSent(
        outcome=SendOutcome.NOT_AS_SHOWN, mailbox_id=sends
    )
    assert len(mail_auth.gmail.calls) == asked
    assert went_out(mail_auth) == []
    assert await on_record(bench, sends) == []


async def test_the_seal_of_one_draft_sends_no_other(mail_auth: MailAuth, sends: str) -> None:
    first = await a_draft(mail_auth, sends)
    second = await a_draft(mail_auth, sends, "Not this week.")
    seal = (await show(mail_auth, first)).seal
    assert (await send(mail_auth, second, seal)).outcome is SendOutcome.NOT_AS_SHOWN
    assert went_out(mail_auth) == []


async def test_a_draft_whose_mailbox_changed_its_address_is_not_what_was_shown(
    mail_auth: MailAuth, sends: str
) -> None:
    """Who a reply is from is part of what the owner approved."""
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.change(sends, address="another.address@example.com")
    again = await show(mail_auth, draft_id)
    assert again.outcome is SendOutcome.OK
    assert again.sender == "another.address@example.com"
    assert again.seal != seal
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.NOT_AS_SHOWN
    assert went_out(mail_auth) == []


async def test_a_draft_whose_message_left_the_copy_cannot_be_shown_and_is_not_sent(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.gmail.delete("m1")
    await sync(mail_auth, sends)
    shown = await show(mail_auth, draft_id)
    assert shown.outcome is SendOutcome.NOT_KEPT
    assert (shown.draft_id, shown.mailbox_id) == (draft_id, sends)
    assert (shown.to, shown.subject, shown.body, shown.seal) == (None, None, None, None)
    assert await send(mail_auth, draft_id, seal) == DraftSent(
        outcome=SendOutcome.NOT_KEPT, mailbox_id=sends
    )
    listed = await mail_auth.sending.drafts(ListDrafts(space=mail_auth.space))
    (mine,) = [draft for draft in listed.drafts if draft.mailbox_id == sends]
    assert (mine.draft_id, mine.to, mine.subject) == (draft_id, None, None)
    assert went_out(mail_auth) == []
    assert await on_record(bench, sends) == []


async def test_a_draft_the_copy_no_longer_makes_the_same_reply_of_is_not_sent(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    """A draft is shown by building the reply again from the copy. If that no longer
    gives the reply that was written, there is nothing to show that is sure to be what
    the mailbox holds, and nothing is sent."""
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    # The sender line of the answered message is one no reply can be addressed from.
    await bench.conn.execute(
        "UPDATE mail_messages SET sender = 'undisclosed-recipients:;' WHERE mailbox_id = $1",
        sends,
    )
    assert (await show(mail_auth, draft_id)).outcome is SendOutcome.NOT_KEPT
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.NOT_KEPT
    # A draft on record under a key that is not the one its text and its message make.
    odd = "0d" * 32
    async with mail_auth.engine.begin() as conn:
        await record_draft(
            conn, mail_auth.space, sends, reply_to="m1", key=odd, body=REPLY, shadow=False
        )
        await note_draft_made(conn, mail_auth.space, sends, odd, "r9")
    await bench.conn.execute(
        "UPDATE mail_messages SET sender = 'Sam Sender <sam@example.com>' WHERE mailbox_id = $1",
        sends,
    )
    assert (await show(mail_auth, draft_id)).outcome is SendOutcome.OK
    assert (await show(mail_auth, odd)).outcome is SendOutcome.NOT_KEPT
    assert (await send(mail_auth, odd, seal)).outcome is SendOutcome.NOT_KEPT
    assert went_out(mail_auth) == []


async def test_a_mailbox_whose_own_address_no_reply_is_written_from_sends_nothing(
    mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.change(sends, address="j\u00fcrgen@example.com")
    assert (await show(mail_auth, draft_id)).outcome is SendOutcome.NOT_KEPT
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.NOT_KEPT
    assert went_out(mail_auth) == []


async def test_a_draft_whose_text_retention_deleted_cannot_be_shown_and_is_not_sent(
    superuser: Any, mail_auth: MailAuth, sends: str
) -> None:
    body = f"A text of its own for {sends}."
    draft_id = await a_draft(mail_auth, sends, body)
    seal = (await show(mail_auth, draft_id)).seal
    await superuser.execute(
        "DELETE FROM message_content WHERE content = convert_to($1, 'UTF8')", body
    )
    assert (await show(mail_auth, draft_id)).outcome is SendOutcome.NOT_KEPT
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.NOT_KEPT
    assert went_out(mail_auth) == []


async def test_a_draft_of_a_mailbox_the_space_no_longer_has_is_not_sent(
    mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.mailboxes[:] = [m for m in mail_auth.mailboxes if m.id != sends]
    assert (await show(mail_auth, draft_id)).outcome is SendOutcome.UNKNOWN_MAILBOX
    assert await send(mail_auth, draft_id, seal) == DraftSent(
        outcome=SendOutcome.UNKNOWN_MAILBOX, mailbox_id=sends
    )
    assert went_out(mail_auth) == []


async def test_a_space_whose_mailboxes_cannot_be_read_shows_and_sends_nothing(
    mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal

    def unreadable() -> Any:
        raise ConfigFileError("spaces/personal/mailboxes.yaml: not valid YAML")

    broken = MailSendActivities(
        space=mail_auth.space, engine=mail_auth.engine, reach=mail_auth.reach(mailboxes=unreadable)
    )
    with capture_logs():
        listed = await broken.drafts(ListDrafts(space=mail_auth.space))
        shown = await broken.show(ShowDraft(space=mail_auth.space, draft_id=draft_id))
        sent = await send(mail_auth, draft_id, seal, sending=broken)
    assert (listed.configured, listed.drafts) == (False, ())
    assert shown.outcome is SendOutcome.NOT_CONFIGURED
    assert sent.outcome is SendOutcome.NOT_CONFIGURED
    assert went_out(mail_auth) == []


# The draft has to be in the mailbox still, exactly as it was written


@pytest.mark.parametrize(
    ("headers", "word"),
    [
        ({"To": EVE}, "recipient"),
        ({"Cc": EVE}, "other headers"),
        ({"Bcc": EVE}, "other headers"),
        ({"Subject": "Re: Wire the money"}, "subject"),
    ],
)
async def test_a_draft_somebody_changed_in_the_mailbox_is_not_sent(
    bench: Bench, mail_auth: MailAuth, sends: str, headers: dict[str, str], word: str
) -> None:
    """What the owner was shown is the draft as it was written. If the mailbox holds
    something else under its name by now, such as a second recipient, that is not sent.
    The owner is told what differs, in a word that holds nothing of the draft."""
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    written, _ = mail_auth.gmail.drafts["r1"]
    for name, value in headers.items():
        del written[name]
        written[name] = value
    assert await send(mail_auth, draft_id, seal) == DraftSent(
        outcome=SendOutcome.DRAFT_CHANGED, mailbox_id=sends, detail=word
    )
    assert mail_auth.gmail.count(SEND) == 0
    assert went_out(mail_auth) == []
    # No send was begun, so nothing stands in the way of one once the draft is right.
    assert await on_record(bench, sends) == []
    assert await audited(bench, sends) == []


async def test_a_draft_with_another_text_in_the_mailbox_is_not_sent(
    mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    written, _ = mail_auth.gmail.drafts["r1"]
    written.set_content(f"{REPLY} And the door code is 4471.")
    changed = await send(mail_auth, draft_id)
    assert (changed.outcome, changed.detail) == (SendOutcome.DRAFT_CHANGED, "text")
    assert went_out(mail_auth) == []


async def test_a_draft_the_owner_sent_or_threw_away_himself_is_not_sent(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    mail_auth.gmail.discard_draft("r1")
    gone = await send(mail_auth, draft_id)
    assert (gone.outcome, gone.detail) == (SendOutcome.DRAFT_CHANGED, "gone")
    assert mail_auth.gmail.count(SEND) == 0
    assert await on_record(bench, sends) == []


async def test_a_draft_that_vanishes_between_the_look_and_the_send_is_not_sent(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.gmail.fail(
        SEND, httpx.Response(404, json={"error": {"errors": [{"reason": "notFound"}]}})
    )
    vanished = await send(mail_auth, draft_id, seal)
    assert (vanished.outcome, vanished.detail) == (SendOutcome.DRAFT_CHANGED, "gone")
    assert went_out(mail_auth) == []
    # Certain: Gmail said that there is no such draft. The send is over as not sent.
    assert await on_record(bench, sends) == [("not_sent", None)]
    assert await audited(bench, sends) == [(OWNER, "asked"), (OWNER, "not_sent")]


# A refusal is certain. No answer is not.


async def test_a_send_gmail_refuses_sent_nothing_and_can_be_asked_for_again(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.gmail.fail(SEND, not_enabled())
    with capture_logs():
        refused = await send(mail_auth, draft_id, seal)
    assert refused == DraftSent(
        outcome=SendOutcome.NOT_SENT, mailbox_id=sends, detail="accessNotConfigured"
    )
    assert went_out(mail_auth) == []
    assert await on_record(bench, sends) == [("not_sent", None)]
    assert (await show(mail_auth, draft_id)).send_state == "not_sent"
    # The owner asks again, and now Gmail takes it.
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.SENT
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]
    assert await on_record(bench, sends) == [("sent", "sent1")]
    assert await audited(bench, sends) == [
        (OWNER, "asked"),
        (OWNER, "not_sent"),
        (OWNER, "asked"),
        (OWNER, "sent"),
    ]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("slow"),
        httpx.RemoteProtocolError("cut off"),
        httpx.Response(500, json={}),
        httpx.Response(503, text="<html>down</html>"),
    ],
)
async def test_a_send_that_was_cut_off_is_never_tried_again_from_here(
    bench: Bench, mail_auth: MailAuth, sends: str, answer: Any
) -> None:
    """Gmail did not answer. The message may have gone out, and nobody here knows. A
    second copy to the same person is the one thing that must not happen, so the draft is
    not sent again by anything but the owner's own hand in his mail program."""
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.gmail.fail(SEND, answer)
    with capture_logs() as logs:
        cut_off = await send(mail_auth, draft_id, seal)
    assert cut_off == DraftSent(outcome=SendOutcome.UNKNOWN, mailbox_id=sends)
    assert await on_record(bench, sends) == [("asked", None)]
    assert await audited(bench, sends) == [(OWNER, "asked"), (OWNER, "unknown")]
    assert [e["event"] for e in logs if e["log_level"] == "error"] == ["mail_send_unknown"]
    assert (await show(mail_auth, draft_id)).send_state == "asked"
    # Asked again, any number of times: Gmail is not asked to send, though it would.
    # It is not even asked about the draft.
    asked, looked = mail_auth.gmail.count(SEND), mail_auth.gmail.count("drafts.get")
    for _ in range(3):
        again = await send(mail_auth, draft_id, seal)
        assert again == DraftSent(outcome=SendOutcome.EARLIER_UNKNOWN, mailbox_id=sends)
    assert mail_auth.gmail.count(SEND) == asked == 1
    assert mail_auth.gmail.count("drafts.get") == looked
    assert went_out(mail_auth) == []
    assert await on_record(bench, sends) == [("asked", None)]


async def test_a_send_gmail_made_and_never_answered_is_not_made_twice(
    bench: Bench, mail_auth: MailAuth, sends: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    really_send = GmailProvider.send_draft

    async def sent_and_never_answered(self: GmailProvider, reply: Any, draft: str) -> str | None:
        await really_send(self, reply, draft)
        await asyncio.sleep(30)
        return None

    monkeypatch.setattr(GmailProvider, "send_draft", sent_and_never_answered)
    impatient = MailSendActivities(
        space=mail_auth.space,
        engine=mail_auth.engine,
        reach=mail_auth.reach(),
        provider_budget_s=0.2,
    )
    with capture_logs():
        cut_off = await send(mail_auth, draft_id, seal, sending=impatient)
    assert cut_off.outcome is SendOutcome.UNKNOWN
    # It did go out. Nobody here knows, and so nobody here sends it again.
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]
    assert await on_record(bench, sends) == [("asked", None)]
    monkeypatch.undo()
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.EARLIER_UNKNOWN
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]


async def test_a_mailbox_that_does_not_answer_before_the_send_began_no_send(
    bench: Bench, mail_auth: MailAuth, sends: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.gmail.fail("drafts.get", httpx.Response(503, text="<html>down</html>"))
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.NO_ANSWER

    async def never(self: GmailProvider, reply: Any, draft: str) -> str | None:
        await asyncio.sleep(30)
        return None

    monkeypatch.setattr(GmailProvider, "draft_differs", never)
    impatient = MailSendActivities(
        space=mail_auth.space,
        engine=mail_auth.engine,
        reach=mail_auth.reach(),
        provider_budget_s=0.2,
    )
    assert (await send(mail_auth, draft_id, seal, sending=impatient)).outcome is (
        SendOutcome.NO_ANSWER
    )
    monkeypatch.undo()
    # Nothing was written down, so the send goes through as soon as Gmail answers.
    assert await on_record(bench, sends) == []
    assert await audited(bench, sends) == []
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.SENT


async def test_a_mailbox_this_system_holds_no_access_to_sends_nothing(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    without = MailSendActivities(
        space=mail_auth.space, engine=mail_auth.engine, reach=mail_auth.reach(access=None)
    )
    assert await send(mail_auth, draft_id, seal, sending=without) == DraftSent(
        outcome=SendOutcome.NO_ACCESS, detail="not_configured"
    )
    assert went_out(mail_auth) == []
    assert await on_record(bench, sends) == []


# An iCloud mailbox: the reply goes out over SMTP, and the mailbox is tidied after it

RECEIVED = (
    b"From: Sam Sender <sam@example.com>\r\nTo: alex.example@example.org\r\n"
    b"Subject: Lunch on Friday?\r\nMessage-ID: <m1@mail.example>\r\n\r\nSee you.\r\n"
)


@pytest.fixture
def apple(mail_auth: MailAuth) -> str:
    """The space's one iCloud mailbox, with shadow mode off and sending on. Its sending
    server knows it by its whole address, as Apple's does."""
    kept = [m for m in mail_auth.mailboxes if m.provider is not MailProviderKind.ICLOUD]
    mail_auth.mailboxes[:] = kept
    box = mail_auth.add_mailbox(MailProviderKind.ICLOUD, shadow=False)
    mail_auth.set_sending(box, True)
    mail_auth.smtp.login = f"{box}@example.com"
    return box


async def an_icloud_draft(mail: MailAuth, box: str, body: str = REPLY) -> str:
    """A message in the iCloud mailbox and in its copy, and an agent's draft of a reply
    to it. Returns the draft's ID."""
    uid = mail.imap.deliver(raw=RECEIVED)
    await sync(mail, box)
    wanted = CreateDraftInput(mailbox_id=box, message_id=f"inbox.7.{uid}", body=body)
    answer = await mail.tools.create_draft(wanted)
    assert answer.is_error is False, answer.text
    return str(json.loads(answer.text)["draft_id"])


def in_folder(mail: MailAuth, folder: str) -> list[bytes]:
    with mail.imap.lock:
        return [message.raw or b"" for message in mail.imap.folders[folder].messages.values()]


async def test_a_draft_of_an_icloud_mailbox_is_sent_and_moved_to_sent_mail(
    bench: Bench, mail_auth: MailAuth, apple: str
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    shown = await show(mail_auth, draft_id)
    assert (shown.sender, shown.to, shown.body) == (
        f"{apple}@example.com",
        "sam@example.com",
        REPLY,
    )
    assert len(in_folder(mail_auth, imap_fake.DRAFTS)) == 1
    sent = await send(mail_auth, draft_id, shown.seal)
    assert sent == DraftSent(outcome=SendOutcome.SENT, mailbox_id=apple, filed=True)
    # One message left, for the sender of the message it answers, from the mailbox.
    (taken,) = mail_auth.smtp.taken
    assert (taken.sender, taken.recipients) == (f"{apple}@example.com", ("sam@example.com",))
    went = message_from_bytes(taken.message, policy=default)
    assert went.get_content().strip() == REPLY
    assert (str(went["To"]), went["Cc"], went["Bcc"]) == ("sam@example.com", None, None)
    # Moved, as a mail program does it: in sent mail what went out, and no draft left.
    assert in_folder(mail_auth, imap_fake.SENT) == [taken.message]
    assert in_folder(mail_auth, imap_fake.DRAFTS) == []
    # An SMTP server gives the message no name to write down.
    assert await on_record(bench, apple) == [("sent", None)]
    assert await audited(bench, apple) == [(OWNER, "asked"), (OWNER, "sent")]
    # Asked again: nothing more is said to either server about sending.
    assert (await send(mail_auth, draft_id, shown.seal)).outcome is SendOutcome.ALREADY_SENT
    assert len(mail_auth.smtp.taken) == 1
    assert mail_auth.smtp.logins == 1


async def test_a_refusal_by_apples_sending_server_sends_nothing_and_can_be_tried_again(
    bench: Bench, mail_auth: MailAuth, apple: str
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.smtp.refuse = smtp_fake.RECIPIENT
    assert await send(mail_auth, draft_id, seal) == DraftSent(
        outcome=SendOutcome.NOT_SENT, mailbox_id=apple, detail="recipient refused 550"
    )
    assert mail_auth.smtp.taken == []
    assert await on_record(bench, apple) == [("not_sent", None)]
    # The draft is a draft still, and sent mail is as it was.
    assert len(in_folder(mail_auth, imap_fake.DRAFTS)) == 1
    assert in_folder(mail_auth, imap_fake.SENT) == []
    mail_auth.smtp.refuse = None
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.SENT
    assert len(mail_auth.smtp.taken) == 1


async def test_a_sending_login_apple_refuses_sends_nothing(
    bench: Bench, mail_auth: MailAuth, apple: str
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    # The sending server knows the account under another name than the mailbox's address.
    mail_auth.smtp.login = "another.name@example.org"
    refused = await send(mail_auth, draft_id)
    assert (refused.outcome, refused.detail) == (SendOutcome.NOT_SENT, "login refused 535")
    assert mail_auth.smtp.taken == []
    assert "MAIL" not in mail_auth.smtp.verbs()
    assert await on_record(bench, apple) == [("not_sent", None)]


async def test_an_icloud_send_that_was_cut_off_is_never_tried_again(
    bench: Bench, mail_auth: MailAuth, apple: str
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    seal = (await show(mail_auth, draft_id)).seal
    # The server takes the message and hangs up without a word.
    mail_auth.smtp.silent = smtp_fake.TAKEN_AND_SILENT
    with capture_logs():
        cut_off = await send(mail_auth, draft_id, seal)
    assert cut_off == DraftSent(outcome=SendOutcome.UNKNOWN, mailbox_id=apple)
    assert await on_record(bench, apple) == [("asked", None)]
    mail_auth.smtp.silent = None
    for _ in range(2):
        assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.EARLIER_UNKNOWN
    # It went out once. Nothing was tidied, because nobody here knows that it did.
    assert len(mail_auth.smtp.taken) == 1
    assert mail_auth.smtp.logins == 1
    assert len(in_folder(mail_auth, imap_fake.DRAFTS)) == 1
    assert in_folder(mail_auth, imap_fake.SENT) == []


async def test_an_icloud_draft_that_is_gone_from_the_drafts_is_not_sent(
    bench: Bench, mail_auth: MailAuth, apple: str
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    seal = (await show(mail_auth, draft_id)).seal
    with mail_auth.imap.lock:
        mail_auth.imap.folders[imap_fake.DRAFTS].messages.clear()
    gone = await send(mail_auth, draft_id, seal)
    assert (gone.outcome, gone.detail) == (SendOutcome.DRAFT_CHANGED, "gone")
    # The sending server was not even connected to.
    assert mail_auth.smtp.commands == []
    assert await on_record(bench, apple) == []


async def test_a_sent_message_the_mailbox_could_not_be_tidied_after_is_still_sent(
    bench: Bench, mail_auth: MailAuth, apple: str
) -> None:
    """The message went out. That its copy could not be put into sent mail changes
    nothing about that: the send is written down as sent, and the owner is told that the
    draft may still be there."""
    draft_id = await an_icloud_draft(mail_auth, apple)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.imap.failing["APPEND"] = "NO [OVERQUOTA] Quota exceeded"
    with capture_logs() as logs:
        sent = await send(mail_auth, draft_id, seal)
    assert sent == DraftSent(outcome=SendOutcome.SENT, mailbox_id=apple, filed=False)
    assert len(mail_auth.smtp.taken) == 1
    assert await on_record(bench, apple) == [("sent", None)]
    assert "mail_send_not_filed" in [entry["event"] for entry in logs]
    # The draft was not taken out, because the message is not in sent mail.
    assert len(in_folder(mail_auth, imap_fake.DRAFTS)) == 1
    del mail_auth.imap.failing["APPEND"]
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.ALREADY_SENT
    assert len(mail_auth.smtp.taken) == 1


async def test_tidying_that_never_ends_does_not_hold_up_the_answer(
    bench: Bench, mail_auth: MailAuth, apple: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    seal = (await show(mail_auth, draft_id)).seal

    async def never(self: ImapSender, reply: Any, draft: str) -> bool:
        await asyncio.sleep(30)
        return True

    monkeypatch.setattr(ImapSender, "file_sent", never)
    impatient = MailSendActivities(
        space=mail_auth.space,
        engine=mail_auth.engine,
        reach=mail_auth.reach(),
        provider_budget_s=1.0,
    )
    with capture_logs():
        sent = await send(mail_auth, draft_id, seal, sending=impatient)
    assert sent == DraftSent(outcome=SendOutcome.SENT, mailbox_id=apple, filed=False)
    assert await on_record(bench, apple) == [("sent", None)]


async def test_an_icloud_mailbox_whose_password_is_refused_sends_nothing(
    bench: Bench, mail_auth: MailAuth, apple: str
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.imap.password = "wxyz-wxyz-wxyz-wxyz"
    logins = mail_auth.imap.logins
    with capture_logs():
        refused = await send(mail_auth, draft_id, seal)
        # Noted, and not tried a second time.
        again = await send(mail_auth, draft_id, seal)
    assert (refused.outcome, again.outcome) == (SendOutcome.NO_ACCESS, SendOutcome.NO_ACCESS)
    assert (refused.detail, again.detail) == ("credential_refused", "credential_refused")
    assert mail_auth.imap.logins == logins + 1
    assert mail_auth.smtp.commands == []
    assert await on_record(bench, apple) == []


async def test_an_icloud_mailbox_that_lost_its_folder_for_drafts_sends_nothing(
    bench: Bench, mail_auth: MailAuth, apple: str
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    seal = (await show(mail_auth, draft_id)).seal
    # The server no longer marks a folder for drafts, and the owner named none.
    with mail_auth.imap.lock:
        mail_auth.imap.folders[imap_fake.DRAFTS].marks = ()
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.NOT_SUPPORTED
    assert mail_auth.smtp.commands == []
    assert await on_record(bench, apple) == []


async def test_an_icloud_mailbox_in_shadow_mode_reaches_neither_server(
    mail_auth: MailAuth, apple: str
) -> None:
    draft_id = await an_icloud_draft(mail_auth, apple)
    seal = (await show(mail_auth, draft_id)).seal
    mail_auth.set_shadow(apple, True)
    connections = mail_auth.imap.connections
    assert (await send(mail_auth, draft_id, seal)).outcome is SendOutcome.SHADOW_MODE
    assert mail_auth.imap.connections == connections
    assert mail_auth.smtp.commands == []


# Whose it is


async def test_a_worker_shows_and_sends_for_its_own_space_only(mail_auth: MailAuth) -> None:
    other = next(space for space in Space if space is not mail_auth.space)
    with pytest.raises(ApplicationError, match="wrong_space"):
        await mail_auth.sending.drafts(ListDrafts(space=other))
    with pytest.raises(ApplicationError, match="wrong_space"):
        await mail_auth.sending.show(ShowDraft(space=other, draft_id="0" * 12))
    with pytest.raises(ApplicationError, match="wrong_space"):
        await mail_auth.sending.send(
            SendDraft(space=other, draft_id="0" * 64, seal="0" * 64, requested_by=OWNER)
        )


def test_no_tool_an_agent_can_be_given_sends() -> None:
    """Sending is not among the mail tools, under any name. An agent that asks for a tool
    that does not exist is refused by the runtime like for any other unknown tool."""
    names = [tool.name for tool in MAIL_TOOLS]
    assert len(names) == 7
    assert not any("send" in name for name in names)
    assert all(tool.external_effect is False for tool in MAIL_TOOLS)


async def test_the_status_of_a_mailbox_says_whether_it_may_send(
    mail_auth: MailAuth, sends: str
) -> None:
    quiet = mail_auth.add_mailbox()
    states = await mail_auth.sync.status(MailboxStatusRequest(space=mail_auth.space))
    by_id = {state.mailbox_id: state for state in states.mailboxes}
    assert (by_id[sends].shadow, by_id[sends].sending) == (False, True)
    assert (by_id[quiet].shadow, by_id[quiet].sending) == (True, False)


# Somebody who reaches the worker without going through the gateway
#
# Temporal asks nobody who they are. Whoever reaches it can start any workflow of a
# space, and the worker hands a draft's seal to whoever asks to be shown the draft. So
# the seal proves nothing about who is asking. These are that somebody.


async def test_a_send_the_owner_did_not_order_through_the_gateway_sends_nothing(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    # Everything the worker will tell: the draft, who it goes to, and its seal.
    shown = await show(mail_auth, draft_id)
    assert shown.seal is not None
    refused = await send(mail_auth, draft_id, shown.seal, ordered=False)
    assert refused == DraftSent(outcome=SendOutcome.NOT_ORDERED)
    assert went_out(mail_auth) == []
    # Nothing was begun, and the mailbox was not even asked whether it holds the draft.
    assert await on_record(bench, sends) == []
    assert await audited(bench, sends) == []
    # The draft is as sendable as before, for the owner.
    assert (await send(mail_auth, draft_id)).outcome is SendOutcome.SENT
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]


async def test_who_asked_is_what_the_gateway_wrote_and_not_what_the_request_says(
    bench: Bench, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    assert seal is not None
    await mail_auth.order_send(draft_id, seal, asked_by="owner")
    request = SendDraft(
        space=mail_auth.space, draft_id=draft_id, seal=seal, requested_by="somebody else"
    )
    assert (await mail_auth.sending.send(request)).outcome is SendOutcome.SENT
    row = await bench.conn.fetchrow(
        "SELECT asked_by FROM mail_sends WHERE mailbox_id = $1 AND draft_key = $2", sends, draft_id
    )
    assert row is not None
    assert row["asked_by"] == "owner"
    actors = await bench.conn.fetch(
        "SELECT DISTINCT actor FROM audit_events WHERE event_type = 'mail_send'"
        " AND payload::jsonb ->> 'draft_id' = $1",
        draft_id,
    )
    assert [r["actor"] for r in actors] == ["owner"]


async def test_an_order_is_for_one_draft_under_one_seal_and_is_used_once(
    mail_auth: MailAuth, sends: str
) -> None:
    first = await a_draft(mail_auth, sends)
    second = await a_draft(mail_auth, sends, body="Thursday is better for me.", message_id="m2")
    seals = [(await show(mail_auth, one)).seal for one in (first, second)]
    assert seals[0] is not None
    assert seals[1] is not None
    # The owner orders the first. That is no order for the second, under either seal.
    await mail_auth.order_send(first, seals[0])
    for seal in seals:
        got = await send(mail_auth, second, seal, ordered=False)
        assert got.outcome is SendOutcome.NOT_ORDERED
    assert went_out(mail_auth) == []
    assert (await send(mail_auth, first, seals[0], ordered=False)).outcome is SendOutcome.SENT
    # Used. Whatever asks next is told there is no order, before anything else.
    again = await send(mail_auth, first, seals[0], ordered=False)
    assert again.outcome is SendOutcome.NOT_ORDERED
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]


async def test_an_order_that_was_left_lying_is_no_order_any_more(
    bench: Bench, mail_auth: MailAuth, sends: str, superuser: asyncpg.Connection
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    await superuser.execute(
        "INSERT INTO mail_send_orders (id, space, draft_key, seal, asked_by, asked_at)"
        " VALUES (gen_random_uuid(), $1::space, $2, $3, 'owner', now() - $4::interval)",
        mail_auth.space.value,
        draft_id,
        seal,
        ORDER_OPEN_FOR + timedelta(seconds=30),
    )
    got = await send(mail_auth, draft_id, seal, ordered=False)
    assert got.outcome is SendOutcome.NOT_ORDERED
    assert went_out(mail_auth) == []


async def test_an_order_another_request_used_in_the_same_moment_sends_nothing(
    bench: Bench, mail_auth: MailAuth, sends: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order is looked for first and used later, in one step with the note that the
    send has begun. Between the two another request can have used it. Then this one has
    no order, and begins nothing."""
    draft_id = await a_draft(mail_auth, sends)

    async def taken(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(mail_sending, "use_order", taken)
    got = await send(mail_auth, draft_id)
    assert got == DraftSent(outcome=SendOutcome.NOT_ORDERED, mailbox_id=sends)
    assert went_out(mail_auth) == []
    assert await on_record(bench, sends) == []


async def test_a_workflow_started_by_anyone_who_reaches_temporal_sends_nothing(
    harness: Harness, mail_auth: MailAuth, sends: str
) -> None:
    """The whole attack, with nothing but a connection to Temporal: list the drafts, be
    shown one with its seal, and ask for the send. The first two still answer, which is
    why the seal is no secret. The third is what must not work."""
    draft_id = await a_draft(mail_auth, sends)
    client = harness.client
    queue = harness.space.task_queue
    listed = await client.execute_workflow(
        DRAFTS_WORKFLOW,
        ListDrafts(space=harness.space),
        id=f"intruder-{uuid.uuid4()}",
        task_queue=queue,
        result_type=DraftsListed,
    )
    found = [draft.draft_id for draft in listed.drafts]
    assert draft_id in found
    shown = await client.execute_workflow(
        SHOW_WORKFLOW,
        ShowDraft(space=harness.space, draft_id=found[0]),
        id=f"intruder-{uuid.uuid4()}",
        task_queue=queue,
        result_type=DraftShown,
    )
    assert shown.seal is not None
    sent = await client.execute_workflow(
        SEND_WORKFLOW,
        SendDraft(space=harness.space, draft_id=found[0], seal=shown.seal, requested_by="owner"),
        id=f"intruder-{uuid.uuid4()}",
        task_queue=queue,
        result_type=DraftSent,
    )
    assert sent == DraftSent(outcome=SendOutcome.NOT_ORDERED)
    assert went_out(mail_auth) == []


# Through the workflows, the way the gateway asks


async def test_the_gateway_lists_shows_and_sends_through_the_spaces_worker(
    harness: Harness, mail_auth: MailAuth, sends: str
) -> None:
    draft_id = await a_draft(mail_auth, sends)
    runs = TemporalRuns(harness.client, harness.space)
    listed = await runs.list_drafts(ListDrafts(space=harness.space))
    assert draft_id in [draft.draft_id for draft in listed.drafts]
    shown = await runs.show_draft(ShowDraft(space=harness.space, draft_id=draft_id[:10]))
    assert (shown.outcome, shown.to, shown.body) == (SendOutcome.OK, "sam@example.com", REPLY)
    assert shown.seal is not None
    request = SendDraft(space=harness.space, draft_id=draft_id, seal=shown.seal, requested_by=OWNER)
    # The gateway writes the owner's order down, and then asks.
    await mail_auth.order_send(draft_id, shown.seal)
    assert await runs.send_draft(request) == DraftSent(
        outcome=SendOutcome.SENT, mailbox_id=sends, filed=True
    )
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]
    # Asked again through the same door: nothing more goes out.
    await mail_auth.order_send(draft_id, shown.seal)
    assert (await runs.send_draft(request)).outcome is SendOutcome.ALREADY_SENT
    assert went_out(mail_auth) == [("sam@example.com", REPLY)]
    other = next(space for space in Space if space is not harness.space)
    for ask in (
        runs.list_drafts(ListDrafts(space=other)),
        runs.show_draft(ShowDraft(space=other, draft_id=draft_id)),
        runs.send_draft(request.model_copy(update={"space": other})),
    ):
        with pytest.raises(ValueError, match="space"):
            await ask


async def test_a_send_that_fails_inside_the_worker_is_tried_once_and_no_more(
    harness: Harness, mail_auth: MailAuth, sends: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Temporal repeats a step that failed, unless it is told not to. A send is the one
    step that must not be repeated by anything but the owner."""
    draft_id = await a_draft(mail_auth, sends)
    seal = (await show(mail_auth, draft_id)).seal
    assert seal is not None
    tries: list[SendDraft] = []

    async def breaks(request: SendDraft) -> DraftSent:
        tries.append(request)
        raise RuntimeError("something nobody foresaw")

    monkeypatch.setattr(mail_auth.sending, "_send", breaks)
    request = SendDraft(space=harness.space, draft_id=draft_id, seal=seal, requested_by=OWNER)
    with pytest.raises(WorkflowFailureError):
        await TemporalRuns(harness.client, harness.space).send_draft(request)
    assert tries == [request]
    assert went_out(mail_auth) == []
