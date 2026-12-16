"""The owner's job applications as the rows of a report (SPEC 5.4, stage 6). Pure code:
no file is written here, and nothing is asked of a model.

Every text in a row is a model's words about mail somebody else wrote. It is cleaned
here once, and whatever writes the report still treats it as text and nothing else.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime

from core.jobs.reading import JobEvent
from core.jobs.track import Status

# The clock the owner reads dates on.
ZONE = "Europe/London"
MAX_CELL_CHARS = 2000
# Control characters, line separators, and the marks that hide text or turn its direction.
_HIDDEN = (
    (0x00, 0x1F),
    (0x7F, 0x9F),
    (0x2028, 0x2029),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2066, 0x2069),
)
_CONTROL = re.compile("[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in _HIDDEN) + "]")
_WEB = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def cell_text(value: str | None) -> str:
    """A text as it may stand in one cell: one line, no control or direction
    characters, and no longer than a person reads."""
    cleaned = " ".join(_CONTROL.sub(" ", value or "").split())
    return cleaned[:MAX_CELL_CHARS]


def shown_link(link: str | None) -> str:
    """A link the report shows: a web address and nothing else. Anything that is not
    one (a script, a file, a mail address) is left out."""
    cleaned = cell_text(link)
    return cleaned if _WEB.fullmatch(cleaned) else ""


@dataclass(frozen=True)
class ApplicationRow:
    id: str
    company: str
    role: str
    status: Status
    responded: bool
    response: JobEvent | None
    applied_on: date
    last_news: date
    # Days since the last message of the application, either way.
    days_quiet: int
    days_to_answer: int | None
    next_step: str
    deadline: date | None
    link: str
    location: str
    source: str
    contact: str
    reference: str
    applied_from: str
    messages: int
    cv: str
    needs_review: bool
    # The status is what the owner said it is, not what the messages say.
    set_by_owner: bool = False


@dataclass(frozen=True)
class MessageRow:
    """One message: of an application, or an approach that belongs to none."""

    at: datetime
    company: str
    role: str
    event: JobEvent
    sent_by_owner: bool
    subject: str
    mailbox: str
    next_step: str
    link: str
    contact: str
    source: str


@dataclass(frozen=True)
class Month:
    month: str
    applied: int
    answered: int


@dataclass(frozen=True)
class Summary:
    total: int
    answered: int
    # None while there is no application to take a share of.
    response_rate: float | None
    average_days_to_answer: float | None
    by_status: tuple[tuple[Status, int], ...]
    by_month: tuple[Month, ...]
    needs_review: int
    approaches: int
    # Messages that may be about an application and were not read yet.
    unread: int


@dataclass(frozen=True)
class Report:
    # The owner's clock, without a zone: a sheet has no place for one.
    generated_at: datetime
    applications: tuple[ApplicationRow, ...]
    timeline: tuple[MessageRow, ...]
    approaches: tuple[MessageRow, ...]
    summary: Summary


def summarise(applications: Sequence[ApplicationRow], approaches: int, unread: int) -> Summary:
    """The figures of the report. An automatic confirmation is no answer, so the
    response rate counts only applications an employer decided something about."""
    answered = [row for row in applications if row.responded]
    waits = [row.days_to_answer for row in answered if row.days_to_answer is not None]
    months: dict[str, list[int]] = {}
    for row in applications:
        counts = months.setdefault(row.applied_on.strftime("%Y-%m"), [0, 0])
        counts[0] += 1
        counts[1] += row.responded
    return Summary(
        total=len(applications),
        answered=len(answered),
        response_rate=len(answered) / len(applications) if applications else None,
        average_days_to_answer=sum(waits) / len(waits) if waits else None,
        by_status=tuple(
            (status, sum(row.status is status for row in applications)) for status in Status
        ),
        by_month=tuple(Month(month, *counts) for month, counts in sorted(months.items())),
        needs_review=sum(row.needs_review for row in applications),
        approaches=approaches,
        unread=unread,
    )


def fingerprint(report: Report) -> str:
    """What tells one report from another. The time it was made is left out, so a
    report with nothing new in it is the same report. The days since the last news are
    in it, so it is a new one each day while there is an application."""
    content = asdict(report) | {"generated_at": None}
    return hashlib.sha256(json.dumps(content, default=str, sort_keys=True).encode()).hexdigest()
