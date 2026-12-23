"""From what a feed lists to what may be told: cleaned, new enough, and not told before.

A feed's text is written for a browser. Headlines carry markup and escaped characters,
and the line under them is often a paragraph of HTML. What is kept is one plain line of
each, and a headline that holds an address is not kept at all.
"""

import html
import re
from collections.abc import Collection, Sequence
from datetime import datetime
from itertools import zip_longest
from urllib.parse import urlsplit

from core.facts.checking import unfit
from core.facts.sources import site_of
from core.news.models import (
    CLOCK_SLACK,
    MAX_AGE,
    MAX_ITEMS,
    MAX_SUMMARY_CHARS,
    MAX_TITLE_CHARS,
    MAX_URL_CHARS,
    PER_FEED,
    FeedRef,
    FeedState,
    Item,
)
from core.news.rss import Entry
from core.untrusted import strip_unseen

_TAG = re.compile(r"<[^<>]{0,2000}>")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# What a feed adds under its own text and no reader wants.
_TAIL = re.compile(r"\s*(Continue reading|Read more|Leer m\u00e1s)\b.*$", re.IGNORECASE)
# Where a paragraph of a feed's text ends.
_PARAGRAPH_END = re.compile(
    r"</p\s*>|<br\s*/?>|</div\s*>|</li\s*>|</h[1-6]\s*>|\n\s*\n", re.IGNORECASE
)
# What an outlet files next to its articles and is not one: something to watch or hear.
_NOT_ARTICLES = frozenset({"video", "videos", "av", "audio", "podcast", "podcasts"})
_NOT_ARTICLE_TITLE = re.compile(r"\bpodcasts?\b", re.IGNORECASE)
STALE = "stale"
EMPTY = "empty"
UNDATED = "undated"
LABELS = "labels"
# A feed whose titles are mostly this short gives the name of a section where the headline
# should be: "Politics", "The weather". It takes a few items to tell.
_LABEL_WORDS = 3
_ENOUGH_TO_TELL = 5


def plain(text: str) -> str:
    """One visible line of a feed's text, without its markup."""
    # Markup may be written as markup or escaped once more, so it is taken out twice.
    text = _TAG.sub(" ", html.unescape(_TAG.sub(" ", text)))
    seen = "".join(c if c.isprintable() else " " for c in strip_unseen(text))
    return " ".join(seen.split())


def _headline(text: str) -> str | None:
    title = plain(text)
    if len(title) > MAX_TITLE_CHARS:
        title = title[:MAX_TITLE_CHARS].rsplit(" ", 1)[0]
    # An address in a headline would be a link on the owner's telephone.
    return title if title and unfit(title, ()) is None else None


def _first_paragraph(text: str) -> str:
    """A feed's text often holds the line under the headline and then the article's first
    paragraph, with nothing but markup between them. Only the first is taken."""
    for paragraph in _PARAGRAPH_END.split(html.unescape(text)):
        said = plain(paragraph)
        if said:
            return said
    return ""


def _under(text: str, title: str) -> str:
    """The line under a headline: the first whole sentences of its first paragraph, if
    they add anything."""
    summary = _TAIL.sub("", _first_paragraph(text))
    if not summary or unfit(summary, ()) is not None:
        return ""
    kept = ""
    for sentence in _SENTENCE_END.split(summary):
        if len(kept) + len(sentence) + 1 > MAX_SUMMARY_CHARS:
            break
        kept = f"{kept} {sentence}".strip()
    if not kept:
        kept = summary[: MAX_SUMMARY_CHARS - 3].rsplit(" ", 1)[0] + "..."
    said, head = kept.casefold().rstrip("."), title.casefold().rstrip(".")
    return "" if said == head or head.startswith(said) else kept


def _address(link: str) -> str:
    plain_page = link.startswith("https://") and site_of(link) is not None
    return link if plain_page and len(link) <= MAX_URL_CHARS else ""


def _is_article(entry: Entry) -> bool:
    if _NOT_ARTICLE_TITLE.search(entry.title):
        return False
    return _NOT_ARTICLES.isdisjoint(urlsplit(entry.link).path.lower().split("/"))


def _are_labels(items: Sequence[Item]) -> bool:
    short = sum(len(item.title.split()) <= _LABEL_WORDS for item in items)
    return len(items) >= _ENOUGH_TO_TELL and short * 2 > len(items)


def items_of(
    feed: FeedRef, entries: Sequence[Entry], now: datetime
) -> tuple[tuple[Item, ...], FeedState]:
    """The items of one feed that are news, the first it lists, and how the feed stands.

    An item with no date is not news: there is no telling a feed that stopped two years
    ago from one that is alive, and feeds do stop without saying so."""
    dated = [entry for entry in entries if entry.published is not None]
    newest = max((entry.published for entry in dated if entry.published), default=None)
    items: list[Item] = []
    for entry in dated:
        when = entry.published
        if when is None or not now - MAX_AGE <= when <= now + CLOCK_SLACK:
            continue
        if not _is_article(entry):
            continue
        title = _headline(entry.title)
        if title is None:
            continue
        items.append(
            Item(
                outlet=feed.outlet,
                section=feed.section,
                title=title,
                summary=_under(entry.summary, title),
                url=_address(entry.link),
                published=when,
                place=len(items),
            )
        )
    problem = None
    if not items:
        problem = STALE if dated else (UNDATED if entries else EMPTY)
    elif _are_labels(items):
        # Nobody could tell what these are about, the owner or the grouper.
        items, problem = [], LABELS
    state = FeedState(
        outlet=feed.outlet,
        section=feed.section,
        url=feed.url,
        problem=problem,
        listed=len(entries),
        fresh=len(items),
        newest=newest,
    )
    return tuple(items[:PER_FEED]), state


def gathered(per_feed: Sequence[Sequence[Item]], told: Collection[str]) -> tuple[Item, ...]:
    """The items of all feeds that were not told before, each once, taken in turn from
    each feed so that no outlet fills the list by itself."""
    seen: set[str] = set(told)
    kept: list[Item] = []
    for turn in zip_longest(*per_feed):
        for item in turn:
            if item is None or item.key in seen:
                continue
            seen.add(item.key)
            kept.append(item)
    return tuple(kept[:MAX_ITEMS])
