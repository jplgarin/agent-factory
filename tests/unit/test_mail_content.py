"""The text of a message out of its parts (integrations/mail/content.py). What a person
would read is kept, what is not text is left out, and a file is named and never read.
Every message here is synthetic."""

from email.message import EmailMessage

import pytest

from core.mail.models import MAX_ATTACHMENTS, MAX_BODY_CHARS, BodySource
from integrations.mail.content import (
    MAX_DEPTH,
    MAX_PARTS,
    MAX_TEXT_BYTES,
    Leaf,
    compose,
    html_to_text,
    is_attached,
    leaves_of_raw,
    tidy,
)

PDF = b"%PDF-1.4 synthetic"


def written(text: str = "See you on Friday.", html: str | None = None) -> EmailMessage:
    message = EmailMessage()
    message["From"] = "Sam Sender <sam@example.com>"
    message["Subject"] = "Lunch"
    message.set_content(text)
    if html is not None:
        message.add_alternative(html, subtype="html")
    return message


def read(message: EmailMessage, **how: bool) -> tuple[str, BodySource]:
    content = compose(leaves_of_raw(message.as_bytes()), **how)
    return content.text, content.source


# Which text is taken


def test_the_plain_text_is_taken_where_the_sender_wrote_one() -> None:
    message = written("See you on Friday.", html="<p>See you on <b>Friday</b>.</p>")
    assert read(message) == ("See you on Friday.", BodySource.PLAIN)


def test_a_message_that_is_only_a_web_page_is_turned_into_text() -> None:
    message = EmailMessage()
    message.set_content(
        "<html><body><p>See you on <b>Friday</b>.</p></body></html>", subtype="html"
    )
    assert read(message) == ("See you on Friday.", BodySource.HTML)


def test_an_empty_plain_part_gives_way_to_the_web_page() -> None:
    message = written("   \n", html="<p>The real text.</p>")
    assert read(message) == ("The real text.", BodySource.HTML)


def test_a_message_without_text_says_so() -> None:
    message = EmailMessage()
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="a.pdf")
    content = compose(leaves_of_raw(message.as_bytes()))
    assert (content.text, content.source, content.truncated) == ("", BodySource.NONE, False)
    assert compose([]).source is BodySource.NONE


def test_text_in_several_parts_is_read_in_their_order() -> None:
    leaves = [
        Leaf("text/plain", data=b"First part."),
        Leaf("image/png", data=b"\x89PNG", size=4),
        Leaf("text/plain", data=b"A note at the end."),
    ]
    assert compose(leaves).text == "First part.\n\nA note at the end."


@pytest.mark.parametrize(
    ("charset", "raw", "expected"),
    [
        ("iso-8859-1", b"Se\xf1or", "Señor"),
        ("utf-8", "Señor".encode(), "Señor"),
        (None, "Señor".encode(), "Señor"),
        # A name Python does not know is read as UTF-8, and what cannot be read is marked.
        ("x-made-up", "Señor".encode(), "Señor"),
        ("utf-8", b"Se\xf1or", "Se\ufffdor"),
    ],
)
def test_text_is_read_in_the_character_set_the_sender_named(
    charset: str | None, raw: bytes, expected: str
) -> None:
    assert compose([Leaf("text/plain", data=raw, charset=charset)]).text == expected


def test_a_transfer_encoding_is_undone() -> None:
    raw = (
        b"Content-Type: text/plain; charset=iso-8859-1\r\n"
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\nHola Se=F1or,\r\nnos vemos.\r\n"
    )
    assert compose(leaves_of_raw(raw)).text == "Hola Señor,\nnos vemos."


# What is not text


def test_characters_nobody_sees_are_taken_out() -> None:
    # A zero width space, a letter of the Unicode tag block, a mark that turns the
    # direction of the text around, a byte order mark, and control characters.
    hidden = "Pay\u200b the\U000e0041 in\u202evoice\ufeff\x00\x07 now"
    assert tidy(hidden) == "Pay the invoice now"
    # The joiner that some scripts and emoji are written with stays.
    assert tidy("a\u200db") == "a\u200db"


def test_empty_lines_and_trailing_spaces_are_cut_down() -> None:
    assert tidy("one  \r\n\r\n\r\n\r\ntwo\t\n\n\n") == "one\n\ntwo"
    assert tidy("a\rb") == "a\nb"


def test_a_web_page_is_read_the_way_it_is_shown() -> None:
    page = (
        "<html><head><title>Offer</title><style>p { color: red }</style></head><body>"
        "<h1>Hello</h1><p>First   line<br>second line</p>"
        "<script>steal()</script><ul><li>one</li><li>two</li></ul>"
        "<table><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>"
        "<noscript>hidden</noscript><pre>kept\n  as it is</pre>"
        "</body></html>"
    )
    assert tidy(html_to_text(page)) == (
        "Hello\n\nFirst line\nsecond line\n\n- one\n- two\n\na b\n\nc d\n\nkept\nas it is"
    )


def test_a_page_that_leaves_its_style_open_in_the_head_still_shows_its_body() -> None:
    page = "<html><head><noscript><p>x</head><body><p>Shown.</p></body></html>"
    assert tidy(html_to_text(page)) == "Shown."


@pytest.mark.parametrize(
    ("link", "shown"),
    [
        # The words name another place than the link leads to: the host is said.
        ('<a href="https://evil.example/login?x=1">paypal.com</a>', "paypal.com [evil.example]"),
        ('<a href="HTTPS://Shop.Example/a">Open</a>', "Open [shop.example]"),
        ('<a href="//cdn.example/a">Open</a>', "Open [cdn.example]"),
        (f'<a href="https://{"h" * 300}.example/">Open</a>', f"Open [{'h' * 100}]"),
        # The words already say where it leads.
        ('<a href="https://shop.example/a">shop.example/a</a>', "shop.example/a"),
        # Not a link to a web page.
        ('<a href="mailto:sam@example.com">Write to Sam</a>', "Write to Sam"),
        ('<a href="javascript:run()">Click</a>', "Click"),
        ('<a href="#top">Up</a>', "Up"),
        ('<a href="">Empty</a>', "Empty"),
        ('<a href="http://[broken">Click</a>', "Click"),
        ("<a>Nowhere</a>", "Nowhere"),
    ],
)
def test_a_link_says_where_it_leads_when_its_words_do_not(link: str, shown: str) -> None:
    assert tidy(html_to_text(f"<p>{link}</p>")) == shown


def test_entities_are_read_and_markup_written_as_text_stays_text() -> None:
    assert tidy(html_to_text("<p>Fish &amp; chips &lt;b&gt; caf&eacute;&nbsp;now</p>")) == (
        "Fish & chips <b> café now"
    )


# Files


def test_a_file_is_named_and_its_content_is_not_kept() -> None:
    message = written()
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="Factura año.pdf")
    leaves = leaves_of_raw(message.as_bytes())
    content = compose(leaves)
    assert content.text == "See you on Friday."
    assert [(f.name, f.content_type, f.size_bytes) for f in content.attachments] == [
        ("Factura año.pdf", "application/pdf", len(PDF))
    ]
    assert all(leaf.data is None for leaf in leaves if leaf.attached)


def test_a_text_file_that_came_with_the_message_is_not_taken_for_its_text() -> None:
    message = written("The message itself.")
    message.add_attachment("secret notes", filename="notes.txt")
    content = compose(leaves_of_raw(message.as_bytes()))
    assert content.text == "The message itself."
    assert [f.name for f in content.attachments] == ["notes.txt"]
    # Nor for text of the message that is missing.
    assert content.partial is False


def test_a_message_that_was_attached_is_named_and_not_read() -> None:
    inner = written("The forwarded text.")
    outer = written("See the attached message.")
    outer.add_attachment(inner)
    content = compose(leaves_of_raw(outer.as_bytes()))
    assert content.text == "See the attached message."
    assert [f.content_type for f in content.attachments] == ["message/rfc822"]


@pytest.mark.parametrize(
    ("content_type", "disposition", "filename", "attached"),
    [
        ("application/pdf", "attachment", "a.pdf", True),
        ("application/pdf", None, "a.pdf", True),
        ("text/plain", "attachment", None, True),
        ("message/rfc822", None, None, True),
        # A picture shown inside the text, such as a logo in a signature.
        ("image/png", "inline", "logo.png", False),
        ("image/png", None, None, False),
        ("text/plain", None, None, False),
        ("text/html", "inline", None, False),
        # Named and not a picture: something to keep.
        ("application/pdf", "inline", "a.pdf", True),
    ],
)
def test_which_parts_are_files(
    content_type: str, disposition: str | None, filename: str | None, attached: bool
) -> None:
    assert is_attached(content_type, disposition, filename) is attached


def test_a_file_name_is_shown_on_one_line_and_cut() -> None:
    leaf = Leaf("application/pdf", filename="a\r\nb\x00\u202e" + "x" * 500, size=1, attached=True)
    name = compose([leaf]).attachments[0].name
    assert name.startswith("a b")
    assert len(name) == 200
    assert compose([Leaf("application/pdf", attached=True, size=-5)]).attachments[0].size_bytes == 0


def test_more_files_than_are_listed_is_said() -> None:
    files = [Leaf("image/png", filename=f"{n}.png", size=1, attached=True) for n in range(60)]
    content = compose([Leaf("text/plain", data=b"Photos."), *files])
    assert (len(content.attachments), content.partial) == (MAX_ATTACHMENTS, True)
    assert compose(files[:MAX_ATTACHMENTS]).partial is False


# What is too long, cut off or missing


def test_text_longer_than_is_handed_on_is_cut_and_said_to_be() -> None:
    content = compose([Leaf("text/plain", data=b"a" * (MAX_BODY_CHARS + 10))])
    assert (len(content.text), content.truncated, content.partial) == (MAX_BODY_CHARS, True, False)
    whole = compose([Leaf("text/plain", data=b"a" * MAX_BODY_CHARS)])
    assert (len(whole.text), whole.truncated) == (MAX_BODY_CHARS, False)


def test_only_the_beginning_of_a_very_long_part_is_looked_at() -> None:
    page = b"<p>" + b"word " * (MAX_TEXT_BYTES // 5 + 100) + b"</p><p>THE END</p>"
    content = compose([Leaf("text/html", data=page)])
    assert content.truncated is True
    assert "THE END" not in content.text
    # Also when what lies beyond would have fitted into what is handed on: a page whose
    # first megabyte is not text.
    padded = b"<p>Start.</p><style>" + b"x" * MAX_TEXT_BYTES + b"</style><p>THE END</p>"
    short = compose([Leaf("text/html", data=padded)])
    assert (short.text, short.truncated) == ("Start.", True)


def test_text_the_provider_did_not_hand_over_is_said_to_be_missing() -> None:
    content = compose([Leaf("text/plain", data=None), Leaf("text/html", data=b"<p>Shown.</p>")])
    assert (content.text, content.source, content.partial) == ("Shown.", BodySource.HTML, False)
    nothing = compose([Leaf("text/plain", data=None)])
    assert (nothing.text, nothing.source, nothing.partial) == ("", BodySource.NONE, True)


def test_a_message_cut_off_in_its_text_says_the_text_is_cut() -> None:
    raw = written("word " * 400).as_bytes()
    content = compose(leaves_of_raw(raw[:900], cut_short=True), cut_short=True)
    assert content.text.startswith("word word")
    assert (content.truncated, content.partial) == (True, True)


def test_a_message_cut_off_after_its_text_has_its_whole_text() -> None:
    message = written("The whole text.")
    message.add_attachment(b"x" * 5000, maintype="application", subtype="pdf", filename="a.pdf")
    raw = message.as_bytes()
    beginning = raw[: raw.index(b"a.pdf") + 200]
    content = compose(leaves_of_raw(beginning, cut_short=True), cut_short=True)
    assert (content.text, content.truncated, content.partial) == ("The whole text.", False, True)
    # The file is named. How big it is was not seen.
    assert [(f.name, f.size_bytes) for f in content.attachments] == [("a.pdf", None)]
    whole = compose(leaves_of_raw(raw))
    assert [(f.name, f.size_bytes) for f in whole.attachments] == [("a.pdf", 5000)]


def test_a_cut_inside_the_header_of_a_part_leaves_no_piece_of_header_as_text() -> None:
    message = written("The whole text.", html="<p>The whole text.</p>")
    raw = message.as_bytes()
    # The end falls in the middle of the second part's own header.
    beginning = raw[: raw.index(b"Type: text/html")]
    assert beginning.endswith(b"Content-")
    leaves = leaves_of_raw(beginning, cut_short=True)
    assert [leaf.content_type for leaf in leaves] == ["text/plain"]
    assert compose(leaves, cut_short=True).text == "The whole text."
    # Read as a whole message, the same bytes do give that piece.
    assert len(leaves_of_raw(beginning)) == 2


# Messages made to be hard to read


def test_parts_nested_deeper_than_anyone_writes_them_are_not_followed() -> None:
    def nested(depth: int) -> bytes:
        if depth == 0:
            return b"Content-Type: text/plain\r\n\r\ndeep text\r\n"
        mark = f"b{depth}".encode()
        return (
            b'Content-Type: multipart/mixed; boundary="' + mark + b'"\r\n\r\n--' + mark + b"\r\n"
            + nested(depth - 1) + b"\r\n--" + mark + b"--\r\n"
        )  # fmt: skip

    assert compose(leaves_of_raw(nested(MAX_DEPTH))).text == "deep text"
    assert leaves_of_raw(nested(MAX_DEPTH + 5)) == []


def test_a_message_with_too_many_parts_is_read_up_to_a_number() -> None:
    message = EmailMessage()
    message.set_content("The text.")
    for number in range(MAX_PARTS + 50):
        message.add_attachment(b"x", maintype="image", subtype="png", filename=f"{number}.png")
    leaves = leaves_of_raw(message.as_bytes())
    assert len(leaves) == MAX_PARTS
    assert compose(leaves).text == "The text."


def test_broken_messages_are_read_as_far_as_they_go() -> None:
    for raw in (
        b"",
        b"no header at all",
        b"Content-Type: multipart/mixed\r\n\r\nno boundary named",
        b'Content-Type: multipart/mixed; boundary="x"\r\n\r\n--x\r\n',
        b"Content-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n\r\n!!!not base64!!!",
        b"Content-Type: text/plain; charset=\xff\xfe\r\n\r\ntext",
        b'Content-Disposition: attachment; filename="=?x-made-up?B?AAAA?="\r\n\r\ndata',
    ):
        content = compose(leaves_of_raw(raw))
        assert isinstance(content.text, str)
