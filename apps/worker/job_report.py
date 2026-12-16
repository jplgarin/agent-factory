"""What the tracker holds, laid out as the owner's report (SPEC 5.4, stage 6): one row
for an application, one for a message. How an application stands is worked out here, on
the day the report is written, and stored nowhere."""

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from core.jobs.report import (
    ZONE,
    ApplicationRow,
    MessageRow,
    Report,
    cell_text,
    shown_link,
    summarise,
)
from core.jobs.track import Happened, standing
from db.jobs import JobApplication, JobMessage


def _latest(messages: Sequence[JobMessage], field: str) -> str:
    return next((str(getattr(m, field)) for m in reversed(messages) if getattr(m, field)), "")


def _message_row(message: JobMessage, zone: ZoneInfo) -> MessageRow:
    return MessageRow(
        at=message.occurred_at.astimezone(zone).replace(tzinfo=None),
        company=cell_text(message.company),
        role=cell_text(message.role),
        event=message.event,
        sent_by_owner=message.sent_by_owner,
        subject=cell_text(message.subject),
        mailbox=message.mailbox_id,
        next_step=cell_text(message.next_step),
        link=shown_link(message.link),
        contact=cell_text(message.contact),
        source=cell_text(message.source),
    )


def _application_row(
    application: JobApplication, now: datetime, zone: ZoneInfo, no_response_days: int
) -> ApplicationRow:
    messages = application.messages
    stands = standing(
        [Happened(m.event, m.occurred_at, m.sent_by_owner) for m in messages],
        now,
        no_response_days=no_response_days,
    )
    said = application.owner_status
    news_since = (
        said is not None
        and application.owner_status_at is not None
        and stands.last_at > application.owner_status_at
    )
    applied_on = stands.applied_at.astimezone(zone).date()
    last_news = stands.last_at.astimezone(zone).date()
    answered_on = stands.first_response_at and stands.first_response_at.astimezone(zone).date()
    sent = [m for m in messages if m.sent_by_owner]
    return ApplicationRow(
        id=str(application.id),
        company=cell_text(application.company),
        role=cell_text(application.role),
        status=said or stands.status,
        responded=stands.responded,
        response=stands.response,
        applied_on=applied_on,
        last_news=last_news,
        days_quiet=max((now.astimezone(zone).date() - last_news).days, 0),
        days_to_answer=(answered_on - applied_on).days if answered_on else None,
        next_step=cell_text(_latest(messages, "next_step")),
        deadline=next((m.deadline for m in reversed(messages) if m.deadline), None),
        link=next((link for m in reversed(messages) if (link := shown_link(m.link))), ""),
        location=cell_text(_latest(messages, "location")),
        source=cell_text(_latest(messages, "source")),
        contact=cell_text(_latest(messages, "contact")),
        reference=cell_text(_latest(messages, "reference")),
        # The mailboxes he applied from. For an application made on a website, the
        # ones its mail came to.
        applied_from=", ".join(sorted({m.mailbox_id for m in sent or messages})),
        messages=len(messages),
        cv=cell_text(_latest(sent, "cv_file")),
        needs_review=application.needs_review
        or any(m.needs_review for m in messages)
        or news_since,
        set_by_owner=said is not None,
    )


def report_of(
    applications: Sequence[JobApplication],
    loose: Sequence[JobMessage],
    *,
    now: datetime,
    no_response_days: int,
    unread: int,
) -> Report:
    """Everything the tracker holds as the rows of the report, the latest news first."""
    zone = ZoneInfo(ZONE)
    rows = [_application_row(one, now, zone, no_response_days) for one in applications]
    rows.sort(key=lambda row: (row.last_news, row.company), reverse=True)
    of_applications = [m for one in applications for m in one.messages]
    timeline = sorted(of_applications, key=lambda m: m.occurred_at, reverse=True)
    approaches = sorted(loose, key=lambda m: m.occurred_at, reverse=True)
    return Report(
        generated_at=now.astimezone(zone).replace(tzinfo=None, microsecond=0),
        applications=tuple(rows),
        timeline=tuple(_message_row(m, zone) for m in timeline),
        approaches=tuple(_message_row(m, zone) for m in approaches),
        summary=summarise(rows, approaches=len(approaches), unread=unread),
    )
