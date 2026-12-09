"""Writing a reply into the drafts of a Gmail mailbox (SPEC 5.1), against a fake of the API
with the shapes of Google's reference: `users.drafts.create` and `users.drafts.list`.
Nothing here sends: the adapter has no method that does, and the fake answers no request
that would. Every message is synthetic."""

import base64
from typing import Any

import httpx
import pytest

from core.domain.space import Space
from core.mail.provider import (
    MailAuthError,
    MailDrafter,
    MailRateLimitedError,
    MailUnavailableError,
)
from core.mail.reply import ReplyDraft, as_message, build_reply
from integrations.mail.gmail import GmailProvider
from tests.fixtures.gmail_fake import ADDRESS, TOKEN, FakeGmail, rate_limited

CREATE, LIST = "drafts.create", "drafts.list"
BOX = "personal_gmail"


class Tokens:
    """Stands in for the worker's token source, and counts how often it is asked."""

    def __init__(self) -> None:
        self.asked: list[bool] = []

    async def __call__(self, refused_before: bool) -> str:
        self.asked.append(refused_before)
        return TOKEN


def drafter(gmail: FakeGmail, tokens: Tokens | None = None) -> MailDrafter:
    return GmailProvider(gmail.client(), tokens or Tokens())


async def answering(
    gmail: FakeGmail, message_id: str = "m1", body: str = "Friday works for me."
) -> ReplyDraft:
    """The reply to a message of the mailbox, as the copy would know that message."""
    original = await GmailProvider(gmail.client(), Tokens()).fetch(message_id)
    assert original is not None
    reply = build_reply(
        space=Space.PERSONAL, mailbox_id=BOX, owner=ADDRESS, original=original, body=body
    )
    assert reply is not None
    gmail.calls.clear()
    return reply


def delivered() -> FakeGmail:
    gmail = FakeGmail()
    gmail.deliver("m1")
    return gmail


def sent(reply: ReplyDraft, thread: str | None = "threadm1") -> tuple[str, dict[str, Any]]:
    """The one request that makes the draft: the whole message, and the thread it joins."""
    message = {"raw": base64.urlsafe_b64encode(as_message(reply)).decode("ascii")}
    if thread is not None:
        message["threadId"] = thread
    return (CREATE, {"message": message})


async def test_a_reply_is_put_into_the_drafts_in_the_thread_of_the_message_it_answers() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    assert gmail.writes == [sent(reply)]
    written, thread = gmail.drafts["r1"]
    assert thread == "threadm1"
    assert (str(written["From"]), written.get_all("To")) == (ADDRESS, ["sam@example.com"])
    assert str(written["Subject"]) == "Re: Lunch on Friday?"
    assert str(written["In-Reply-To"]) == str(written["References"]) == "<m1@mail.example>"
    assert written.get_content() == "Friday works for me.\r\n"
    # The message that was answered is as it was.
    assert gmail.messages["m1"]["labelIds"] == ["INBOX", "UNREAD", "CATEGORY_PERSONAL"]


async def test_a_reply_that_names_no_message_is_put_into_no_thread() -> None:
    gmail = FakeGmail()
    gmail.deliver("m1")
    # A Message-ID of a kind that is not written (core/mail/reply.py).
    gmail.messages["m1"]["payload"]["headers"][3]["value"] = "<m1@[192.0.2.1]>"
    reply = await answering(gmail)
    assert (reply.in_reply_to, reply.thread_id) == (None, None)
    assert await drafter(gmail).create_draft(reply) == "r1"
    assert gmail.writes == [sent(reply, thread=None)]
    assert gmail.drafts["r1"][1] is None


async def test_a_draft_is_found_again_by_the_message_id_it_was_given() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    other = await answering(gmail, body="Friday does not work for me.")
    assert await drafter(gmail).find_draft(reply) is None
    assert await drafter(gmail).create_draft(reply) == "r1"
    assert await drafter(gmail).find_draft(reply) == "r1"
    # Another text is another draft, and is not there.
    assert await drafter(gmail).find_draft(other) is None
    # Gmail's help writes the search without the angle brackets of the header.
    asked = [params for method, params in gmail.calls if method == LIST]
    assert asked[0] == {"q": [f"rfc822msgid:af.{reply.key[:32]}@example.com"]}
    assert asked[2] == {"q": [f"rfc822msgid:af.{other.key[:32]}@example.com"]}
    # Looking for a draft changes nothing.
    assert [method for method, _ in gmail.writes] == [CREATE]


async def test_a_reply_to_a_message_that_is_gone_makes_no_draft() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    gmail.delete("m1")
    assert await drafter(gmail).create_draft(reply) is None
    assert gmail.drafts == {}


@pytest.mark.parametrize(
    "thread", ["../drafts/send", "thread/1", "thread 1", "thread?x=1", "", "t" * 201]
)
async def test_a_thread_gmail_would_not_give_out_is_not_named(thread: str) -> None:
    gmail = delivered()
    reply = (await answering(gmail)).model_copy(update={"thread_id": thread})
    assert await drafter(gmail).create_draft(reply) == "r1"
    assert gmail.writes == [sent(reply, thread=None)]


async def test_a_refused_access_token_is_replaced_once_and_the_draft_made_once() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    gmail.fail(CREATE, httpx.Response(401, json={}))
    tokens = Tokens()
    assert await drafter(gmail, tokens).create_draft(reply) == "r1"
    assert tokens.asked == [False, True]
    assert (gmail.count(CREATE), list(gmail.drafts)) == (2, ["r1"])
    # Refused with the new one too: no draft, and Gmail is not asked a third time.
    gmail.fail(CREATE, httpx.Response(401, json={}), httpx.Response(401, json={}))
    with pytest.raises(MailAuthError):
        await drafter(gmail).create_draft(reply)
    assert (gmail.count(CREATE), list(gmail.drafts)) == (4, ["r1"])


NOT_MADE = [
    (rate_limited(), MailRateLimitedError),
    (httpx.Response(429, json={}), MailRateLimitedError),
    (httpx.Response(503, text="<html>down</html>"), MailUnavailableError),
    (httpx.ReadTimeout("slow"), MailUnavailableError),
    (
        httpx.Response(400, json={"error": {"errors": [{"reason": "invalidArgument"}]}}),
        MailUnavailableError,
    ),
    # An answer that does not say which draft was made.
    (httpx.Response(200, text="<html>ok</html>"), MailUnavailableError),
    (httpx.Response(200, json=["r1"]), MailUnavailableError),
    (httpx.Response(200, json={"message": {"id": "ofr1"}}), MailUnavailableError),
    (httpx.Response(200, json={"id": 7}), MailUnavailableError),
    (httpx.Response(200, json={"id": "../r1"}), MailUnavailableError),
]


@pytest.mark.parametrize(("answer", "error"), NOT_MADE)
async def test_a_draft_gmail_does_not_say_it_made_is_an_error_and_not_a_draft(
    answer: httpx.Response | Exception, error: type[Exception]
) -> None:
    gmail = delivered()
    reply = await answering(gmail)
    gmail.fail(CREATE, answer)
    with pytest.raises(error):
        await drafter(gmail).create_draft(reply)
    assert gmail.drafts == {}
    assert gmail.count(CREATE) == 1


async def test_only_a_thread_that_was_named_can_be_the_thing_that_is_gone() -> None:
    gmail = delivered()
    reply = (await answering(gmail)).model_copy(update={"thread_id": None})
    gmail.fail(CREATE, httpx.Response(404, json={}))
    with pytest.raises(MailUnavailableError):
        await drafter(gmail).create_draft(reply)


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (rate_limited(), MailRateLimitedError),
        (httpx.Response(503, text="<html>down</html>"), MailUnavailableError),
        (httpx.ReadTimeout("slow"), MailUnavailableError),
        # Not knowing whether the draft is there is not the same as its not being there.
        (httpx.Response(404, json={}), MailUnavailableError),
        (httpx.Response(200, text="<html>ok</html>"), MailUnavailableError),
        (httpx.Response(200, json={"drafts": "r1"}), MailUnavailableError),
        (httpx.Response(200, json={"drafts": ["r1"]}), MailUnavailableError),
        (httpx.Response(200, json={"drafts": [{"message": {"id": "ofr1"}}]}), MailUnavailableError),
        (httpx.Response(200, json={"drafts": [{"id": "../r1"}]}), MailUnavailableError),
    ],
)
async def test_a_search_gmail_does_not_answer_is_not_taken_for_no_draft(
    answer: httpx.Response | Exception, error: type[Exception]
) -> None:
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    gmail.fail(LIST, answer)
    with pytest.raises(error):
        await drafter(gmail).find_draft(reply)


async def test_of_two_drafts_with_one_message_id_the_first_is_the_one() -> None:
    """Two calls at the same moment can each make the draft. Whichever is found stands
    for both: nothing depends on which, and neither was sent."""
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    assert await drafter(gmail).create_draft(reply) == "r2"
    assert await drafter(gmail).find_draft(reply) == "r1"


async def test_what_reaches_the_drafts_is_one_kind_of_request_and_nothing_is_sent() -> None:
    """Everything the adapter can do to the drafts, done once. Gmail is asked to make a
    draft and to list drafts, and for nothing else: the fake answers no other request
    that changes something, so a request to send would fail here."""
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    assert await drafter(gmail).find_draft(reply) == "r1"
    assert [method for method, _ in gmail.calls] == [CREATE, LIST]
    assert {method for method, _ in gmail.writes} == {CREATE}
    # The draft is a message of the mailbox with the label DRAFT and no other: not in
    # the inbox, and not sent.
    assert gmail.messages["ofr1"]["labelIds"] == ["DRAFT"]
