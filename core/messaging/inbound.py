"""What reaches the channel from the other end, and what is made of it
([docs/CONVERSATION.md](../../docs/CONVERSATION.md)).

A bot can be written to by anybody who finds its name. So a message that arrives is a
stranger's until code has decided otherwise, and one thing decides it: it came from the
owner's own account, in his private chat with the bot. Whatever fails that is dropped,
with no answer and no trace of what it said.

What the owner writes is then read by code and by nothing else. It is one of a short list
of things to ask for, found by its words alone, in English or in Spanish. No model reads
it, so nothing can be asked for that is not in the list, and no sentence can talk the
system into anything.

Everything here is pure: what arrived and the time go in, and what to make of it comes
out. The order of the rules is fixed and is the same every time.
"""

import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.trainer.intent import WORDS as TRAINER_WORDS
from core.untrusted import strip_unseen

# How much of what the owner wrote is read and kept. Asking for something takes a word.
MAX_TEXT_CHARS = 500
# How long after it was written a message is still acted on. A machine that slept through
# the afternoon does not wake up and carry out what was asked at lunch.
MAX_AGE = timedelta(minutes=15)
# How many of the owner's messages are taken in any 24 hours. A cap in code and not a
# setting: it is there for the day something is wrong, and a setting would be wrong on
# that day too. It is also how many answers a day can have, since each message has one.
MAX_A_DAY = 100


class Incoming(BaseModel):
    """One thing that reached the bot, as the adapter read it.

    Everything about who sent it defaults to the answer that makes it a stranger's: what
    could not be read is not the owner's.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The provider's own number for it, rising. It is what a message is known by, so that
    # one that is delivered twice is acted on once.
    update_id: int = Field(ge=0)
    chat_id: str = Field(default="", max_length=40)
    sender_id: str = Field(default="", max_length=40)
    # A chat between the bot and one person, and not a group or a channel.
    private: bool = False
    from_a_bot: bool = True
    sent_at: AwareDatetime | None = None
    # The words, if what arrived is words and nothing else, cut to what is read.
    text: str | None = Field(default=None, max_length=MAX_TEXT_CHARS)
    too_long: bool = False
    # It carries somebody else's words: it was forwarded, or written through another bot.
    not_his_words: bool = False


class Command(StrEnum):
    """What the owner can ask for. Each one reads and changes nothing."""

    HELP = "help"
    STATUS = "status"
    MAIL = "mail"
    NEWS = "news"
    MARKETS = "markets"
    SPEND = "spend"
    # The report of his job applications, as a file.
    JOBS = "jobs"
    # Not a thing that is shown: what he tells his trainer is the trainer's to deal with,
    # and it is the one thing here that can write (docs/TRAINER.md).
    TRAINER = "trainer"
    # What he told his agents to keep in mind, as he typed it (docs/BRAIN.md).
    BRAIN = "brain"


class Handled(StrEnum):
    """What became of a message of the owner's."""

    ANSWERED = "answered"
    NOT_UNDERSTOOD = "not_understood"
    # It was written too long ago to be acted on now.
    TOO_OLD = "too_old"
    # A picture, a voice note, a file: not words.
    NOT_WORDS = "not_words"
    NOT_HIS_WORDS = "not_his_words"
    TOO_LONG = "too_long"
    # As many messages were taken today as a day allows.
    LIMIT = "limit"
    # It was understood and the answer could not be built.
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Verdict:
    outcome: Handled
    command: Command | None = None
    # A model saw a sign of alarm in it (core/trainer/safety.py).
    alarm: bool = False


# The words each thing is asked for by, after `plain`. A whole message must be one of
# these: nothing is looked for inside a sentence.
_WORDS: dict[str, Command] = {
    "help": Command.HELP,
    "start": Command.HELP,
    "commands": Command.HELP,
    "ayuda": Command.HELP,
    "comandos": Command.HELP,
    "status": Command.STATUS,
    "estado": Command.STATUS,
    "mail": Command.MAIL,
    "email": Command.MAIL,
    "inbox": Command.MAIL,
    "correo": Command.MAIL,
    "correos": Command.MAIL,
    "news": Command.NEWS,
    "noticias": Command.NEWS,
    "markets": Command.MARKETS,
    "market": Command.MARKETS,
    "mercados": Command.MARKETS,
    "bolsa": Command.MARKETS,
    "spend": Command.SPEND,
    "cost": Command.SPEND,
    "gasto": Command.SPEND,
    "gastos": Command.SPEND,
    "coste": Command.SPEND,
    "jobs": Command.JOBS,
    "applications": Command.JOBS,
    "excel": Command.JOBS,
    "candidaturas": Command.JOBS,
    "trabajos": Command.JOBS,
    **dict.fromkeys(TRAINER_WORDS, Command.TRAINER),
    "brain": Command.BRAIN,
    "cerebro": Command.BRAIN,
}

# What the owner is told he can ask for. The system's own words, the same every time.
HELP_LINES = (
    "What I understand, one word at a time, in English or Spanish:",
    "- mail (correo): your mail today so far",
    "- news (noticias): the last news I told you",
    "- markets (mercados): the last closes I told you",
    "- spend (gasto): what the agents cost",
    "- jobs (candidaturas): the Excel of your job applications, as it stands now",
    "- trainer (entrenador): your personal trainer, in Spanish. It says what it takes",
    "- brain (cerebro): what you told your agents to keep in mind, in your own words",
    "- status (estado): what was said today and what needs you",
    "- help (ayuda): this list",
)

# What is said about a message that is not acted on. None of it repeats what he wrote.
REFUSALS: dict[Handled, str] = {
    Handled.NOT_WORDS: "I only read words for now.",
    Handled.NOT_HIS_WORDS: (
        "I only take what you write yourself. A forwarded message is somebody else's words."
    ),
    Handled.TOO_LONG: "That is longer than I read. One word is enough: help",
    Handled.FAILED: "That did not work. The worker's log says why.",
}
NOT_UNDERSTOOD_LINE = "I did not understand that."
# What is said in place of a file when the owner has not said that files may be sent.
FILES_OFF_LINE = (
    "Sending files is switched off. Put `files: true` in conversation.yaml to have them sent here."
)
JOBS_OFF_LINE = "The job tracker is switched off, so there is no report to send."


def late_line(count: int) -> str:
    """What is said once for the messages that waited too long, however many."""
    if count == 1:
        return "A message of yours reached me too late and was not acted on. Ask again."
    return f"{count} messages of yours reached me too late and were not acted on. Ask again."


def clean(text: str) -> str:
    """What somebody typed, as one line of characters that can be seen."""
    seen = strip_unseen(text)
    return " ".join("".join(c if c.isprintable() else " " for c in seen).split())


def plain(text: str) -> str:
    """A message as it is compared: no case, no accents, no slash, no mark at its end."""
    lowered = unicodedata.normalize("NFKD", clean(text).casefold())
    bare = "".join(c for c in lowered if not unicodedata.combining(c))
    # `/help@name_of_the_bot` is how a command is written in a chat with several bots.
    word = bare.removeprefix("/").partition("@")[0] if bare.startswith("/") else bare
    return word.strip(" .!?\u00a1\u00bf")


def understand(text: str) -> Command | None:
    """What a message asks for, or None if it is not one of the things that can be asked."""
    return _WORDS.get(plain(text))


def is_the_owners(incoming: Incoming, owner: str) -> bool:
    """Whether a message came from the owner's own account, in his chat with the bot.

    `owner` is where the space's messages go, from his own configuration. In a private
    chat that number is the chat's and the sender's at once, and both are asked for.
    """
    return bool(
        owner
        and incoming.private
        and not incoming.from_a_bot
        and incoming.chat_id == owner
        and incoming.sender_id == owner
    )


def judge(incoming: Incoming, *, now: datetime) -> Verdict:
    """What to make of a message of the owner's. Whose it is was decided before.

    The rules are tried in this order and the first that fits is the answer: its age, then
    whose words it holds, then whether it is words at all, then its length, and only then
    what it says.
    """
    if incoming.sent_at is None or now - incoming.sent_at > MAX_AGE:
        return Verdict(Handled.TOO_OLD)
    if incoming.not_his_words:
        return Verdict(Handled.NOT_HIS_WORDS)
    if incoming.text is None:
        return Verdict(Handled.NOT_WORDS)
    if incoming.too_long:
        return Verdict(Handled.TOO_LONG)
    command = understand(incoming.text)
    if command is None:
        return Verdict(Handled.NOT_UNDERSTOOD)
    return Verdict(Handled.ANSWERED, command)
