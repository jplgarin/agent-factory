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
    "coursehero.com",
    "facebook.com",
    "fandom.com",
    "goodreads.com",
    "imdb.com",
    "instagram.com",
    "linkedin.com",
    "medium.com",
    "pinterest.com",
    "quora.com",
    "reddit.com",
    "scribd.com",
    "slideshare.net",
    "stackexchange.com",
    "studocu.com",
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

# The sites that answer for what they write: universities, public bodies and museums by
# the kind of their address, and encyclopedias, learned societies and newspapers of record
# by name. Two things go by this list. They are read before the others when a search
# brings more pages than are read. And a sentence is told only if one of the three that
# state it is among them (core/facts/checking.py). A site named here still counts for one.
_FIRST_KINDS = frozenset({"ac", "edu", "gov", "int", "mil", "museum"})
_FIRST = frozenset(
    {
        "abc.net.au",
        "apnews.com",
        "bbc.co.uk",
        "bbc.com",
        "bfi.org.uk",
        "britannica.com",
        "britishmuseum.org",
        "cbc.ca",
        "economist.com",
        "elpais.com",
        "ft.com",
        "guggenheim.org",
        "history.com",
        "ieee.org",
        "jstor.org",
        "lemonde.fr",
        "louvre.fr",
        "metmuseum.org",
        "moma.org",
        "nationalgallery.org.uk",
        "nationalgeographic.com",
        "nature.com",
        "newscientist.com",
        "newyorker.com",
        "nobelprize.org",
        "npr.org",
        "nytimes.com",
        "oxfordreference.com",
        "pbs.org",
        "quantamagazine.org",
        "reuters.com",
        "rijksmuseum.nl",
        "royalsociety.org",
        "science.org",
        "sciencenews.org",
        "scientificamerican.com",
        "smithsonianmag.com",
        "tate.org.uk",
        "theatlantic.com",
        "theguardian.com",
        "time.com",
        "unesco.org",
        "washingtonpost.com",
        # Anybody can write there, and what stays is watched and has to name where it is
        # from. For what is told here, which is old and well documented, it holds up.
        "wikipedia.org",
        "worldhistory.org",
    }
)
# How many pages are read about one fact, and the longest address that can be.
MAX_PAGES = 10
_MAX_READ_URL = 250

# Two texts are the same text when this much of the shorter one's runs of words is in the
# other. A quote is short and cut anywhere, so half is already a copy.
_RUN = 5
_SAME = 0.5
_WORD = re.compile(r"\w+")
# What makes a number an estimate, and how far from it another may be and still be it.
_ABOUT = re.compile(
    r"\b(?:about|almost|approximately|around|at least|close to|more than|nearly|over|roughly"
    r"|some)\s+[$£€]?$",
    re.IGNORECASE,
)
_CLOSE = 0.06
# Written without a separator, this is a year, and a year is never close enough.
_YEAR = re.compile(r"[12]\d{3}")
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


def pages_to_read(urls: Sequence[str]) -> tuple[str, ...]:
    """Which of the pages a search brought are read: one of each site that counts, those
    that answer for what they write first, and otherwise in the order of the search."""
    chosen: dict[str, str] = {}
    for url in urls:
        site = site_of(url)
        if site is None or site in _NOT_SOURCES or len(url) > _MAX_READ_URL:
            continue
        # A document that is not a web page comes back as a file, and no text is in it.
        if not url.isascii() or urlsplit(url).path.lower().endswith(".pdf"):
            continue
        chosen.setdefault("wikipedia.org" if site in _WIKIPEDIA else site, url)
    first = [url for site, url in chosen.items() if answers_for_it(site)]
    rest = [url for site, url in chosen.items() if not answers_for_it(site)]
    return tuple([*first, *rest][:MAX_PAGES])


def answers_for_it(site: str) -> bool:
    """Whether a site is one that answers for what it writes."""
    return site in _FIRST or not _FIRST_KINDS.isdisjoint(site.split(".")[1:])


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


def _written_one_way(number: str) -> str:
    whole = re.sub(r"[.,\u00a0\u202f ](?=\d{3}(?!\d))", "", number)
    return whole.replace(",", ".")


def numbers_in(text: str) -> frozenset[str]:
    """The numbers a text states in digits, written one way: `20,000` and `20 000` are
    `20000`, and `1.50` keeps its decimals."""
    return frozenset(_written_one_way(match) for match in _NUMBER.findall(text))


def _close(one: str, other: str) -> bool:
    try:
        mine, theirs = float(one), float(other)
    except ValueError:
        return False
    return abs(mine - theirs) <= _CLOSE * mine


def numbers_not_in(claim: str, text: str) -> int:
    """How many of a claim's numbers a text does not hold. A number the claim itself calls
    an estimate is held by one close to it: "about 1,700" is stated by "1,746"."""
    there = numbers_in(text)
    missing = 0
    for match in _NUMBER.finditer(claim):
        number = _written_one_way(match.group())
        about = _ABOUT.search(claim[: match.start()]) and not _YEAR.fullmatch(match.group())
        if number not in there and not (about and any(_close(number, one) for one in there)):
            missing += 1
    return missing


def states_the_numbers(claim: str, source: Source) -> bool:
    """Whether the source's own words hold every number of the claim.

    A date or a quantity is where a model is wrong most often and most quietly, and it is
    the one part of a claim code can compare by itself. A source that speaks of the same
    thing and gives no figure is not a source for the figure.
    """
    return numbers_not_in(claim, " \n ".join(source.quotes)) == 0
