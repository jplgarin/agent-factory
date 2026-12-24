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

import re
from decimal import Decimal
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from pydantic_core import PydanticCustomError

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
# What the proposer is asked to keep each sentence to, and what is taken from it all the
# same. A source has to state the whole of a sentence in one passage, and the more a
# sentence holds the fewer pages say all of it together. On the first days the proposer
# was asked for 160 characters and held to 320, wrote thirty words with three things in
# them, and seven claims of eight were dropped that were true.
ASKED_WORDS = 18
MAX_WORDS = 24
# How many numbers a sentence may hold. Each has to stand in a source's own words.
MAX_NUMBERS = 2
MAX_CLAIM_CHARS = 320
MAX_TOPIC_CHARS = 60
MAX_SITE_CHARS = 100
MAX_URL_CHARS = 500
MAX_QUOTE_CHARS = 400
# How many passages of one search are kept.
MAX_PASSAGES = 100
# How many of the claims already told or turned down the proposer is shown.
MAX_PAST = 40

# Enough for an answer and for the one more that is asked for when the first does not fit
# its form. At five cents the second had almost nothing left to be written with, so a
# checker that was asked again gave no answer and the claim was dropped for it.
WRITE_BUDGET = Budget(max_steps=3, max_tokens=30_000, max_cost_usd=Decimal("0.12"), timeout_s=180)
CHECK_BUDGET = Budget(max_steps=3, max_tokens=30_000, max_cost_usd=Decimal("0.12"), timeout_s=180)
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


Statement = Annotated[str, StringConstraints(min_length=1, max_length=MAX_CLAIM_CHARS)]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _one_thing(sentence: str) -> str:
    """Hold a proposed sentence to one thing. What it breaks is named in a word the
    proposer is shown, so that it can write the sentence again (core/runtime)."""
    if len(sentence.split()) > MAX_WORDS:
        raise PydanticCustomError(
            "more_than_24_words_say_one_thing_and_move_the_rest_to_another_sentence",
            "a sentence states one thing in few words",
        )
    if len(_NUMBER.findall(sentence)) > MAX_NUMBERS:
        raise PydanticCustomError(
            "more_than_2_numbers_in_one_sentence", "a sentence holds at most two numbers"
        )
    return sentence


# A sentence as the proposer may write it. One that was stored before is not held to this.
Proposed = Annotated[
    str,
    StringConstraints(min_length=1, max_length=MAX_CLAIM_CHARS),
    AfterValidator(_one_thing),
]


class Candidate(_Model):
    """One fact, in the words the owner would read."""

    # The fact itself. If it cannot be checked, nothing of the rest is told.
    claim: Annotated[
        str,
        Field(min_length=MIN_CLAIM_CHARS, max_length=MAX_CLAIM_CHARS),
        AfterValidator(_one_thing),
    ]
    # What makes it worth telling, in the order it is told. Any of them may be left out.
    details: tuple[Proposed, ...] = Field(default=(), max_length=MAX_DETAILS)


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
