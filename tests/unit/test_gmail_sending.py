"""Sending a draft a Gmail mailbox holds (SPEC 5.1, PLAN M5a-4d-3), against a fake of the
API with the shapes of Google's reference: `users.drafts.get` and `users.drafts.send`.

Gmail sends a draft as it is in the mailbox, to whoever its headers name. So before a send
the adapter reads the whole draft and says whether it is still the reply that was written.
And it tells a refusal, which is certain, from an answer that never came, after which
nobody knows whether the message went out. Every message is synthetic."""

from email.message import EmailMessage
from typing import Any

import httpx
import pytest

from core.domain.space import Space
from core.mail.provider import (
    MailDraftGoneError,
    MailError,
    MailNotSentError,
    MailSender,
    MailUnavailableError,
)
from core.mail.reply import ReplyDraft, build_reply
from integrations.mail.gmail import GmailProvider
from tests.fixtures.gmail_fake import ADDRESS, TOKEN, FakeGmail, not_enabled, rate_limited

GET, SEND = "drafts.get", "drafts.send"
BOX = "personal_gmail"
EVE = "eve@example.net"


class Tokens:
    """Stands in for the worker's token source, and counts how often it is asked."""

    def __init__(self) -> None:
        self.asked: list[bool] = []

    async def __call__(self, refused_before: bool) -> str:
        self.asked.append(refused_before)
        return TOKEN


def sender(gmail: FakeGmail, tokens: Tokens | None = None) -> MailSender:
    return GmailProvider(gmail.client(), tokens or Tokens())


async def drafted(body: str = "Friday works for me.") -> tuple[FakeGmail, ReplyDraft, str]:
    """A mailbox that holds the draft of a reply to one of its messages."""
    gmail = FakeGmail()
    gmail.deliver("m1")
    provider = GmailProvider(gmail.client(), Tokens())
    original = await provider.fetch("m1")
    assert original is not None
    reply = build_reply(
        space=Space.PERSONAL, mailbox_id=BOX, owner=ADDRESS, original=original, body=body
    )
    assert reply is not None
    draft_id = await provider.create_draft(reply)
    assert draft_id == "r1"
    gmail.calls.clear()
    gmail.writes.clear()
    return gmail, reply, draft_id


def change(gmail: FakeGmail, draft_id: str, **headers: str) -> None:
    """What somebody does to a draft in a mail program."""
    written, _ = gmail.drafts[draft_id]
    for name, value in headers.items():
        del written[name]
        written[name] = value


# Whether the mailbox still holds the draft as it was written


async def test_a_draft_nobody_touched_is_held_as_it_was_written() -> None:
    gmail, reply, draft_id = await drafted()
    assert await sender(gmail).draft_differs(reply, draft_id) is None
    # The whole message is read, and nothing is changed by reading it.
    assert gmail.calls == [(GET, {"format": ["raw"]})]
    assert gmail.writes == []


@pytest.mark.parametrize(
    ("headers", "word"),
    [
        ({"To": EVE}, "recipient"),
        ({"Cc": EVE}, "other headers"),
        ({"Bcc": EVE}, "other headers"),
        ({"Subject": "Re: Something else"}, "subject"),
    ],
)
async def test_a_draft_somebody_changed_is_not_held_and_what_differs_is_said(
    headers: dict[str, str], word: str
) -> None:
    gmail, reply, draft_id = await drafted()
    change(gmail, draft_id, **headers)
    assert await sender(gmail).draft_differs(reply, draft_id) == word


async def test_a_draft_with_another_text_or_a_file_is_not_held_as_it_was_written() -> None:
    gmail, reply, draft_id = await drafted()
    written, thread = gmail.drafts[draft_id]
    written.set_content("Friday works for me. And here are the keys.")
    assert await sender(gmail).draft_differs(reply, draft_id) == "text"
    written.set_content(reply.body)
    assert await sender(gmail).draft_differs(reply, draft_id) is None
    written.add_attachment(b"%PDF-1.7", maintype="application", subtype="pdf", filename="a.pdf")
    assert await sender(gmail).draft_differs(reply, draft_id) == "not plain text"
    assert thread == "threadm1"


async def test_a_draft_that_was_sent_or_thrown_away_is_not_held() -> None:
    gmail, reply, draft_id = await drafted()
    gmail.discard_draft(draft_id)
    assert await sender(gmail).draft_differs(reply, draft_id) == "gone"


@pytest.mark.parametrize("draft_id", ["", "../r1", "r1?format=full", "r 1", "r" * 201])
async def test_what_is_not_a_drafts_id_is_asked_of_nobody(draft_id: str) -> None:
    gmail, reply, _ = await drafted()
    assert await sender(gmail).draft_differs(reply, draft_id) == "gone"
    with pytest.raises(MailDraftGoneError):
        await sender(gmail).send_draft(reply, draft_id)
    assert gmail.calls == []


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>ok</html>"),
        httpx.Response(200, json={"id": "r1"}),
        httpx.Response(200, json={"id": "r1", "message": {"id": "ofr1"}}),
        httpx.Response(200, json={"id": "r1", "message": {"raw": 7}}),
        httpx.Response(503, text="<html>down</html>"),
        httpx.ReadTimeout("slow"),
    ],
)
async def test_a_draft_gmail_does_not_hand_over_is_not_called_changed(
    answer: httpx.Response | Exception,
) -> None:
    """Not knowing is not the same as knowing that it changed: the owner is told that
    Gmail did not answer, and not that somebody touched his draft."""
    gmail, reply, draft_id = await drafted()
    gmail.fail(GET, answer)
    with pytest.raises(MailUnavailableError):
        await sender(gmail).draft_differs(reply, draft_id)


@pytest.mark.parametrize(
    ("raw", "word"), [("abcde", "unreadable"), ("%%%", "recipient"), ("", "recipient")]
)
async def test_a_draft_that_is_not_even_base64_is_not_the_reply(raw: str, word: str) -> None:
    """What is not base64 at all cannot be read. What decodes to nothing is a message
    without a recipient."""
    gmail, reply, draft_id = await drafted()
    gmail.fail(GET, httpx.Response(200, json={"id": "r1", "message": {"raw": raw}}))
    assert await sender(gmail).draft_differs(reply, draft_id) == word


# Sending it


async def test_a_draft_is_sent_as_it_is_and_leaves_the_drafts() -> None:
    gmail, reply, draft_id = await drafted()
    assert await sender(gmail).send_draft(reply, draft_id) == "sent1"
    # One request, which names the draft and carries nothing else: no recipient and no
    # text can be handed over with it.
    assert gmail.writes == [(SEND, {"id": "r1"})]
    assert gmail.drafts == {}
    (went,) = gmail.sent
    assert isinstance(went, EmailMessage)
    assert (str(went["To"]), str(went["From"])) == (reply.to, ADDRESS)
    assert went["Cc"] is None
    assert went["Bcc"] is None
    assert went.get_content().strip() == reply.body
    # It is sent mail now, in the conversation it answers.
    assert gmail.messages["sent1"]["labelIds"] == ["SENT"]
    assert gmail.messages["sent1"]["threadId"] == "threadm1"


async def test_a_draft_that_is_gone_is_not_sent_and_that_is_certain() -> None:
    gmail, reply, draft_id = await drafted()
    gmail.discard_draft(draft_id)
    with pytest.raises(MailDraftGoneError):
        await sender(gmail).send_draft(reply, draft_id)
    assert gmail.sent == []


REFUSED = [
    httpx.Response(400, json={"error": {"errors": [{"reason": "invalidArgument"}]}}),
    httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}]}}),
    not_enabled(),
    rate_limited(),
    httpx.Response(429, json={}),
    httpx.Response(401, json={}),
]


@pytest.mark.parametrize("answer", REFUSED)
async def test_a_refusal_is_certain_nothing_was_sent(answer: httpx.Response) -> None:
    gmail, reply, draft_id = await drafted()
    # A refused token is replaced once. Refused again, it is a refusal like any other.
    gmail.fail(SEND, answer, answer)
    with pytest.raises(MailNotSentError):
        await sender(gmail).send_draft(reply, draft_id)
    assert gmail.sent == []
    assert list(gmail.drafts) == ["r1"]


async def test_a_refusal_carries_gmails_word_for_it_and_nothing_else() -> None:
    gmail, reply, draft_id = await drafted()
    gmail.fail(SEND, not_enabled())
    with pytest.raises(MailNotSentError) as refused:
        await sender(gmail).send_draft(reply, draft_id)
    assert str(refused.value) == "accessNotConfigured"


NOT_KNOWN: list[Any] = [
    httpx.Response(500, json={}),
    httpx.Response(503, text="<html>down</html>"),
    httpx.ReadTimeout("slow"),
    httpx.RemoteProtocolError("cut off"),
]


@pytest.mark.parametrize("answer", NOT_KNOWN)
async def test_no_answer_leaves_open_whether_the_message_went_out(answer: Any) -> None:
    gmail, reply, draft_id = await drafted()
    gmail.fail(SEND, answer)
    with pytest.raises(MailError) as cut_off:
        await sender(gmail).send_draft(reply, draft_id)
    # Not the error that says nothing was sent: nobody knows.
    assert not isinstance(cut_off.value, MailNotSentError)
    assert isinstance(cut_off.value, MailUnavailableError)
    # And Gmail is not asked a second time.
    assert gmail.count(SEND) == 1


async def test_a_refused_access_token_is_replaced_once_and_the_draft_sent_once() -> None:
    gmail, reply, draft_id = await drafted()
    gmail.fail(SEND, httpx.Response(401, json={}))
    tokens = Tokens()
    assert await sender(gmail, tokens).send_draft(reply, draft_id) == "sent1"
    assert tokens.asked == [False, True]
    assert (gmail.count(SEND), len(gmail.sent)) == (2, 1)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>ok</html>"),
        httpx.Response(200, json=["sent1"]),
        httpx.Response(200, json={"id": 7}),
        httpx.Response(200, json={"id": "../sent1"}),
    ],
)
async def test_a_yes_that_names_no_message_is_still_a_yes(answer: httpx.Response) -> None:
    """Gmail said that it sent the draft. That it did not say what the message is called
    must not turn the send into one that is tried again."""
    gmail, reply, draft_id = await drafted()
    gmail.fail(SEND, answer)
    assert await sender(gmail).send_draft(reply, draft_id) is None
    assert gmail.count(SEND) == 1
