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

NO_RESPONSE_DAYS = 21
# Words that are no part of what a company or a job is called.
_COMPANY_NOISE = {"ltd", "limited", "inc", "llc", "plc", "gmbh", "sl", "sa", "the", "group", "co"}
_ROLE_NOISE = {"the", "a", "an", "role", "position", "job", "puesto", "de", "m", "f", "d", "x"}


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
    """A company's name as it is compared: 'ACME Ltd.' and 'Acme' are one company."""
    return _key(name, _COMPANY_NOISE)


def role_key(name: str) -> str:
    return _key(name, _ROLE_NOISE)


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
