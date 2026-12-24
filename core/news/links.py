"""Where the owner can read a story (docs/NEWS.md).

The system follows no link of a feed. The owner may, and what he is given to tap goes to
the outlet's own site and nowhere else. An address that a feed says is an article and that
lies anywhere else is left out, and the story is told without it: whoever got a line into
a feed would otherwise have a link of his own on the owner's telephone, under the name of
an outlet he trusts.
"""

import re
from collections.abc import Sequence

from core.facts.sources import site_of
from core.messaging.models import NewsLink
from core.news.models import FeedState, Story

# Outlets that publish their feed on one site and their articles on another.
_ARTICLES_AT = {
    "bbci.co.uk": ("bbc.co.uk", "bbc.com"),
    "uecdn.es": ("elmundo.es",),
}
# A plain address: a name in letters and nothing a reader could not see.
_PLAIN = re.compile(r"https://[a-z0-9.-]+/[!-~]*")


def _sites(outlet: str, feeds: Sequence[FeedState]) -> frozenset[str]:
    """The sites of an outlet, by the feeds the owner's own file names for it."""
    of_feeds = {site_of(feed.url) for feed in feeds if feed.outlet == outlet}
    return frozenset(
        site for own in of_feeds if own is not None for site in (own, *_ARTICLES_AT.get(own, ()))
    )


def _link(outlet: str, url: str, feeds: Sequence[FeedState]) -> str | None:
    if _PLAIN.fullmatch(url) is None:
        return None
    return url if site_of(url) in _sites(outlet, feeds) else None


def links_of(story: Story, feeds: Sequence[FeedState]) -> tuple[str | None, tuple[NewsLink, ...]]:
    """Where the headline that is shown can be read, and where each outlet has the story.

    The second is there because some of them are read only by those who pay."""
    shown: str | None = None
    by_outlet: dict[str, str] = {}
    for item in story.items:
        url = _link(item.outlet, item.url, feeds)
        if url is None or item.outlet not in story.outlets:
            continue
        if item.title == story.headline:
            shown = shown or url
            by_outlet[item.outlet] = url
        by_outlet.setdefault(item.outlet, url)
    return shown, tuple(
        NewsLink(outlet=outlet, url=by_outlet[outlet])
        for outlet in story.outlets
        if outlet in by_outlet
    )
