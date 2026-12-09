"""Changing one message of a Gmail mailbox (SPEC 5.1): marking it as read, giving it labels
and taking it out of the inbox, against a fake of the API with the shapes of Google's
reference. Nothing here deletes a message or sends one, and nothing asked for by a label's
name can put a message in the bin. Every message is synthetic."""

from typing import Any

import httpx
import pytest

from core.mail.provider import (
    MailAuthError,
    MailRateLimitedError,
    MailUnavailableError,
    MailWriter,
)
from integrations.mail.gmail import GmailProvider
from tests.fixtures.gmail_fake import TOKEN, FakeGmail, rate_limited

MODIFY, CREATE, LIST = "messages.modify", "labels.create", "labels.list"


class Tokens:
    """Stands in for the worker's token source, and counts how often it is asked."""

    def __init__(self) -> None:
        self.asked: list[bool] = []

    async def __call__(self, refused_before: bool) -> str:
        self.asked.append(refused_before)
        return TOKEN


def writer(gmail: FakeGmail, tokens: Tokens | None = None) -> MailWriter:
    return GmailProvider(gmail.client(), tokens or Tokens())


def delivered(**labels: str) -> FakeGmail:
    """A mailbox with one unread message in its inbox, and the labels its owner made."""
    gmail = FakeGmail(labels=labels)
    gmail.deliver("m1")
    return gmail


def labels_of(gmail: FakeGmail, message_id: str = "m1") -> list[str]:
    carried: list[str] = gmail.messages[message_id]["labelIds"]
    return carried


def modified(*, add: tuple[str, ...] = (), remove: tuple[str, ...] = ()) -> tuple[str, Any]:
    return (MODIFY, {"addLabelIds": list(add), "removeLabelIds": list(remove)})


async def test_marking_as_read_takes_the_unread_label_away_and_nothing_else() -> None:
    gmail = delivered()
    assert await writer(gmail).mark_read("m1") is True
    assert gmail.writes == [modified(remove=("UNREAD",))]
    assert labels_of(gmail) == ["INBOX", "CATEGORY_PERSONAL"]
    # Asked for again, the message is as it was after the first time.
    assert await writer(gmail).mark_read("m1") is True
    assert labels_of(gmail) == ["INBOX", "CATEGORY_PERSONAL"]


async def test_archiving_takes_a_message_out_of_the_inbox_and_keeps_it() -> None:
    gmail = delivered(Label_7="AF/finance")
    gmail.relabel("m1", add=("Label_7",))
    assert await writer(gmail).archive("m1") is True
    assert gmail.writes == [modified(remove=("INBOX",))]
    # Still there, still unread, with the labels it had, and not in the bin.
    assert labels_of(gmail) == ["UNREAD", "CATEGORY_PERSONAL", "Label_7"]
    assert await writer(gmail).archive("m1") is True
    assert labels_of(gmail) == ["UNREAD", "CATEGORY_PERSONAL", "Label_7"]


async def test_labels_are_given_by_name_and_one_that_is_missing_is_made_once() -> None:
    gmail = delivered(Label_7="AF/finance")
    assert await writer(gmail).add_labels("m1", ["AF/finance", "AF/travel"]) is True
    made = {
        "name": "AF/travel",
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }
    assert gmail.writes == [(CREATE, made), modified(add=("Label_7", "Label_2"))]
    assert gmail.labels == {"Label_7": "AF/finance", "Label_2": "AF/travel"}
    # What the message carried stays, and so does its place in the inbox.
    assert labels_of(gmail) == ["INBOX", "UNREAD", "CATEGORY_PERSONAL", "Label_7", "Label_2"]
    # The second time both labels are there: none is made, and none is given twice.
    assert await writer(gmail).add_labels("m1", ["AF/finance", "AF/travel"]) is True
    assert gmail.count(CREATE) == 1
    assert labels_of(gmail) == ["INBOX", "UNREAD", "CATEGORY_PERSONAL", "Label_7", "Label_2"]


async def test_a_label_its_owner_wrote_in_other_letters_is_that_label() -> None:
    gmail = delivered(Label_3="af/Finance")
    assert await writer(gmail).add_labels("m1", ["AF/finance"]) is True
    assert gmail.writes == [modified(add=("Label_3",))]


async def test_a_label_somebody_else_made_meanwhile_is_taken() -> None:
    gmail = delivered(Label_9="AF/finance")
    # The first look at the labels was taken before the other one made it.
    gmail.fail(LIST, httpx.Response(200, json={"labels": []}))
    assert await writer(gmail).add_labels("m1", ["AF/finance"]) is True
    assert [method for method, _ in gmail.calls] == [LIST, CREATE, LIST, MODIFY]
    assert gmail.writes[-1] == modified(add=("Label_9",))
    assert gmail.labels == {"Label_9": "AF/finance"}


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}]}}),
        httpx.Response(404, json={}),
        httpx.Response(500, text="<html>down</html>"),
        httpx.ConnectError("no route"),
        # An answer that is no label: no ID, an ID that is none, and not JSON at all.
        httpx.Response(200, json={"name": "AF/travel"}),
        httpx.Response(200, json={"id": "../messages", "name": "AF/travel"}),
        httpx.Response(200, json={"id": 7}),
        httpx.Response(200, text="made"),
    ],
)
async def test_a_label_that_could_not_be_made_leaves_the_message_as_it_was(
    answer: httpx.Response | Exception,
) -> None:
    gmail = delivered()
    gmail.fail(CREATE, answer)
    with pytest.raises(MailUnavailableError, match=r"^a label that could not be made$"):
        await writer(gmail).add_labels("m1", ["AF/travel"])
    assert gmail.count(MODIFY) == 0
    assert labels_of(gmail) == ["INBOX", "UNREAD", "CATEGORY_PERSONAL"]


async def test_being_told_to_slow_down_while_making_a_label_is_said_as_such() -> None:
    gmail = delivered()
    gmail.fail(CREATE, rate_limited())
    with pytest.raises(MailRateLimitedError):
        await writer(gmail).add_labels("m1", ["AF/travel"])
    assert gmail.count(MODIFY) == 0


@pytest.mark.parametrize("name", ["TRASH", "trash", "SPAM", "INBOX", "UNREAD", "STARRED"])
async def test_gmails_own_labels_are_never_given_by_name(name: str) -> None:
    """Whatever asks for a label by its name, a message does not end in the bin or in
    spam, and is not marked in a way only its owner should mark it."""
    gmail = delivered()
    gmail.relabel("m1", remove=("INBOX", "UNREAD"))
    with pytest.raises(MailUnavailableError):
        await writer(gmail).add_labels("m1", [name])
    assert gmail.count(MODIFY) == 0
    assert labels_of(gmail) == ["CATEGORY_PERSONAL"]
    assert gmail.labels == {}


async def test_a_message_that_is_gone_is_said_to_be_gone() -> None:
    gmail = FakeGmail(labels={"Label_7": "AF/finance"})
    change = writer(gmail)
    assert await change.mark_read("m404") is False
    assert await change.archive("m404") is False
    assert await change.add_labels("m404", ["AF/finance"]) is False
    assert gmail.count(MODIFY) == 3


@pytest.mark.parametrize("provider_id", ["", "../labels", "m1/modify", "m 1", "m1?x=1", "m" * 201])
async def test_an_id_gmail_would_not_give_out_never_reaches_a_url(provider_id: str) -> None:
    gmail = delivered()
    change = writer(gmail)
    assert await change.mark_read(provider_id) is False
    assert await change.archive(provider_id) is False
    assert await change.add_labels(provider_id, ["AF/travel"]) is False
    # Not even the labels were looked up or made for it.
    assert gmail.calls == []


async def test_a_refused_access_token_is_replaced_once_and_the_change_made_once() -> None:
    gmail = delivered()
    gmail.fail(MODIFY, httpx.Response(401, json={}))
    tokens = Tokens()
    assert await writer(gmail, tokens).mark_read("m1") is True
    assert tokens.asked == [False, True]
    assert gmail.writes == [modified(remove=("UNREAD",))]
    # Refused with the new one too: the mailbox is not changed and Gmail not asked again.
    gmail.fail(MODIFY, httpx.Response(401, json={}), httpx.Response(401, json={}))
    with pytest.raises(MailAuthError):
        await writer(gmail).archive("m1")
    assert gmail.count(MODIFY) == 4
    assert labels_of(gmail) == ["INBOX", "CATEGORY_PERSONAL"]


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (rate_limited(), MailRateLimitedError),
        (httpx.Response(429, json={}), MailRateLimitedError),
        (httpx.Response(503, text="<html>down</html>"), MailUnavailableError),
        (httpx.ReadTimeout("slow"), MailUnavailableError),
        # A label Gmail does not know, or a request it does not take.
        (
            httpx.Response(400, json={"error": {"errors": [{"reason": "invalidArgument"}]}}),
            MailUnavailableError,
        ),
    ],
)
async def test_a_change_gmail_does_not_make_is_an_error_and_not_a_change(
    answer: httpx.Response | Exception, error: type[Exception]
) -> None:
    gmail = delivered()
    for change in (writer(gmail).mark_read, writer(gmail).archive):
        gmail.fail(MODIFY, answer)
        with pytest.raises(error):
            await change("m1")
    assert gmail.writes == []
    assert labels_of(gmail) == ["INBOX", "UNREAD", "CATEGORY_PERSONAL"]


async def test_what_changes_a_mailbox_is_two_requests_and_no_other() -> None:
    """Everything the adapter can change, done once. Gmail is asked to change a message's
    labels and to make a label, and for nothing else: the fake answers no other request
    that changes something, and no request here names the bin."""
    gmail = delivered()
    change = writer(gmail)
    assert await change.mark_read("m1") is True
    assert await change.add_labels("m1", ["AF/travel"]) is True
    assert await change.archive("m1") is True
    assert {method for method, _ in gmail.writes} == {MODIFY, CREATE}
    carried = [body for method, body in gmail.writes if method == MODIFY]
    assert [(body["addLabelIds"], body["removeLabelIds"]) for body in carried] == [
        ([], ["UNREAD"]),
        (["Label_1"], []),
        ([], ["INBOX"]),
    ]
    assert "m1" in gmail.messages
