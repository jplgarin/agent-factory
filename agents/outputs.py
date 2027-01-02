"""Output models shared by agents. A spec names one as `agents.outputs:<Class>`."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from core.facts.models import Proposal
from core.facts.models import Verdict as SourceVerdict
from core.jobs.reading import Reading
from core.mail.drafting import DraftedReply
from core.mail.triage import Verdict
from core.messaging.reading import Asked
from core.news.models import Grouping
from core.trainer.reading import DayForm, ProfileForm

Line = Annotated[str, StringConstraints(min_length=1, max_length=1000)]


class Report(BaseModel):
    """What an orchestrator answers the owner with."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, max_length=4000)
    # What was done, one item per step or per delegated task.
    details: tuple[Line, ...] = Field(default=(), max_length=30)
    # What the owner still has to decide or provide.
    open_questions: tuple[Line, ...] = Field(default=(), max_length=10)


class Triage(Verdict):
    """What the email agent answers about the one message it was given (SPEC 5.2). Code
    reads it and decides what it is taken for (`core.mail.triage.settle`)."""


class Reply(DraftedReply):
    """What the email writer answers about the one message it was given (SPEC 5.2): the
    text of a reply. Code decides who it goes to, and only the owner sends it."""


class JobReading(Reading):
    """What the job reader answers about the one message it was given (SPEC 5.4). Code
    links it to an application and works out how that application stands."""


class FactProposal(Proposal):
    """What the fact writer answers: a few facts, each a claim and its details. Code has
    them looked up, and tells only the sentences that three independent sources state
    (docs/FACTS.md)."""


class FactCheck(SourceVerdict):
    """What the fact checker answers: which of the numbered sources state each sentence of
    a fact. Numbers and no text. Code counts them and decides."""


class NewsGrouping(Grouping):
    """What the news grouper answers: which of the numbered headlines report the same
    event, and which matter most. Numbers and no text. Code decides what is told (docs/NEWS.md)."""


class MessageRead(Asked):
    """What the message reader answers: whether a sentence of the owner's tells of a sign of
    alarm, and the one thing of a short list that it asks for, or none. A yes or no, one
    word, and no text. Code looks the word up in its own list and does the rest
    (docs/CONVERSATION.md)."""


class TrainerProfileReading(ProfileForm):
    """What the reader of who the owner is and how he trains answers: what one sentence
    of his states about that, as numbers, dates and fixed words. No text. Code checks
    every number, decides what is kept and what waits for his yes, and writes
    (docs/TRAINER.md)."""


class TrainerDayReading(DayForm):
    """What the reader of the owner's day answers: what one sentence of his asks to be
    shown, and the measures and the sets it states, as numbers and fixed words. No text.
    Code checks every number and writes (docs/TRAINER.md)."""
