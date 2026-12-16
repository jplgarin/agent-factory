"""Which application a message belongs to, and how an application stands (SPEC 5.4,
stages 4 and 5). Pure code: the model's part ended with its reading of one message.

An application is never guessed at. A message that could belong to several is given one
of its own and marked for the owner to check.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID

from core.jobs.detect import plain
from core.jobs.reading import CONFIDENCE_FLOOR, JobEvent, Reading
from core.mail.models import SenderCheck
from core.mail.reply import reply_address

NO_RESPONSE_DAYS = 21
# A company's name has to be this long to be looked for in a domain.
MIN_NAME_CHARS = 3
# Words that are no part of what a company or a job is called. The company's list is
# what employers write around their own name: a legal form, a kind of business, a word
# that says how far they reach. Leaving one out can only join two names, never split
# them, and a name that is only these words keys as nothing (see `company_key`).
_COMPANY_NOISE = {
    "ltd",
    "limited",
    "inc",
    "incorporated",
    "llc",
    "llp",
    "plc",
    "gmbh",
    "sl",
    "sa",
    "srl",
    "bv",
    "ag",
    "pty",
    "the",
    "group",
    "co",
    "corp",
    "corporation",
    "company",
    "companies",
    "holdings",
    "technologies",
    "technology",
    "tech",
    "global",
    "international",
    "worldwide",
    "and",
    "ai",
}
_ROLE_NOISE = {"the", "a", "an", "role", "position", "job", "puesto", "de", "m", "f", "d", "x"}
# What stands in brackets after a company's name: an acronym for it, a mark, a note.
# "Acme (ACME)" and "Acme" are one company.
_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
# A reference number in brackets in a job title, which some systems put there and others
# leave out for the same job: "[Job-30309] AI Engineer" and "AI Engineer". Only a number,
# or a word that says the number is a reference and nothing else, counts. A bracketed part
# that says something about the job ("(Graduate)", "(London)") is kept and compared.
_REFERENCE_WORDS = frozenset({"job", "ref", "reference", "req", "requisition", "id", "no"})


class Status(StrEnum):
    APPLIED = "applied"
    ACKNOWLEDGED = "acknowledged"
    ASSESSMENT = "assessment"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    # Nothing but silence, or an automatic confirmation, for a number of days.
    NO_RESPONSE = "no_response"


# How far an application has come, by the furthest thing that happened to it.
_STAGE = {
    JobEvent.APPLICATION_SENT: (0, Status.APPLIED),
    JobEvent.APPLICATION_CONFIRMATION: (1, Status.ACKNOWLEDGED),
    JobEvent.ASSESSMENT: (2, Status.ASSESSMENT),
    JobEvent.INTERVIEW_INVITE: (3, Status.INTERVIEW),
    JobEvent.OFFER: (4, Status.OFFER),
}
# What counts as the employer having answered. An automatic confirmation does not.
ANSWERS = frozenset(
    {JobEvent.REJECTION, JobEvent.ASSESSMENT, JobEvent.INTERVIEW_INVITE, JobEvent.OFFER}
)
# The kinds of message an application can begin with.
OPENS = frozenset({*_STAGE, JobEvent.REJECTION})


# Short forms a job title is written with, and what they stand for.
_SHORT = {"sr": "senior", "jr": "junior"}


def _key(text: str, noise: set[str]) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", plain(text)).split()
    return " ".join(_SHORT.get(word, word) for word in words if word not in noise)


def company_key(name: str) -> str:
    """A company's name as it is compared. One employer writes his name in more ways
    than one, and each way would otherwise be an application of its own:

    - 'ACME Ltd.', 'Acme Technologies' and 'Acme' are one company.
    - 'Acme Robotics (ACME)' is 'Acme Robotics': what stands in brackets is left out.
    - 'AcmeRobotics' is 'Acme Robotics': the spaces are left out as well, because a
      company is written as one word or two by the same sender on different days.

    A name made only of the words above keys as nothing, and a message that names no
    company is never linked by its name (`link`).
    """
    return company_words(name).replace(" ", "")


def company_words(name: str) -> str:
    """The words of a company's name that are compared, one space apart. The key itself
    joins them, because a sender writes 'AcmeRobotics' one day and 'Acme Robotics' the
    next; the words are what a domain is held against (`_carries`).

    A word of one letter is left out: it is a legal form written with full stops
    ('S.L.' reads as 's l'), an initial, or a mark such as the B of 'B Corp'.
    """
    words = _key(_BRACKETED.sub(" ", name), _COMPANY_NOISE).split()
    return " ".join(word for word in words if len(word) > 1)


def role_key(name: str) -> str:
    """A job title as it is compared, without its reference number."""
    return _key(_BRACKETED.sub(_without_a_reference, name), _ROLE_NOISE)


def _without_a_reference(found: re.Match[str]) -> str:
    """A bracketed part of a job title, kept unless it is only a reference number."""
    words = re.sub(r"[^a-z0-9]+", " ", plain(found.group())).split()
    if all(word.isdigit() or word in _REFERENCE_WORDS for word in words):
        return " "
    return found.group()


@dataclass(frozen=True)
class Known:
    """An application on record, as far as linking needs it."""

    id: UUID
    company_key: str
    role_key: str


@dataclass(frozen=True)
class Link:
    """Where a message goes: an application on record, a new one, or nowhere. And
    whether the owner should check it."""

    application: UUID | None
    new: bool = False
    needs_review: bool = False


def link(reading: Reading, same_thread: UUID | None, known: Sequence[Known]) -> Link:
    """The application a reading belongs to (SPEC 5.4): the one its thread is already
    part of; else the one with the same company and role; else, for a message that
    names a company and no role, that company's application if it has exactly one."""
    unsure = reading.confidence < CONFIDENCE_FLOOR
    if same_thread is not None:
        return Link(same_thread, needs_review=unsure)
    company, role = company_key(reading.company), role_key(reading.role)
    if not company:
        # No employer named: it cannot be told apart from any other application.
        return Link(None) if reading.event not in OPENS else Link(None, new=True, needs_review=True)
    of_company = [one for one in known if one.company_key == company]
    if role:
        exact = [one for one in of_company if one.role_key == role]
        if exact:
            return Link(exact[0].id, needs_review=unsure or len(exact) > 1)
        nameless = [one for one in of_company if not one.role_key]
        if len(nameless) == 1 and len(of_company) == 1:
            # The application was first heard of without its role. This names it.
            return Link(nameless[0].id, needs_review=unsure)
    elif len(of_company) == 1:
        return Link(of_company[0].id, needs_review=unsure)
    elif of_company:
        # Several applications at this company, and the message says for none which.
        return Link(None, new=reading.event in OPENS, needs_review=True)
    if reading.event not in OPENS:
        # An approach, or something else: recorded, and no application of its own.
        return Link(None)
    return Link(None, new=True, needs_review=unsure)


@dataclass(frozen=True)
class Same:
    """Applications of one employer and one job, read as the same today: the one the
    messages belong on, and the others."""

    kept: UUID
    joined: tuple[UUID, ...]


def same_applications(known: Sequence[Known]) -> list[Same]:
    """The applications that are now read as one. Two are the same when the company and
    the role both key to the same thing and neither key is empty: an employer written
    two ways, or two tries at one job, which the tracker holds as one application.

    An application whose role was never named is nobody's double: a company has more
    jobs than one, and which of them a nameless application is cannot be told.
    `known` comes in the order the applications were made, and the first is kept.
    """
    groups: dict[tuple[str, str], list[UUID]] = {}
    for one in known:
        if one.company_key and one.role_key:
            groups.setdefault((one.company_key, one.role_key), []).append(one.id)
    return [Same(kept=ids[0], joined=tuple(ids[1:])) for ids in groups.values() if len(ids) > 1]


@dataclass(frozen=True)
class Party:
    """Who one message of an application was from and to, as its header says."""

    sender: str
    recipients: tuple[str, ...] = ()
    sent_by_owner: bool = False


def _domain(line: str) -> str | None:
    """The domain of the one address a sender or recipient line holds, in lower case."""
    address = reply_address(line)
    return None if address is None else address.rpartition("@")[2].lower().strip(".")


def _one_house(one: str, other: str) -> bool:
    """Whether two domains are the same or one lies under the other."""
    return one == other or one.endswith(f".{other}") or other.endswith(f".{one}")


def _carries(domain: str, company: str) -> bool:
    """Whether a domain carries a company's name: the first word of the name is one of
    the domain's parts, or the whole name is written in it without its spaces."""
    words = company_words(company).split()
    if not words:
        return False
    parts = set(re.split(r"[.-]", domain))
    whole = "".join(words)
    return (len(words[0]) >= MIN_NAME_CHARS and words[0] in parts) or (
        len(whole) >= MIN_NAME_CHARS and whole in re.sub(r"[^a-z0-9]", "", domain)
    )


def doubtful(
    event: JobEvent,
    sender: str,
    sender_check: SenderCheck | None,
    earlier: Sequence[Party] | None,
    company: str = "",
) -> bool:
    """Whether a message somebody else sent should be checked by the owner before he
    believes what it does to an application. The list goes by what a message says, and
    anyone can write a message that names a company and a role.

    It should if the mailbox's provider could not confirm its sender. And it should if
    it is an employer's answer to an application on record that comes out of nowhere:
    from a domain that nothing of the application came from or went to before, and
    that does not carry the company's name either. `earlier` are the application's other
    messages, or None for an application this message begins. `company` is the company's
    name as the reading of the message gives it.

    This lowers the chance and does not remove it. A domain made to carry the company's
    name passes, and so does the service the employer answers through.
    """
    if sender_check is SenderCheck.FAILED:
        return True
    if event not in ANSWERS or earlier is None:
        return False
    domain = _domain(sender)
    if domain is None:
        return True
    familiar = {
        known
        for party in earlier
        for line in (party.recipients if party.sent_by_owner else (party.sender,))
        if (known := _domain(line)) is not None
    }
    return not (any(_one_house(domain, known) for known in familiar) or _carries(domain, company))


@dataclass(frozen=True)
class Happened:
    """One message of an application: what kind, when, and whether the owner sent it."""

    event: JobEvent
    at: datetime
    sent_by_owner: bool = False


@dataclass(frozen=True)
class Standing:
    """How an application stands, worked out from its messages."""

    status: Status
    applied_at: datetime
    last_at: datetime
    responded: bool
    # The kind of the employer's latest answer, if he answered.
    response: JobEvent | None
    first_response_at: datetime | None


def standing(
    events: Sequence[Happened], now: datetime, *, no_response_days: int = NO_RESPONSE_DAYS
) -> Standing:
    """The status of an application from everything that happened to it. A rejection
    ends it unless something better came after. Silence for `no_response_days` since
    the last message, with no answer yet, is `no_response`."""
    if not events:
        raise ValueError("an application has at least one message")
    ordered = sorted(events, key=lambda e: e.at)
    answers = [e for e in ordered if e.event in ANSWERS]
    furthest = max((_STAGE[e.event] for e in ordered if e.event in _STAGE), default=None)
    status = Status.APPLIED if furthest is None else furthest[1]
    if answers and answers[-1].event is JobEvent.REJECTION:
        status = Status.REJECTED
    last_at = ordered[-1].at
    quiet = now - last_at > timedelta(days=no_response_days)
    if not answers and quiet:
        status = Status.NO_RESPONSE
    return Standing(
        status=status,
        applied_at=ordered[0].at,
        last_at=last_at,
        responded=bool(answers),
        response=answers[-1].event if answers else None,
        first_response_at=answers[0].at if answers else None,
    )
