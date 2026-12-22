"""Which sources count, and when two of them are really one.

Three pages that say the same thing are not three sources when all of them copied it from
the same place. A model asked whether sources are independent will say yes, so it is not
asked. Code decides it, by rules that can be read here:

- pages of one site are one source;
- Wikipedia and the many sites that republish it are one source between them;
- sites whose words are the same words are one source, whoever copied from whom;
- a site where anybody writes anything is not a source at all.

What this cannot see is two newsrooms that each wrote up the same mistaken press release
in their own words. It is said in docs/FACTS.md, because the owner reads "checked" and
should know what was checked.
"""

import re
from collections.abc import Sequence
from urllib.parse import urlsplit

from core.facts.models import MAX_SITE_CHARS, Passage, Source

_HOST = re.compile(r"^(?=.{4,100}$)([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$")
# The second level of a country's domain that is a kind of site and not a site: `bbc.co.uk`
# is a site and `co.uk` is not. This is the short form of a very long public list. A
# suffix missing from it makes two sites of that country count as one, which errs towards
# asking for one source more.
_SECOND_LEVELS = frozenset(
    {"ac", "co", "com", "edu", "go", "gob", "gov", "govt", "ne", "net", "or", "org", "sch"}
)

# Wikipedia, its sisters, and sites that republish it.
_WIKIPEDIA = frozenset(
    {
        "alchetron.com",
        "dbpedia.org",
        "en-academic.com",
        "everybodywiki.com",
        "infogalactic.com",
        "justapedia.org",
        "kiddle.co",
        "wiki2.org",
        "wikidata.org",
        "wikimedia.org",
        "wikimili.com",
        "wikipedia.org",
        "wikiwand.com",
        "wikizero.org",
    }
)
# Sites where anybody writes anything, or that only point at other sites.
NOT_SOURCES = (
    "answers.com",
    "blogspot.com",
    "brainly.com",
    "facebook.com",
    "fandom.com",
    "instagram.com",
    "linkedin.com",
    "medium.com",
    "pinterest.com",
    "quora.com",
    "reddit.com",
    "substack.com",
    "threads.net",
    "tiktok.com",
    "tumblr.com",
    "twitter.com",
    "wordpress.com",
    "x.com",
    "youtube.com",
)
_NOT_SOURCES = frozenset(NOT_SOURCES)

# Two texts are the same text when this much of the shorter one's runs of words is in the
# other. A quote is short and cut anywhere, so half is already a copy.
_RUN = 5
_SAME = 0.5
_WORD = re.compile(r"\w+")
# A number as it is written in a sentence, with its thousands and decimals.
_NUMBER = re.compile(r"\d+(?:[.,\u00a0\u202f ]\d{3}(?!\d))*(?:[.,]\d+)?")


def site_of(url: str) -> str | None:
    """The site a page belongs to: `news.bbc.co.uk` is `bbc.co.uk`. None for an address
    that is not a plain web page with a name: a number, a port, a login, another scheme."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or host is None or port is not None:
        return None
    if parts.username is not None:
        return None
    try:
        name = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        return None
    if not _HOST.match(name):
        return None
    labels = name.split(".")
    keep = 3 if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVELS else 2
    if len(labels) < keep:
        return None
    return ".".join(labels[-keep:])[:MAX_SITE_CHARS]


def sources_of(passages: Sequence[Passage]) -> tuple[Source, ...]:
    """What was found, one entry for each site that counts, in the order it was found."""
    urls: dict[str, str] = {}
    quotes: dict[str, list[str]] = {}
    for passage in passages:
        site = site_of(passage.url)
        if site is None or site in _NOT_SOURCES or not passage.quote.strip():
            continue
        urls.setdefault(site, passage.url)
        said = quotes.setdefault(site, [])
        if passage.quote not in said:
            said.append(passage.quote)
    return tuple(
        Source(site=site, url=urls[site], quotes=tuple(said)) for site, said in quotes.items()
    )


def _runs(source: Source) -> frozenset[tuple[str, ...]]:
    found: set[tuple[str, ...]] = set()
    for quote in source.quotes:
        words = _WORD.findall(quote.casefold())
        if len(words) < _RUN:
            found.add(tuple(words))
        found.update(tuple(words[i : i + _RUN]) for i in range(len(words) - _RUN + 1))
    return frozenset(found)


def _one_origin(one: Source, other: Source) -> bool:
    if one.site in _WIKIPEDIA and other.site in _WIKIPEDIA:
        return True
    mine, theirs = _runs(one), _runs(other)
    shorter = min(len(mine), len(theirs))
    return shorter > 0 and len(mine & theirs) / shorter >= _SAME


def independent(sources: Sequence[Source]) -> tuple[Source, ...]:
    """One source for each origin, the first that was found of each.

    Sources are gathered by what they share, and sharing carries over: if A copied B and C
    copied B, the three are one origin even if A and C were cut at different places.
    """
    origins: list[list[Source]] = []
    for source in sources:
        same = [origin for origin in origins if any(_one_origin(source, one) for one in origin)]
        merged = [one for origin in same for one in origin]
        origins = [origin for origin in origins if all(origin is not one for one in same)]
        origins.append([*merged, source])
    order = {source.site: at for at, source in enumerate(sources)}
    firsts = [min(origin, key=lambda one: order[one.site]) for origin in origins]
    return tuple(sorted(firsts, key=lambda one: order[one.site]))


def numbers_in(text: str) -> frozenset[str]:
    """The numbers a text states in digits, written one way: `20,000` and `20 000` are
    `20000`, and `1.50` keeps its decimals."""
    found: set[str] = set()
    for match in _NUMBER.findall(text):
        whole = re.sub(r"[.,\u00a0\u202f ](?=\d{3}(?!\d))", "", match)
        found.add(whole.replace(",", "."))
    return frozenset(found)


def states_the_numbers(claim: str, source: Source) -> bool:
    """Whether the source's own words hold every number of the claim.

    A date or a quantity is where a model is wrong most often and most quietly, and it is
    the one part of a claim code can compare by itself. A source that speaks of the same
    thing and gives no figure is not a source for the figure.
    """
    return numbers_in(claim) <= numbers_in(" \n ".join(source.quotes))
