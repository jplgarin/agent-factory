"""Something worth knowing, told to the owner a few times a day (docs/FACTS.md).

A model that is asked for a curiosity gives a good one and is sometimes wrong, and it
sounds the same either way. So what it says is only ever a proposal. The rest of this
package is what has to happen to a proposal before the owner reads it.

What reaches him is the claim exactly as it was proposed, before anything was read on the
web, and the names of the sites that say the same. Nothing written on a page is ever in a
message: a page can make a claim pass or fail, and it cannot put a word of its own in.
"""

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from core.domain.budget import Budget

# How many sources that do not depend on one another a claim needs. The owner asked for
# three, and it is a number in the code and not a setting: a tired evening is exactly
# when it would be lowered.
NEEDED_SOURCES = 3
# How many claims are proposed for one telling, and so how many are looked up at most.
MAX_CANDIDATES = 3
MIN_CLAIM_CHARS = 30
# What the proposer is asked to keep to. The search gives quotes of 150 characters at
# most, and a source has to state the whole claim: a claim much longer than a quote is one
# no source can be seen to state, however true it is.
ASKED_CLAIM_CHARS = 160
# What is taken from it all the same.
MAX_CLAIM_CHARS = 320
MAX_TOPIC_CHARS = 60
MAX_SITE_CHARS = 100
MAX_URL_CHARS = 500
MAX_QUOTE_CHARS = 300
# How many passages of one search are kept.
MAX_PASSAGES = 60
# How many of the claims already told or turned down the proposer is shown.
MAX_PAST = 40

WRITE_BUDGET = Budget(max_steps=3, max_tokens=30_000, max_cost_usd=Decimal("0.05"), timeout_s=180)
CHECK_BUDGET = Budget(max_steps=3, max_tokens=30_000, max_cost_usd=Decimal("0.05"), timeout_s=180)


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Candidate(_Model):
    """One claim, in the words the owner would read."""

    claim: str = Field(min_length=MIN_CLAIM_CHARS, max_length=MAX_CLAIM_CHARS)


class Proposal(_Model):
    """What the proposer answers: a few claims, the one it likes best first."""

    candidates: tuple[Candidate, ...] = Field(min_length=1, max_length=MAX_CANDIDATES)


class Passage(_Model):
    """Words a search found on a page. They are copied from the page by the search and
    not by a model, and they are somebody else's words all the same."""

    url: str = Field(max_length=MAX_URL_CHARS)
    quote: str = Field(max_length=MAX_QUOTE_CHARS)


class Source(_Model):
    """One site and what it says about a claim."""

    site: str = Field(max_length=MAX_SITE_CHARS)
    url: str = Field(max_length=MAX_URL_CHARS)
    quotes: tuple[str, ...] = Field(min_length=1)


class Verdict(_Model):
    """What the checker answers: which of the numbered sources state the claim, and which
    say otherwise. It names numbers and writes no text, so there is nothing in its answer
    for a page to have put there."""

    supports: tuple[int, ...] = Field(default=(), max_length=MAX_PASSAGES)
    contradicts: tuple[int, ...] = Field(default=(), max_length=MAX_PASSAGES)
