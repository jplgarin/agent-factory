"""Reading a feed from the web, as the rest of the system sees it.

An address goes in and a document comes out, or a fixed word for why none did. No agent
holds this: the worker's own code calls it, with addresses from the owner's file and no
other, and nothing found in a feed is ever asked for."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Fetched:
    body: bytes | None = None
    # Why there is no document, as a fixed word.
    problem: str | None = None


# What another try a moment later often puts right. A page that takes its whole time is not
# given it twice, and an address that says no says it again.
_PASSING = frozenset({"unreachable", "not_xml", "not_a_feed"})


def worth_another_try(problem: str | None) -> bool:
    """Whether a site answered as one does that is having a bad moment: not at all, with a
    page of its own in place of the document, or with an error of its own (http_5xx)."""
    return problem is not None and (problem in _PASSING or problem.startswith("http_5"))


class FeedReader(Protocol):
    async def read(self, url: str) -> Fetched:
        """The document at one of the owner's feed addresses. Never raises."""
        ...
