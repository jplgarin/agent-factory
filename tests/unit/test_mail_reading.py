"""Reading one message, and a mailbox's labels, from each provider (SPEC 5.1). Gmail answers
through a fake of its API with the shapes of Google's reference, and iCloud through an IMAP
server on a local socket. Reading must leave a message as it was. Every message here is
synthetic."""

from collections.abc import Iterator
from email.message import EmailMessage
from typing import Any

import httpx
import pytest

from core.mail.models import BodySource, MailLabel
from core.mail.provider import MailReader, MailUnavailableError
from integrations.mail.content import Leaf
from integrations.mail.gmail import (
    GmailProvider,
    _collect,  # pyright: ignore[reportPrivateUsage]
    parse_content,
)
from integrations.mail.imap import (
    BODY_BYTES,
    ImapAccount,
    ImapProvider,
    ImapServer,
    ImapSession,
    _content,  # pyright: ignore[reportPrivateUsage]
    sent_key,
)
from tests.fixtures.gmail_fake import TOKEN, FakeGmail, payload_of
from tests.fixtures.imap_fake import LOGIN, PASSWORD, READING, SENT, FakeImap, plain_connect

PDF = b"%PDF-1.4 synthetic"


def written(
    text: str = "See you on Friday.", *, html: str | None = None, file: bytes | None = None
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = "Sam Sender <sam@example.com>"
    message["To"] = "alex.example@example.com"
    message["Subject"] = "Lunch on Friday?"
    message.set_content(text)
    if html is not None:
        message.add_alternative(html, subtype="html")
    if file is not None:
        message.add_attachment(file, maintype="application", subtype="pdf", filename="menu.pdf")
    return message


async def _token(_: bool) -> str:
    return TOKEN


def gmail_reader(gmail: FakeGmail) -> GmailProvider:
    return GmailProvider(gmail.client(), _token)


# Gmail


async def test_gmail_hands_over_the_text_of_a_message_and_names_its_files() -> None:
    gmail = FakeGmail()
    gmail.deliver("m1", body=written(html="<p>See you on <b>Friday</b>.</p>", file=PDF))
    reader: MailReader = gmail_reader(gmail)
    content = await reader.content("m1")
    assert content is not None
    assert (content.text, content.source) == ("See you on Friday.", BodySource.PLAIN)
    assert (content.truncated, content.partial) == (False, False)
    assert [(f.name, f.content_type, f.size_bytes) for f in content.attachments] == [
        ("menu.pdf", "application/pdf", len(PDF))
    ]


async def test_gmail_is_asked_for_the_parts_and_for_nothing_that_changes_the_message() -> None:
    gmail = FakeGmail()
    gmail.deliver("m1", body="Hello.")
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return gmail.answer(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    assert await GmailProvider(http, _token).content("m1") is not None
    # One GET in the format that carries the parts. A GET marks nothing as read.
    assert [(r.method, r.url.params["format"]) for r in seen] == [("GET", "full")]
    assert gmail.messages["m1"]["labelIds"] == ["INBOX", "UNREAD", "CATEGORY_PERSONAL"]


async def test_a_gmail_message_that_is_only_a_web_page_is_turned_into_text() -> None:
    page = EmailMessage()
    page.set_content(
        '<p>Your <a href="https://track.example/x">order</a> is on its way.</p>', subtype="html"
    )
    gmail = FakeGmail()
    gmail.deliver("m1", body=page)
    content = await gmail_reader(gmail).content("m1")
    assert content is not None
    assert (content.text, content.source) == (
        "Your order [track.example] is on its way.",
        BodySource.HTML,
    )


async def test_a_gmail_message_that_is_gone_or_was_never_one_is_none() -> None:
    gmail = FakeGmail()
    reader = gmail_reader(gmail)
    assert await reader.content("nothere") is None
    # Not an ID Gmail gives out: it is not put into a URL.
    assert await reader.content("../labels") is None
    assert await reader.content("a b") is None
    assert gmail.count("messages.get") == 1


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"id": "m1"}),
        httpx.Response(200, json={"id": "m1", "payload": "not parts"}),
        httpx.Response(200, text="not json"),
        httpx.Response(500, json={}),
        httpx.ConnectError("no route"),
    ],
)
async def test_a_gmail_answer_without_a_message_in_it_is_no_answer(
    answer: httpx.Response | Exception,
) -> None:
    gmail = FakeGmail()
    gmail.deliver("m1", body="Hello.")
    gmail.fail("messages.get", answer)
    with pytest.raises(MailUnavailableError):
        await gmail_reader(gmail).content("m1")


def test_text_that_gmail_hands_out_apart_is_said_to_be_missing() -> None:
    # The reference: a part's data "may be empty ... when the body data is sent as a
    # separate attachment", and then the part carries an attachment ID.
    apart = {"mimeType": "text/plain", "filename": "", "body": {"attachmentId": "A1", "size": 9}}
    content = parse_content(apart)
    assert (content.text, content.source, content.partial) == ("", BodySource.NONE, True)
    # A part with nothing in it is simply empty.
    empty = parse_content({"mimeType": "text/plain", "body": {"size": 0}})
    assert (empty.text, empty.partial) == ("", False)


def test_a_gmail_payload_that_is_not_as_the_reference_says_is_read_as_far_as_it_goes() -> None:
    text = {"mimeType": "text/plain", "body": {"size": 5, "data": "SGVsbG8"}}
    odd: list[dict[str, Any]] = [
        {},
        {"mimeType": None, "body": None, "headers": None, "parts": None},
        {"mimeType": "text/plain", "body": {"data": "not base64!!", "size": "nine"}},
        {"mimeType": "text/plain", "body": {"data": 5}},
        {"mimeType": "multipart/mixed", "parts": ["no", 7, text]},
        {"mimeType": "text/plain", "headers": ["no", {"name": 1, "value": 2}], "body": {}},
        {"mimeType": "application/pdf", "filename": "a.pdf", "body": {"size": True}},
    ]
    for payload in odd:
        assert isinstance(parse_content(payload).text, str)
    assert parse_content(odd[4]).text == "Hello"
    assert parse_content(odd[2]).partial is True
    assert parse_content(odd[6]).attachments[0].size_bytes == 0


def test_a_gmail_part_is_read_in_the_character_set_its_own_header_names() -> None:
    written_in_latin = EmailMessage()
    written_in_latin.set_content("Señor", charset="iso-8859-1", cte="8bit")
    payload = payload_of(written_in_latin)
    assert parse_content(payload).text == "Señor"
    # Named twice, the first counts, as it does for a mail program.
    payload["headers"].append({"name": "Content-Type", "value": "text/plain; charset=utf-16"})
    assert parse_content(payload).text == "Señor"


def test_the_content_of_a_gmail_file_is_not_taken_in_even_when_it_is_handed_over() -> None:
    inline = {
        "mimeType": "application/pdf",
        "filename": "a.pdf",
        "body": {"size": 5, "data": "SGVsbG8"},
    }
    leaves: list[Leaf] = []
    _collect(inline, leaves, 0)
    assert [(leaf.attached, leaf.data, leaf.size) for leaf in leaves] == [(True, None, 5)]


def test_a_gmail_file_is_a_file_whatever_it_holds() -> None:
    message = written("The message itself.")
    message.add_attachment("secret notes", filename="notes.txt")
    inner = written("A forwarded message.")
    message.add_attachment(inner)
    content = parse_content(payload_of(message))
    assert content.text == "The message itself."
    assert [f.content_type for f in content.attachments] == ["text/plain", "message/rfc822"]


def test_gmail_parts_nested_without_end_are_not_followed() -> None:
    payload: dict[str, Any] = {"mimeType": "text/plain", "body": {"data": "SGVsbG8", "size": 5}}
    for _ in range(40):
        payload = {"mimeType": "multipart/mixed", "parts": [payload]}
    assert parse_content(payload).text == ""
    wide = {
        "mimeType": "multipart/mixed",
        "parts": [dict(payload_of(written())) for _ in range(300)],
    }
    assert parse_content(wide).text.count("See you on Friday.") == 200


async def test_gmail_lists_its_labels_with_their_names() -> None:
    gmail = FakeGmail(labels={"Label_7": "AF/finance", "Label_12": "Trips"})
    labels = await gmail_reader(gmail).labels()
    assert MailLabel(id="INBOX", name="INBOX", system=True) in labels
    assert labels[-2:] == (
        MailLabel(id="Label_7", name="AF/finance", system=False),
        MailLabel(id="Label_12", name="Trips", system=False),
    )
    assert gmail.calls[-1] == ("labels.list", {})


async def test_a_label_that_is_not_one_is_left_out_and_a_long_name_is_cut() -> None:
    gmail = FakeGmail()
    listed = [
        {"id": "Label_1", "name": "n" * 400, "type": "user"},
        {"id": "not an id", "name": "x", "type": "user"},
        {"id": "Label_2", "name": 5},
        {"name": "no id"},
        "not a label",
        {"id": "Label_3", "name": "Kept"},
    ]
    gmail.fail("labels.list", httpx.Response(200, json={"labels": listed}))
    labels = await gmail_reader(gmail).labels()
    assert [(label.id, len(label.name), label.system) for label in labels] == [
        ("Label_1", 250, False),
        ("Label_3", 4, False),
    ]
    gmail.fail("labels.list", httpx.Response(200, json={}))
    assert await gmail_reader(gmail).labels() == ()


async def test_no_labels_from_gmail_is_no_answer_and_not_an_empty_list() -> None:
    gmail = FakeGmail()
    gmail.fail("labels.list", httpx.Response(404, json={}))
    with pytest.raises(MailUnavailableError):
        await gmail_reader(gmail).labels()


# iCloud, over IMAP


@pytest.fixture
def imap() -> Iterator[FakeImap]:
    with FakeImap() as server:
        yield server


def imap_reader(fake: FakeImap) -> ImapProvider:
    account = ImapAccount(ImapServer("127.0.0.1", fake.port), LOGIN, PASSWORD)
    return ImapProvider(ImapSession(account, plain_connect()))


def crlf(message: EmailMessage) -> bytes:
    return message.as_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


async def test_an_imap_message_is_read_as_text_with_its_files_named(imap: FakeImap) -> None:
    uid = imap.deliver(raw=crlf(written(html="<p>See you on <b>Friday</b>.</p>", file=PDF)))
    provider = imap_reader(imap)
    reader: MailReader = provider
    try:
        content = await reader.content(f"inbox.7.{uid}")
    finally:
        await provider.close()
    assert content is not None
    assert (content.text, content.source) == ("See you on Friday.", BodySource.PLAIN)
    assert (content.truncated, content.partial) == (False, False)
    assert [(f.name, f.size_bytes) for f in content.attachments] == [("menu.pdf", len(PDF))]


async def test_reading_an_imap_message_changes_nothing_in_the_mailbox(imap: FakeImap) -> None:
    uid = imap.deliver(raw=crlf(written()))
    sent = imap.deliver(SENT, raw=crlf(written("Sent text.")))
    provider = imap_reader(imap)
    try:
        assert await provider.content(f"inbox.7.{uid}") is not None
        in_sent = await provider.content(f"{sent_key(SENT)}.9.{sent}")
    finally:
        await provider.close()
    assert in_sent is not None
    assert in_sent.text == "Sent text."
    assert imap.verbs() <= READING
    assert {"SELECT", "STORE", "UID STORE", "EXPUNGE"}.isdisjoint(imap.verbs())
    # Its beginning is peeked at: a plain BODY[] would mark the message as read.
    fetches = [command for command in imap.commands if command.startswith("UID FETCH")]
    assert fetches == [
        f"UID FETCH {uid} (BODY.PEEK[]<0.{BODY_BYTES}> RFC822.SIZE)",
        f"UID FETCH {sent} (BODY.PEEK[]<0.{BODY_BYTES}> RFC822.SIZE)",
    ]
    assert imap.folders["INBOX"].messages[uid].flags == set()


async def test_only_the_beginning_of_a_large_imap_message_is_read(imap: FakeImap) -> None:
    with_file = imap.deliver(raw=crlf(written("The whole text.", file=b"x" * (BODY_BYTES * 2))))
    long_text = imap.deliver(raw=crlf(written("word " * BODY_BYTES)))
    provider = imap_reader(imap)
    try:
        first = await provider.content(f"inbox.7.{with_file}")
        second = await provider.content(f"inbox.7.{long_text}")
    finally:
        await provider.close()
    assert first is not None
    assert second is not None
    # The text came before the file, and is all there. The file was not read to its end.
    assert (first.text, first.truncated, first.partial) == ("The whole text.", False, True)
    assert (second.truncated, second.partial) == (True, True)
    assert second.text.startswith("word word")


@pytest.mark.parametrize(
    "provider_id",
    ["inbox.7.99", "inbox.8.1", "sent-00000000.9.1", "not a message", "inbox.7", ""],
)
async def test_an_imap_message_that_is_not_there_is_none(imap: FakeImap, provider_id: str) -> None:
    imap.deliver(raw=crlf(written()))
    provider = imap_reader(imap)
    try:
        assert await provider.content(provider_id) is None
    finally:
        await provider.close()


async def test_a_name_that_is_no_message_is_not_sent_to_the_imap_server(imap: FakeImap) -> None:
    provider = imap_reader(imap)
    try:
        assert await provider.content("inbox.7.1 (BODY[])") is None
    finally:
        await provider.close()
    assert imap.connections == 0


async def test_an_empty_imap_message_has_no_text(imap: FakeImap) -> None:
    uid = imap.deliver()
    provider = imap_reader(imap)
    try:
        content = await provider.content(f"inbox.7.{uid}")
    finally:
        await provider.close()
    assert content is not None
    assert (content.text, content.source, content.partial) == ("", BodySource.NONE, True)


@pytest.mark.parametrize("trouble", ["refused", "no body"])
async def test_an_imap_answer_without_the_message_in_it_is_no_answer(
    imap: FakeImap, trouble: str
) -> None:
    uid = imap.deliver(raw=crlf(written()))
    if trouble == "refused":
        imap.failing["UID FETCH"] = "NO [SERVERBUG] Cannot fetch"
    else:
        imap.leaves_out_the_body = True
    provider = imap_reader(imap)
    try:
        with pytest.raises(MailUnavailableError):
            await provider.content(f"inbox.7.{uid}")
    finally:
        await provider.close()


def test_without_a_size_a_full_measure_is_taken_for_a_message_that_goes_on() -> None:
    raw = crlf(written("Short."))
    assert _content({b"BODY[]<0>": raw}).partial is False
    filled = raw + b"x" * (BODY_BYTES - len(raw))
    assert _content({b"BODY[]<0>": filled}).partial is True
    assert _content({b"BODY[]<0>": raw, b"RFC822.SIZE": len(raw) + 1}).partial is True
