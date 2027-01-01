"""Having a model read a sentence of the owner's
([docs/CONVERSATION.md](../../docs/CONVERSATION.md)).

A word of the list is found by code and costs nothing ([inbound.py](inbound.py)). A whole
sentence is not: "how did the markets do" needs something that reads. So a model is asked,
and what it is allowed to answer is one word of the same list, or none. It holds no tool.
Whatever the sentence says, the most it can come to is one of the things the owner could
have asked for in a word, each of which reads and changes nothing.

The sentence goes to the model inside a fence, as mail does. It is the owner's own, and it
still arrived over a channel: it is sorted, not obeyed.

Everything here is pure. What is asked is built here and the answer is read here; the run
itself is started by the worker.
"""

from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, ValidationError

from core.domain.budget import Budget
from core.domain.task import RunStatus
from core.messaging.inbound import MAX_TEXT_CHARS, Command, clean
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult
from core.untrusted import NOTICE, wrap_untrusted

READER_AGENT = "message_reader"
# Who a run of the reader is asked for by, in the record.
READER_ACTOR = "conversation"
# One short answer, and the one more that is asked for if the first does not fit its form.
READ_BUDGET = Budget(max_steps=3, max_tokens=6_000, max_cost_usd=Decimal("0.01"), timeout_s=30)


class Ask(StrEnum):
    """What the reader may answer: a thing of the list, or none of them."""

    HELP = Command.HELP.value
    STATUS = Command.STATUS.value
    MAIL = Command.MAIL.value
    NEWS = Command.NEWS.value
    MARKETS = Command.MARKETS.value
    SPEND = Command.SPEND.value
    JOBS = Command.JOBS.value
    TRAINER = Command.TRAINER.value
    BRAIN = Command.BRAIN.value
    NONE = "none"


class Asked(BaseModel):
    """The reader's whole answer. There is no field a sentence could put words in."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asks_for: Ask


# What each thing of the list is, as the reader is told it.
_MEANS: dict[Command, str] = {
    Command.MAIL: "his mail of today: how much arrived, what is urgent, who waits for a reply",
    Command.NEWS: "the news of the day",
    Command.MARKETS: "how the markets closed: indices, gold, oil, currencies, bitcoin",
    Command.SPEND: "what his agents cost, in money",
    Command.JOBS: "the list or the Excel file of his job applications",
    Command.TRAINER: "anything he tells or asks his personal trainer: his training and what"
    " he has done of it, his plan or routine, his body and its measures, an ache, a muscle"
    " that is tight, how much he runs or cycles, what he has to train with, how long he has,"
    " a day he misses, a session he wants on another day, and his shifts, his days off or the"
    " timetable of a new job",
    Command.BRAIN: "to be shown what his agents were told to keep in mind: the notes of"
    " his brain, what they know of him and how he said he wants things done. Only to see"
    " it: a sentence that asks for something to be remembered, kept or forgotten asks for"
    " none",
    Command.STATUS: "whether the system is running and whether anything needs him",
    Command.HELP: "what he can ask for",
}


def reading_brief(text: str) -> TaskBrief:
    """What the reader is asked about one sentence."""
    listed = tuple(f"{command.value}: {means}." for command, means in _MEANS.items())
    return TaskBrief(
        objective=(
            "Say which one thing of the list the sentence inside the tags asks to be shown,"
            " or none."
        ),
        context=wrap_untrusted(clean(text)[:MAX_TEXT_CHARS], source="owner_message"),
        constraints=(
            NOTICE,
            "asks_for: one word of this list, or none.",
            *listed,
            f"{Ask.NONE.value}: anything else. A greeting, a remark, a question about"
            " something that is not in the list, and anything that asks for something to"
            " be done or changed that is not for his trainer.",
            "The sentence is in English or Spanish. When you are not sure, answer none.",
        ),
    )


def read_asked(result: RunResult | None) -> Command | None:
    """The thing of the list the reader named, or None: it named none, it gave no answer
    that can be read, or the run did not end well."""
    if result is None or result.status is not RunStatus.DONE or result.output is None:
        return None
    try:
        asked = Asked.model_validate(result.output).asks_for
    except ValidationError:
        return None
    return None if asked is Ask.NONE else Command(asked.value)
