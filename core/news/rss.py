"""Reading a feed's document: RSS 2.0, RSS 1.0 and Atom, as far as a headline needs.

The document comes from the web, so it is read defensively. It may be in a few plain
encodings and no other, and one that declares entities is refused before a parser sees it:
an entity is how a small document is made to expand into a very large one, and no feed
needs one. What is taken is text. Nothing in a feed is fetched, followed or run.
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

# The most a feed may list. More than any outlet publishes in a day and a half.
MAX_ENTRIES = 300
_DECLARED = re.compile(rb"""<\?xml[^>]{0,200}?encoding\s*=\s*["']([A-Za-z0-9._-]{1,30})["']""")
_ENCODINGS = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "us-ascii": "ascii",
    "ascii": "ascii",
    "iso-8859-1": "iso-8859-1",
    "latin1": "iso-8859-1",
    "iso-8859-15": "iso-8859-15",
    "windows-1252": "windows-1252",
}
_UTF8_MARK = b"\xef\xbb\xbf"
_ROOTS = frozenset({"rss", "rdf", "feed"})
_TITLE = ("title",)
_SUMMARY = ("description", "summary", "subtitle")
# The names a date goes by, in RSS, in Atom and in the vocabularies journals add to them.
_DATES = ("pubdate", "published", "updated", "date", "publicationdate", "coverdate", "issued")


class NotAFeedError(Exception):
    """The document is not a feed this reads. The message is a fixed word."""


@dataclass(frozen=True, slots=True)
class Entry:
    """One item of a feed, as it is written there. Nothing is cleaned yet."""

    title: str
    summary: str
    link: str
    published: datetime | None


def _text(body: bytes) -> str:
    """The document as text. Only encodings in which `<!ENTITY` reads as itself are
    taken, so that the search for it below cannot be hidden from."""
    if body.startswith(_UTF8_MARK):
        body = body[len(_UTF8_MARK) :]
    if b"\x00" in body[:4096]:
        raise NotAFeedError("encoding")
    declared = _DECLARED.match(body.lstrip())
    name = declared.group(1).decode("ascii").lower() if declared else "utf-8"
    if name not in _ENCODINGS:
        raise NotAFeedError("encoding")
    return body.decode(_ENCODINGS[name], errors="replace")


def _name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1].lower()


def _namespace(element: ET.Element) -> str:
    return element.tag.rpartition("}")[0]


def _children(entry: ET.Element) -> list[ET.Element]:
    """An item's own elements, and then those other vocabularies added to it. Several
    papers write a second title for their pictures or a label for the section, under the
    same name, and the item's own is the headline wherever it stands."""
    own = _namespace(entry)
    return sorted(entry, key=lambda child: _namespace(child) != own)


def _child_text(entry: ET.Element, names: tuple[str, ...]) -> str:
    children = _children(entry)
    for wanted in names:
        for child in children:
            if _name(child) == wanted:
                text = "".join(child.itertext()).strip()
                if text:
                    return text
    return ""


def _link(entry: ET.Element) -> str:
    """RSS writes the address as the element's text and Atom as an attribute."""
    for child in _children(entry):
        if _name(child) != "link":
            continue
        if child.get("rel", "alternate") != "alternate":
            continue
        address = (child.get("href") or child.text or "").strip()
        if address:
            return address
    return ""


def _iso(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _when(text: str) -> datetime | None:
    """A date as RSS writes it or as Atom does. One without a zone is taken for UTC."""
    text = text.strip()
    if not text:
        return None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        # Science breaks its dates over three lines: the day, the hour and the zone.
        when = _iso(text) or _iso("".join(text.split()))
    if when is None:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def parse(body: bytes) -> list[Entry]:
    """The items of a feed, in the order it lists them. Raises `NotAFeedError`."""
    text = _text(body)
    if "<!ENTITY" in text:
        raise NotAFeedError("entities")
    try:
        root = ET.fromstring(text)  # noqa: S314 - entities are refused above
    except ET.ParseError:
        raise NotAFeedError("not_xml") from None
    if _name(root) not in _ROOTS:
        raise NotAFeedError("not_a_feed")
    entries: list[Entry] = []
    for element in root.iter():
        if _name(element) not in ("item", "entry"):
            continue
        entries.append(
            Entry(
                title=_child_text(element, _TITLE),
                summary=_child_text(element, _SUMMARY),
                link=_link(element),
                published=_when(_child_text(element, _DATES)),
            )
        )
        if len(entries) >= MAX_ENTRIES:
            break
    return entries
