"""Something worth knowing, told to the owner a few times a day (docs/FACTS.md).

A model that is asked for a curiosity gives a good one and is sometimes wrong, and it
sounds the same either way. So what it says is only ever a proposal. The rest of this
package is what has to happen to a proposal before the owner reads it.

A fact is a claim and the details that make it worth telling, each a sentence of its own.
Each sentence is checked by itself, so a story can be long without anybody having to find
all of it in one place, and one that cannot be checked is left out of it.

What reaches him are sentences exactly as they were proposed, before anything was read on
the web, and the names of the sites that say the same. Nothing written on a page is ever in
a message: a page can make a sentence pass or fail, and it cannot put a word of its own in.
"""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from core.domain.budget import Budget

# How many sources that do not depend on one another each sentence needs. The owner asked for
# three, and it is a number in the code and not a setting: a tired evening is exactly
# when it would be lowered.
NEEDED_SOURCES = 3
# How many facts are proposed for one telling, and so how many are looked up at most.
MAX_CANDIDATES = 2
# How many sentences may follow the claim.
MAX_DETAILS = 6
MAX_STATEMENTS = 1 + MAX_DETAILS
MIN_CLAIM_CHARS = 30
# What the proposer is asked to keep each sentence to. The search gives quotes of 150
# characters at most, and a source has to state the whole sentence: one much longer than a
# quote is one no source can be seen to state, however true it is.
ASKED_CLAIM_CHARS = 160
# What is taken from it all the same.
MAX_CLAIM_CHARS = 320
MAX_TOPIC_CHARS = 60
MAX_SITE_CHARS = 100
MAX_URL_CHARS = 500
MAX_QUOTE_CHARS = 300
# How many passages of one search are kept.
MAX_PASSAGES = 80
# How many of the claims already told or turned down the proposer is shown.
MAX_PAST = 40

WRITE_BUDGET = Budget(max_steps=3, max_tokens=30_000, max_cost_usd=Decimal("0.05"), timeout_s=180)
CHECK_BUDGET = Budget(max_steps=3, max_tokens=30_000, max_cost_usd=Decimal("0.05"), timeout_s=180)


Statement = Annotated[str, StringConstraints(min_length=1, max_length=MAX_CLAIM_CHARS)]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Candidate(_Model):
    """One fact, in the words the owner would read."""

    # The fact itself. If it cannot be checked, nothing of the rest is told.
    claim: str = Field(min_length=MIN_CLAIM_CHARS, max_length=MAX_CLAIM_CHARS)
    # What makes it worth telling, in the order it is told. Any of them may be left out.
    details: tuple[Statement, ...] = Field(default=(), max_length=MAX_DETAILS)


class Proposal(_Model):
    """What the proposer answers: a few facts, the one it likes best first."""

    candidates: tuple[Candidate, ...] = Field(min_length=1, max_length=MAX_CANDIDATES)


class Passage(_Model):
    """Words a search found on a page. They are copied from the page by the search and
    not by a model, and they are somebody else's words all the same."""

    url: str = Field(max_length=MAX_URL_CHARS)
    quote: str = Field(max_length=MAX_QUOTE_CHARS)


class Source(_Model):
    """One site and what it says about a fact."""

    site: str = Field(max_length=MAX_SITE_CHARS)
    url: str = Field(max_length=MAX_URL_CHARS)
    quotes: tuple[str, ...] = Field(min_length=1)


class StatementVerdict(_Model):
    """Which of the numbered sources state one of the numbered sentences, and which say
    otherwise."""

    statement: int
    supports: tuple[int, ...] = Field(default=(), max_length=MAX_PASSAGES)
    contradicts: tuple[int, ...] = Field(default=(), max_length=MAX_PASSAGES)


class Verdict(_Model):
    """What the checker answers. It names numbers and writes no text, so there is nothing
    in its answer for a page to have put there."""

    statements: tuple[StatementVerdict, ...] = Field(default=(), max_length=2 * MAX_STATEMENTS)


class Judged(_Model):
    """One sentence and what came of checking it."""

    text: str = Field(max_length=MAX_CLAIM_CHARS)
    # Why it may not be told, as a fixed word. None if it may.
    why: str | None = Field(default=None, max_length=60)
    # The sites counted as stating it, one for each origin, and those that say otherwise.
    stated_by: tuple[str, ...] = ()
    against: tuple[str, ...] = ()
