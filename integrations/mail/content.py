"""The text of a message, out of its parts (SPEC 5.1, `mail.get_message`).

A message is a tree of parts: its text as plain text, the same text as HTML, files. This
module picks the text a person would read and names the files without reading them. Each
provider's adapter turns what it has into `Leaf` values and `compose` does the rest, so a
message reads the same whichever provider it came from.

Everything that comes out of here was written by someone else. It is data (SPEC 2.5).
Parsing can take a noticeable time for a long message, so callers run it in a thread.
"""

import email
import re
from collections.abc import Sequence
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.message import Message
from html.parser import HTMLParser
from urllib.parse import urlsplit

from core.mail.models import (
    MAX_ATTACHMENTS,
    MAX_BODY_CHARS,
    MAX_CONTENT_TYPE_CHARS,
    MAX_FILENAME_CHARS,
    Attachment,
    BodySource,
    MessageContent,
)
from core.untrusted import strip_unseen
from integrations.mail.text import cut

# How much of one text part is looked at. A longer one is cut, and the result says so.
MAX_TEXT_BYTES = 1_000_000
# A message with more parts than this, or nested deeper, is not followed any further.
MAX_PARTS = 200
MAX_DEPTH = 20
MAX_HOST_CHARS = 100
PLAIN, HTML = "text/plain", "text/html"
ATTACHED_MESSAGE = "message/rfc822"


@dataclass(frozen=True)
class Leaf:
    """One part of a message that is not made of other parts."""

    content_type: str
    # The part's bytes with its transfer encoding undone. None where they are not at hand:
    # a file's are never fetched.
    data: bytes | None = None
    charset: str | None = None
    filename: str | None = None
    size: int = 0
    # A file that came with the message, as opposed to text to show.
    attached: bool = False


def is_attached(content_type: str, disposition: str | None, filename: str | None) -> bool:
    """Whether a part is a file that came with the message. A picture shown inside the text,
    such as a logo in a signature, is not one."""
    if disposition == "attachment" or content_type == ATTACHED_MESSAGE:
        return True
    if not filename:
        return False
    return not (disposition == "inline" and content_type.startswith("image/"))


# Characters a terminal or a database trips over. Line breaks and tabs stay.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
LINE_SEPARATOR, PARAGRAPH_SEPARATOR = chr(0x2028), chr(0x2029)
_TRAILING = re.compile(r"[ \t]+\n")
_BLANK_LINES = re.compile(r"\n{3,}")
_WHITESPACE = re.compile(r"\s+")
_SPACES = re.compile(r"[ \t\xa0]+")


def tidy(text: str) -> str:
    """Text out of a message, without the characters that are not text, and without runs
    of empty lines."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # The two separators a mail program shows as the end of a line are one.
    text = text.replace(LINE_SEPARATOR, "\n").replace(PARAGRAPH_SEPARATOR, "\n")
    # What nobody sees and a model still reads goes (core.untrusted).
    text = strip_unseen(_CONTROL.sub("", text))
    text = _TRAILING.sub("\n", text + "\n")
    return _BLANK_LINES.sub("\n\n", text).strip()


def _decode(data: bytes, charset: str | None) -> str:
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except LookupError:
        # A character set Python does not know, or a name the sender made up.
        return data.decode("utf-8", errors="replace")


# Elements whose content is not text of the message.
_NOT_SHOWN = frozenset({"script", "style", "title", "noscript", "template", "svg", "math"})
# Elements that begin on a new line.
_BLOCKS = frozenset(
    {
        "address", "article", "aside", "blockquote", "center", "dd", "div", "dl", "dt",
        "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5",
        "h6", "header", "hr", "main", "nav", "ol", "p", "pre", "section", "table", "tr", "ul",
    }
)  # fmt: skip


# Elements that have no end, so nothing is ever inside one.
_VOID = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr",
    }
)  # fmt: skip
# A style that takes an element off the page while its text stays in the document: not
# laid out, not painted, of no size, or moved far outside. A sender who writes one wants
# a person not to see what a program reading the document still does. A colour that
# matches the background does the same and is not recognised here: telling it would
# need the whole style of the page.
_PROPERTY = r"(?<![\w-])"
_END = r"\s*(?:!important\s*)?(?:;|$)"
_ZERO = r"0+(?:\.0+)?(?:px|pt|em|rem|ex|%)?"
_HIDDEN_STYLE = re.compile(
    rf"{_PROPERTY}display\s*:\s*none"
    rf"|{_PROPERTY}visibility\s*:\s*(?:hidden|collapse)"
    rf"|{_PROPERTY}opacity\s*:\s*0(?:\.0+)?{_END}"
    rf"|{_PROPERTY}font-size\s*:\s*(?:{_ZERO}|[0-2](?:\.\d+)?(?:px|pt)){_END}"
    rf"|{_PROPERTY}(?:max-)?(?:height|width)\s*:\s*{_ZERO}{_END}"
    rf"|{_PROPERTY}mso-hide\s*:\s*all"
    rf"|{_PROPERTY}color\s*:\s*transparent"
    rf"|{_PROPERTY}(?:left|top|text-indent|margin-left|margin-top)\s*:\s*-\d{{3,}}",
    re.IGNORECASE,
)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_STYLE_SHEET = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.IGNORECASE | re.DOTALL)
_NAMED = re.compile(r"([.#])(-?[_a-zA-Z][\w-]*)")
MAX_STYLE_CHARS = 200_000


def hides(style: str | None) -> bool:
    """Whether a style takes its element out of what a person sees."""
    return bool(style) and _HIDDEN_STYLE.search(_CSS_COMMENT.sub("", style or "")) is not None


def hidden_names(document: str) -> tuple[frozenset[str], frozenset[str]]:
    """The classes and the ids a document's own style sheets hide. Only rules that hold
    always count: one inside `@media` hides on some screens and shows on others."""
    classes: set[str] = set()
    ids: set[str] = set()
    for sheet in _STYLE_SHEET.findall(document):
        css = _CSS_COMMENT.sub("", sheet[:MAX_STYLE_CHARS])
        # Only what stands at the top of a sheet is read as a rule. A rule inside another,
        # as inside `@media`, is part of that one's body, and its selector is never
        # looked at: what it hides, it hides on some screens only.
        depth, start, selector = 0, 0, ""
        for at, char in enumerate(css):
            if char == "{":
                if depth == 0:
                    selector = css[start:at].strip()
                depth += 1
                if depth == 1:
                    start = at + 1
            elif char == "}":
                depth = max(0, depth - 1)
                if depth == 0:
                    # A rule that begins with `@` names a condition, not an element.
                    if not selector.startswith("@") and hides(css[start:at]):
                        for kind, name in _NAMED.findall(selector):
                            (classes if kind == "." else ids).add(name)
                    start = at + 1
    return frozenset(classes), frozenset(ids)


def _host(href: str | None) -> str | None:
    """The host a link leads to, for a link that names one. An address to write to, or a
    place on the same page, names none."""
    try:
        hostname = urlsplit((href or "").strip()).hostname
    except ValueError:
        return None
    return hostname.lower()[:MAX_HOST_CHARS] if hostname else None


class _Reader(HTMLParser):
    """Collects the text of an HTML document the way a person would read it."""

    def __init__(
        self,
        hidden_classes: frozenset[str] = frozenset(),
        hidden_ids: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.pieces: list[str] = []
        self._not_shown = 0
        # The elements that are open inside one a person does not see, that one first.
        self._hidden: list[str] = []
        self._hidden_classes = hidden_classes
        self._hidden_ids = hidden_ids
        self._preformatted = 0
        # For each link that is open: where it leads and where its text begins.
        self._links: list[tuple[str | None, int]] = []

    def _is_hidden(self, attrs: list[tuple[str, str | None]]) -> bool:
        given = dict(attrs)
        if "hidden" in given or hides(given.get("style")):
            return True
        if given.get("id") in self._hidden_ids:
            return True
        return not self._hidden_classes.isdisjoint((given.get("class") or "").split())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden:
            if tag not in _VOID:
                self._hidden.append(tag)
            return
        if tag not in _VOID and self._is_hidden(attrs):
            # Nothing inside it is text of the message, down to where it ends.
            self._hidden.append(tag)
            return
        if tag == "body":
            # Whatever the head left open ends here, as it does in a browser.
            self._not_shown = 0
        if tag in _NOT_SHOWN:
            self._not_shown += 1
        if self._not_shown:
            return
        if tag == "br":
            self.pieces.append("\n")
        elif tag == "li":
            self.pieces.append("\n- ")
        elif tag in ("td", "th"):
            self.pieces.append(" ")
        elif tag in _BLOCKS:
            self.pieces.append("\n")
            self._preformatted += tag == "pre"
        elif tag == "a":
            self._links.append((_host(dict(attrs).get("href")), len(self.pieces)))

    def handle_endtag(self, tag: str) -> None:
        if self._hidden:
            if tag in self._hidden:
                # Whatever was left open inside it ends with it, as in a mail program.
                last = len(self._hidden) - 1 - self._hidden[::-1].index(tag)
                del self._hidden[last:]
            return
        if tag in _NOT_SHOWN:
            self._not_shown = max(0, self._not_shown - 1)
            return
        if self._not_shown:
            return
        if tag == "a" and self._links:
            host, start = self._links.pop()
            shown = "".join(self.pieces[start:]).lower()
            if host is not None and host not in shown:
                # The words of a link say what the sender wants them to say. Where it
                # leads is worth knowing when the words do not.
                self.pieces.append(f" [{host}]")
        elif tag in _BLOCKS:
            self.pieces.append("\n")
            if tag == "pre":
                self._preformatted = max(0, self._preformatted - 1)

    def handle_data(self, data: str) -> None:
        if self._not_shown or self._hidden:
            return
        self.pieces.append(data if self._preformatted else _WHITESPACE.sub(" ", data))


def html_to_text(document: str) -> str:
    """The text of an HTML message: what is shown, one block per line. Scripts and styles
    are left out, and so is what the document hides from a person: an element marked
    `hidden`, or styled off the page by itself or by the document's own style sheet. A
    link whose words do not name its host gets the host after it."""
    reader = _Reader(*hidden_names(document))
    reader.feed(document)
    reader.close()
    lines = (_SPACES.sub(" ", line).strip() for line in "".join(reader.pieces).split("\n"))
    return "\n".join(lines)


def _file_name(name: str | None) -> str:
    """A file's name as the sender gave it, on one line."""
    return cut(" ".join(tidy(name or "").split()), MAX_FILENAME_CHARS)


def _text_of(leaves: Sequence[Leaf], *, html: bool) -> tuple[str, bool, bool]:
    """The text of these parts, whether any of it was cut, and whether any was missing."""
    pieces: list[str] = []
    was_cut = missing = False
    for leaf in leaves:
        if leaf.data is None:
            missing = True
            continue
        was_cut = was_cut or len(leaf.data) > MAX_TEXT_BYTES
        text = _decode(leaf.data[:MAX_TEXT_BYTES], leaf.charset)
        text = tidy(html_to_text(text) if html else text)
        if text:
            pieces.append(text)
    return "\n\n".join(pieces), was_cut, missing


def compose(leaves: Sequence[Leaf], *, cut_short: bool = False) -> MessageContent:
    """What a message says, from its parts in the order they come.

    The HTML is taken where the sender wrote one, turned into the text it shows, because
    that is what a mail program shows. A message without HTML is read as its plain text.
    `cut_short` says the parts are only the beginning of the message: the last of them
    may be incomplete, and there may have been more."""
    shown = [leaf for leaf in leaves if not leaf.attached]
    # A mail program shows the HTML of a message that has both, and its reader never sees
    # the plain text. So the HTML is what is read here too: a sender who writes one thing
    # for the person and another for a program reading the plain text gets nowhere.
    source = BodySource.HTML
    chosen = [leaf for leaf in shown if leaf.content_type == HTML]
    text, was_cut, missing = _text_of(chosen, html=True)
    if not text:
        plain = [leaf for leaf in shown if leaf.content_type == PLAIN]
        plain_text, plain_cut, plain_missing = _text_of(plain, html=False)
        if plain_text or not chosen:
            source, chosen = BodySource.PLAIN, plain
            # HTML that could not be read is still something that was not read.
            text, was_cut, missing = plain_text, plain_cut, plain_missing or missing
    if not text:
        source = BodySource.NONE
    if cut_short and chosen and chosen[-1] is leaves[-1]:
        # The message ended in the middle of the text that was chosen.
        was_cut = True
    if len(text) > MAX_BODY_CHARS:
        text, was_cut = text[:MAX_BODY_CHARS], True
    files = [leaf for leaf in leaves if leaf.attached]
    return MessageContent(
        text=cut(text, MAX_BODY_CHARS),
        source=source,
        truncated=was_cut,
        partial=cut_short or missing or len(files) > MAX_ATTACHMENTS,
        attachments=tuple(
            Attachment(
                name=_file_name(leaf.filename),
                content_type=cut(leaf.content_type, MAX_CONTENT_TYPE_CHARS),
                # Of a file the reading stopped in, only the part that was read is known.
                size_bytes=None if cut_short and leaf is leaves[-1] else max(0, leaf.size),
            )
            for leaf in files[:MAX_ATTACHMENTS]
        ),
    )


def _header_text(value: str | None) -> str | None:
    """A header's value with its encoded words read (RFC 2047)."""
    if value is None:
        return None
    try:
        return str(make_header(decode_header(value)))
    except (LookupError, ValueError, UnicodeError):
        return value


def _collect(part: Message, leaves: list[Leaf], untyped: list[Leaf], depth: int) -> None:
    if len(leaves) >= MAX_PARTS or depth > MAX_DEPTH:
        return
    content_type = part.get_content_type()
    filename = _header_text(part.get_filename())
    attached = is_attached(content_type, part.get_content_disposition(), filename)
    if part.is_multipart() and not attached:
        for child in [child for child in part.get_payload() if isinstance(child, Message)]:
            _collect(child, leaves, untyped, depth + 1)
        return
    data: bytes | None = None
    size = 0
    if not part.is_multipart():
        payload = part.get_payload(decode=True)
        data = payload if isinstance(payload, bytes) else b""
        size = len(data)
    leaf = Leaf(
        content_type=content_type,
        # A file's content is not kept, only how long it is.
        data=None if attached else data,
        charset=part.get_content_charset(),
        filename=filename,
        size=size,
        attached=attached,
    )
    leaves.append(leaf)
    if "Content-Type" not in part:
        untyped.append(leaf)


def leaves_of_raw(raw: bytes, *, cut_short: bool = False) -> list[Leaf]:
    """The parts of a message given as it travelled (RFC 5322). What is broken is read as
    far as it goes. With `cut_short`, `raw` is only the beginning of the message."""
    leaves: list[Leaf] = []
    untyped: list[Leaf] = []
    _collect(email.message_from_bytes(raw), leaves, untyped, 0)
    if cut_short and len(leaves) > 1 and untyped and untyped[-1] is leaves[-1]:
        # The cut fell inside the header of a part. What is left of that header would
        # read as a piece of text, and is none.
        leaves.pop()
    return leaves
