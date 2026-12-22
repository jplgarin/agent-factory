"""What the gateway, the workflow and the activities send each other to make a fact
(docs/FACTS.md). Plain data, stored in a workflow's history. The passages of a search are
in here, which are short quotes of public pages; nothing of the owner's is."""

from datetime import date
from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from apps.worker.messaging_messages import BriefSent
from core.domain.space import Space
from core.facts.models import (
    MAX_CLAIM_CHARS,
    MAX_PASSAGES,
    MAX_STATEMENTS,
    MAX_TOPIC_CHARS,
    Judged,
    Passage,
    Source,
    Statement,
)

FACT_WORKFLOW = "FactTold"
FACTS_LIST_WORKFLOW = "FactsListed"
FACT_BEGIN = "af.fact_begin"
FACT_LOOK_UP = "af.fact_look_up"
FACT_FINISH = "af.fact_finish"
FACTS_LIST = "af.facts_list"

# The agents, by the names of their folders in `agents/`.
WRITER_AGENT = "fact_writer"
CHECKER_AGENT = "fact_checker"
# The search is no agent: code makes the one call. It has a name of its own so that its
# price is on the bill and the owner's pause switch reaches it.
SEARCH_AGENT = "fact_search"
# Who the tasks are asked by, in the task and in the audit log.
FACTS_ACTOR = "facts"
MAX_LISTED = 30
# How many facts a day the owner may ask for by hand.
MAX_EXTRA_A_DAY = 5
# How many facts a space looks up in a day, whatever asks for them. A cap in code, for
# the day something goes wrong.
MAX_LOOKED_UP_A_DAY = 20
# The spaces that have this. It is the owner's own, and not the company's.
FACT_SPACES = frozenset({Space.PERSONAL})


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class MakeFact(_Message):
    space: Space
    # Which of the day's times this is. None for one the owner asked for by hand.
    slot: int | None = Field(default=None, ge=0, le=49)


class Start(StrEnum):
    OK = "ok"
    # The owner has not switched it on, or its file cannot be read.
    OFF = "off"
    # The worker was given no key to a model.
    NO_MODEL = "no_model"
    # This time of this day was begun already.
    TAKEN = "taken"
    # As many were asked for by hand today as a day allows.
    DAY_LIMIT = "day_limit"


class FactBegun(_Message):
    start: Start
    fact_id: UUID | None = None
    day: date | None = None
    slot: int = 0
    topic: str = Field(default="", max_length=MAX_TOPIC_CHARS)
    shadow: bool = True
    # What was told or turned down before.
    past: tuple[str, ...] = ()


class LookUp(_Message):
    space: Space
    # The search is a run of its own, and this is its task.
    task_id: UUID
    statements: tuple[Statement, ...] = Field(min_length=1, max_length=MAX_STATEMENTS)


class LookedUp(_Message):
    passages: tuple[Passage, ...] = Field(default=(), max_length=MAX_PASSAGES)
    # Why there is nothing, as a fixed word. None if the search was carried out.
    problem: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$", max_length=60)
    # Whether the same search may go through in a moment.
    worth_another_try: bool = False


class TurnedDown(_Message):
    claim: str = Field(max_length=MAX_CLAIM_CHARS)
    why: str = Field(max_length=60)
    # Every site that was found to say something, with its words: a claim is dropped far
    # more often than told, and this is what shows whether it was dropped rightly.
    found: tuple[Source, ...] = ()
    # The sites counted as stating it, one for each origin, and those that say otherwise.
    stated_by: tuple[str, ...] = ()
    against: tuple[str, ...] = ()


class FinishFact(_Message):
    space: Space
    fact_id: UUID
    claim: str | None = Field(default=None, max_length=MAX_CLAIM_CHARS)
    # Why nothing is told. Set if and only if there is no claim.
    reason: str | None = Field(default=None, max_length=60)
    # Every sentence of the fact that is told, the claim first, and what came of each. One
    # that could not be checked is kept here and is not in the message.
    statements: tuple[Judged, ...] = ()
    # Every site that was found, with its words.
    sources: tuple[Source, ...] = ()
    rejected: tuple[TurnedDown, ...] = ()


class FactMade(_Message):
    """How the making of one fact ended."""

    start: Start
    claim: str | None = None
    reason: str | None = None
    # How saying it went. None if there was nothing to say.
    said: BriefSent | None = None


class ListFacts(_Message):
    space: Space
    limit: int = Field(default=10, ge=1, le=MAX_LISTED)


class FactLine(_Message):
    day: date
    slot: int
    topic: str
    # `checked`, `nothing`, or None for one whose making was cut off or is under way.
    outcome: str | None = None
    reason: str | None = None
    claim: str | None = None
    statements: tuple[Judged, ...] = ()
    sources: tuple[Source, ...] = ()
    rejected: tuple[TurnedDown, ...] = ()
    created_at: AwareDatetime


class FactsListed(_Message):
    space: Space
    configured: bool
    shadow: bool
    # The hours of the day, as the file has them now.
    at: tuple[str, ...] = ()
    lines: tuple[FactLine, ...] = Field(default=(), max_length=MAX_LISTED)
