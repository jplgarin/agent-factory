"""Writing a reply into the drafts of a Gmail mailbox (SPEC 5.1) and finding it there
again, against a fake of the API with the shapes of Google's reference:
`users.drafts.create`, `users.drafts.list` and `users.drafts.get`. Nothing here sends: the
adapter has no method that does, and the fake answers no request that would. Every message
is synthetic."""

import base64
from email.message import EmailMessage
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
from integrations.mail.gmail import (
    DRAFT_PAGE_SIZE,
    MAX_DRAFT_PAGES,
    MAX_THREAD_DRAFTS,
    GmailProvider,
)
from tests.fixtures.gmail_fake import ADDRESS, TOKEN, FakeGmail, rate_limited

CREATE, LIST, GET = "drafts.create", "drafts.list", "drafts.get"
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


async def test_gmail_gives_a_draft_a_message_id_of_its_own() -> None:
    """Seen with the first real draft, and not in Google's pages: the Message-ID a draft
    is handed does not find it afterwards. Everything else it was handed stays."""
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    written, _ = gmail.drafts["r1"]
    assert str(written["Message-ID"]) != reply.message_id
    assert str(written["Message-ID"]).endswith("@mail.gmail.com>")
    assert str(written["In-Reply-To"]) == reply.in_reply_to


async def test_a_draft_is_found_again_by_its_thread_what_it_answers_and_its_text() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    other = await answering(gmail, body="Friday does not work for me.")
    assert await drafter(gmail).find_draft(reply) is None
    assert await drafter(gmail).create_draft(reply) == "r1"
    gmail.calls.clear()
    assert await drafter(gmail).find_draft(reply) == "r1"
    # The drafts are listed, as many at once as Gmail hands over, and the one of the
    # thread is read with its text. Nothing is searched for by words out of a message.
    assert gmail.calls == [
        (LIST, {"maxResults": [str(DRAFT_PAGE_SIZE)]}),
        (GET, {"format": ["full"]}),
    ]
    # Another text is another draft, and is not there.
    assert await drafter(gmail).find_draft(other) is None
    assert await drafter(gmail).create_draft(other) == "r2"
    assert await drafter(gmail).find_draft(other) == "r2"
    assert await drafter(gmail).find_draft(reply) == "r1"
    # Looking for a draft changes nothing.
    assert [method for method, _ in gmail.writes] == [CREATE, CREATE]


async def test_the_same_text_in_answer_to_another_message_is_another_draft() -> None:
    gmail = delivered()
    gmail.deliver("m2")
    # Two messages of one conversation.
    gmail.messages["m2"]["threadId"] = "threadm1"
    first, second = await answering(gmail, "m1"), await answering(gmail, "m2")
    assert (first.thread_id, second.thread_id) == ("threadm1", "threadm1")
    assert first.body == second.body
    assert await drafter(gmail).create_draft(first) == "r1"
    assert await drafter(gmail).find_draft(second) is None
    assert await drafter(gmail).find_draft(first) == "r1"


async def test_a_draft_of_another_thread_is_not_even_opened() -> None:
    gmail = delivered()
    gmail.deliver("m2")
    first, second = await answering(gmail, "m1"), await answering(gmail, "m2")
    assert await drafter(gmail).create_draft(first) == "r1"
    gmail.calls.clear()
    assert await drafter(gmail).find_draft(second) is None
    assert [method for method, _ in gmail.calls] == [LIST]


def by_the_owner(reply: ReplyDraft, *, body: str | None = None) -> EmailMessage:
    """A draft the owner wrote in answer to the same message, as a mail program writes
    one: the text, and the same text as a web page."""
    written = EmailMessage()
    written["From"] = reply.sender
    written["To"] = reply.to
    written["Subject"] = reply.subject
    written["In-Reply-To"] = reply.in_reply_to
    written.set_content(body or reply.body)
    written.add_alternative(f"<p>{body or reply.body}</p>", subtype="html")
    return written


SAME = "the message the reply answers"


def plain(
    reply: ReplyDraft, *, body: str | None = None, answers: str | None = SAME
) -> EmailMessage:
    """A draft of plain text in the reply's place, with another text or in answer to
    something else."""
    written = EmailMessage()
    written["From"], written["To"] = reply.sender, reply.to
    named = reply.in_reply_to if answers == SAME else answers
    if named is not None:
        written["In-Reply-To"] = named
    written.set_content(body or reply.body)
    return written


async def test_a_draft_the_owner_wrote_in_the_same_thread_is_not_taken_for_the_reply() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    # With the same words, and not written the way this system writes a draft: as text
    # and web page, as a mail program does, or as a web page alone.
    gmail.keep_draft(by_the_owner(reply), "threadm1")
    as_a_page = plain(reply)
    as_a_page.set_content(reply.body, subtype="html")
    gmail.keep_draft(as_a_page, "threadm1")
    # Plain text, in answer to something else, or to nothing, or with another text.
    gmail.keep_draft(plain(reply, answers="<another@mail.example>"), "threadm1")
    gmail.keep_draft(plain(reply, answers=None), "threadm1")
    gmail.keep_draft(plain(reply, body="Friday works for me. Or Saturday."), "threadm1")
    assert await drafter(gmail).find_draft(reply) is None
    assert gmail.count(GET) == 5
    # Among them, the one that is the reply is found.
    assert await drafter(gmail).create_draft(reply) == "r6"
    assert await drafter(gmail).find_draft(reply) == "r6"


@pytest.mark.parametrize(
    "body",
    [
        "Friday works for me.",
        "Two lines.\nAnd a second one.\n\nAnd a paragraph.",
        "Con e\u00f1e: ma\u00f1ana a las 13:00. \u65e5\u672c\u8a9e",
        "ends with empty lines\n\n",
        "x" * 2000 + "\nA long line, and a short one.",
        f"To: {ADDRESS}\n\nA line that looks like a header.",
    ],
)
async def test_a_text_is_the_same_text_after_gmail_has_kept_it(body: str) -> None:
    gmail = delivered()
    reply = await answering(gmail, body=body)
    assert await drafter(gmail).create_draft(reply) == "r1"
    assert await drafter(gmail).find_draft(reply) == "r1"
    # One character more or less is another text.
    assert await drafter(gmail).find_draft(await answering(gmail, body=body + "!")) is None


async def test_a_draft_whose_text_cannot_be_read_as_text_is_not_the_reply() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    listed = {"id": "r1", "message": {"id": "ofr1", "threadId": "threadm1"}}
    headers = [{"name": "In-Reply-To", "value": reply.in_reply_to}]
    for body in ({"data": "/w=="}, {"data": "not base64 !"}, {"attachmentId": "A1"}, {}, None):
        payload = {"mimeType": "text/plain", "headers": headers, "body": body}
        gmail.fail(GET, httpx.Response(200, json=listed | {"message": {"payload": payload}}))
        assert await drafter(gmail).find_draft(reply) is None, body


async def test_a_reply_that_joined_no_thread_has_nothing_to_be_found_by() -> None:
    gmail = delivered()
    reply = (await answering(gmail)).model_copy(update={"in_reply_to": None, "thread_id": None})
    assert await drafter(gmail).create_draft(reply) == "r1"
    gmail.calls.clear()
    assert await drafter(gmail).find_draft(reply) is None
    # Gmail is not asked: it could only be found by going through every draft's text.
    assert gmail.calls == []


async def test_a_draft_is_found_on_whatever_page_of_the_listing_it_is() -> None:
    gmail = delivered()
    gmail.deliver("m2")
    gmail.draft_page_limit = 2
    reply, other = await answering(gmail, "m1"), await answering(gmail, "m2")
    for number in range(5):
        gmail.keep_draft(plain(other, body=f"Another draft, number {number}."), "threadm2")
    assert await drafter(gmail).create_draft(reply) == "r6"
    gmail.calls.clear()
    assert await drafter(gmail).find_draft(reply) == "r6"
    # Three pages of two, and the one draft of the thread opened.
    assert [params.get("pageToken") for method, params in gmail.calls if method == LIST] == [
        None,
        ["2"],
        ["4"],
    ]
    assert gmail.count(GET) == 1
    # A draft that is not there is looked for to the last page.
    gmail.discard_draft("r6")
    gmail.calls.clear()
    assert await drafter(gmail).find_draft(reply) is None
    assert gmail.count(LIST) == 3


async def test_a_draft_thrown_away_while_it_was_looked_for_is_not_found() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    # Listed, and gone when it is opened.
    gmail.fail(GET, httpx.Response(404, json={}))
    assert await drafter(gmail).find_draft(reply) is None


async def test_a_mailbox_with_more_drafts_than_are_looked_through_is_not_called_empty() -> None:
    """Not knowing whether the draft is there is not the same as its not being there."""
    gmail = delivered()
    gmail.deliver("m2")
    gmail.draft_page_limit = 1
    reply, other = await answering(gmail, "m1"), await answering(gmail, "m2")
    for number in range(MAX_DRAFT_PAGES):
        gmail.keep_draft(plain(other, body=f"Another draft, number {number}."), "threadm2")
    assert await drafter(gmail).find_draft(reply) is None
    assert gmail.count(LIST) == MAX_DRAFT_PAGES
    # One more, and the listing does not end within the pages that are read.
    gmail.keep_draft(plain(other, body="One more."), "threadm2")
    with pytest.raises(MailUnavailableError):
        await drafter(gmail).find_draft(reply)


async def test_a_thread_with_more_drafts_than_are_opened_is_not_called_empty() -> None:
    gmail = delivered()
    reply = await answering(gmail)
    for number in range(MAX_THREAD_DRAFTS):
        gmail.keep_draft(plain(reply, body=f"A draft of the owner's, number {number}."), "threadm1")
    assert await drafter(gmail).find_draft(reply) is None
    assert gmail.count(GET) == MAX_THREAD_DRAFTS
    gmail.keep_draft(plain(reply, body="One more."), "threadm1")
    with pytest.raises(MailUnavailableError):
        await drafter(gmail).find_draft(reply)
    assert gmail.count(GET) == 2 * MAX_THREAD_DRAFTS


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
        (httpx.Response(200, json={"drafts": [], "nextPageToken": 7}), MailUnavailableError),
        (httpx.Response(200, json={"drafts": [], "nextPageToken": ""}), MailUnavailableError),
    ],
)
async def test_a_listing_gmail_does_not_give_is_not_taken_for_no_draft(
    answer: httpx.Response | Exception, error: type[Exception]
) -> None:
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    gmail.fail(LIST, answer)
    with pytest.raises(error):
        await drafter(gmail).find_draft(reply)


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (rate_limited(), MailRateLimitedError),
        (httpx.Response(503, text="<html>down</html>"), MailUnavailableError),
        (httpx.ReadTimeout("slow"), MailUnavailableError),
        (httpx.Response(200, text="<html>ok</html>"), MailUnavailableError),
        (httpx.Response(200, json={"id": "r1"}), MailUnavailableError),
        (httpx.Response(200, json={"id": "r1", "message": {"id": "ofr1"}}), MailUnavailableError),
        (
            httpx.Response(200, json={"id": "r1", "message": {"payload": "text"}}),
            MailUnavailableError,
        ),
    ],
)
async def test_a_draft_gmail_does_not_hand_over_is_not_taken_for_another_draft(
    answer: httpx.Response | Exception, error: type[Exception]
) -> None:
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    gmail.fail(GET, answer)
    with pytest.raises(error):
        await drafter(gmail).find_draft(reply)


async def test_a_later_page_gmail_no_longer_takes_is_not_taken_for_the_end() -> None:
    gmail = delivered()
    gmail.deliver("m2")
    gmail.draft_page_limit = 1
    reply, other = await answering(gmail, "m1"), await answering(gmail, "m2")
    gmail.keep_draft(plain(other, body="Another draft."), "threadm2")
    assert await drafter(gmail).create_draft(reply) == "r2"
    for answer in (
        httpx.Response(400, json={"error": {"errors": [{"reason": "invalidArgument"}]}}),
        httpx.Response(404, json={}),
    ):
        gmail.fail_call(LIST, gmail.count(LIST) + 2, answer)
        with pytest.raises(MailUnavailableError):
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
    draft, to list the drafts and to hand one over, and for nothing else: the fake answers
    no other request that changes something, so a request to send would fail here."""
    gmail = delivered()
    reply = await answering(gmail)
    assert await drafter(gmail).create_draft(reply) == "r1"
    assert await drafter(gmail).find_draft(reply) == "r1"
    assert [method for method, _ in gmail.calls] == [CREATE, LIST, GET]
    assert {method for method, _ in gmail.writes} == {CREATE}
    # The draft is a message of the mailbox with the label DRAFT and no other: not in
    # the inbox, and not sent.
    assert gmail.messages["ofr1"]["labelIds"] == ["DRAFT"]
