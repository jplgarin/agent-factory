"""The activities of the job applications tracker (SPEC 5.4, PLAN M6).

`scan` looks through what the stored copy holds of a mailbox and notes which messages may
be about an application: code, from the sender, the subject and the first words. `pending`
reads each of those from the provider and claims it. The workflow then runs the job
reader, an agent without tools, once for each. `store` reads its answer, decides by code
which application the message belongs to, and writes that down.

Nothing here changes a mailbox, so shadow mode makes no difference to it.
"""

import asyncio
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.job_tracker import OFF, JobTracking
from apps.shared.space_config import ConfigFileError
from apps.worker.job_report import report_of
from apps.worker.jobs_messages import (
    JOBS_LIST,
    JOBS_MERGE,
    JOBS_PENDING,
    JOBS_REPORT,
    JOBS_SCAN,
    JOBS_SET_STATUS,
    JOBS_STORE,
    MAX_LISTED,
    MAX_MERGED,
    ApplicationsMerged,
    JobLine,
    JobsListed,
    JobsScanned,
    JobStatusSet,
    ListJobs,
    MergeApplications,
    MergedGroup,
    ReadingStored,
    ReportOutcome,
    ReportWritten,
    SetJobStatus,
    SetOutcome,
    StoreReading,
    TrackMailbox,
)
from apps.worker.mail_sync import MailReach, NoAccessError
from apps.worker.mail_triage import ABOUT_THE_MESSAGE, RUN_NOT_CARRIED_OUT, UNUSABLE_ANSWER
from apps.worker.mail_triage_messages import TriageBatch, TriageItem, TriageOutcome
from core.domain.mail import Mailbox
from core.domain.space import Space
from core.domain.task import RunStatus
from core.jobs.detect import is_candidate
from core.jobs.reading import Reading, reading_brief_for
from core.jobs.track import (
    Happened,
    doubtful,
    link,
    same_applications,
    standing,
)
from core.mail.models import MessageContent
from core.mail.provider import (
    MailAuthError,
    MailCredentialRefusedError,
    MailRateLimitedError,
    MailUnavailableError,
)
from core.runtime.state import RunResult
from db.jobs import (
    JobApplication,
    add_application,
    awaited,
    carry_owner_status,
    claim_mail,
    fail_reading,
    join_applications,
    known_applications,
    lock_linking,
    named_application,
    not_yet_scanned,
    note_scanned,
    parties_of,
    read_since,
    scanned_until,
    set_owner_status,
    store_reading,
    thread_application,
    to_read,
    touch_application,
    tracked,
    waiting_count,
)
from db.mail import get_message
from integrations.sheets.job_workbook import (
    FolderNotWritableError,
    ReportInUseError,
    UnreadableReportError,
    rendered,
    write,
)

log = structlog.get_logger(__name__)

PROVIDER_BUDGET_S = 20.0
# How much of the copy one start looks through, a page at a time.
SCAN_PAGE = 500
MAX_SCANNED_PER_RUN = 5000
# How many messages one start gives the reader, and the most a day for one mailbox, so
# that catching up on a year of mail has a bounded price.
MAX_READ_PER_RUN = 10
MAX_READ_PER_DAY = 300
MAX_ATTEMPTS = 3
# An attempt this old failed or never came back, and is made again.
AGAIN_AFTER = timedelta(minutes=30)
DAY = timedelta(hours=24)
_CV = re.compile(r"cv|resume|curriculum|lebenslauf", re.IGNORECASE)
_DOCUMENT = re.compile(r"\.(pdf|docx?|odt|rtf)$", re.IGNORECASE)


def cv_file(content: MessageContent) -> str | None:
    """The name of the CV attached to a message the owner sent: the file that is called
    one, or else the first document. A name and nothing of the file."""
    names = [" ".join(file.name.split()) for file in content.attachments]
    documents = [name for name in names if _DOCUMENT.search(name)]
    called = [name for name in documents if _CV.search(name)]
    return next(iter(called or documents), None)


def read_as(result: RunResult | None) -> tuple[Reading | None, str | None, bool]:
    """What a run's end means for its message: the reading, or the reason there is none
    and whether that reason uses up a try."""
    if result is None:
        return None, RUN_NOT_CARRIED_OUT, False
    if result.status is not RunStatus.DONE:
        reason = result.reason or result.status.value
        counted = result.status is RunStatus.BUDGET_EXCEEDED or reason in ABOUT_THE_MESSAGE
        return None, reason, counted
    try:
        return Reading.model_validate(result.output), None, True
    except ValidationError:
        return None, UNUSABLE_ANSWER, True


def line_of(application: JobApplication, now: datetime, no_response_days: int) -> JobLine:
    """One application as the owner sees it, with how it stands today. The link and the
    next step are the latest a message gave.

    A status the owner set himself wins over what the messages say: some things never
    arrive by mail. Mail that arrived after he said so is not overruled quietly, it
    marks the application for him to look at again.
    """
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
    return JobLine(
        id=application.id,
        company=application.company,
        role=application.role,
        status=said or stands.status,
        applied_at=stands.applied_at,
        last_at=stands.last_at,
        responded=stands.responded,
        response=stands.response,
        link=next((m.link for m in reversed(messages) if m.link), ""),
        next_step=next((m.next_step for m in reversed(messages) if m.next_step), ""),
        needs_review=application.needs_review
        or any(m.needs_review for m in messages)
        or news_since,
        messages=len(messages),
        set_by_owner=said is not None,
        news_since=news_since,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


class JobTrackerActivities:
    """Finds one space's mail about job applications, has each message read, and keeps
    which application it belongs to."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        reach: MailReach,
        tracking: Callable[[], JobTracking] | None = None,
        reports_dir: Path | None = None,
        provider_budget_s: float = PROVIDER_BUDGET_S,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._space = space
        self._engine = engine
        self._reach = reach
        # What the owner decided about the tracker, as his configuration has it now.
        self._tracking = tracking or (lambda: OFF)
        # The folder of the owner's computer the report is written into, if he gave one.
        self._reports_dir = reports_dir
        self._provider_budget_s = provider_budget_s
        self._now = now

    def all(self) -> Sequence[Callable[..., Any]]:
        return [
            self.scan,
            self.pending,
            self.store,
            self.listed,
            self.report,
            self.set_status,
            self.merge,
        ]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    def _tracked(
        self, mailbox_id: str
    ) -> tuple[Mailbox, Sequence[Mailbox], JobTracking] | TriageOutcome:
        """The mailbox and the owner's settings, if the tracker is switched on. Or why
        nothing is done."""
        try:
            tracking = self._tracking()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("job_tracker_unreadable", problem=str(error))
            return TriageOutcome.NOT_CONFIGURED
        if not tracking.enabled:
            return TriageOutcome.OFF
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return TriageOutcome.NOT_CONFIGURED
        mailbox = next(
            (m for m in mailboxes if m.id == mailbox_id and m.space is self._space), None
        )
        if mailbox is None:
            return TriageOutcome.UNKNOWN_MAILBOX
        return mailbox, mailboxes, tracking

    @activity.defn(name=JOBS_SCAN)
    async def scan(self, request: TrackMailbox) -> JobsScanned:
        """Look through the part of the copy not looked at yet and note the messages
        that may be about an application. No provider and no model is asked."""
        self._own(request.space)
        found = self._tracked(request.mailbox_id)
        if isinstance(found, TriageOutcome):
            return JobsScanned(outcome=found)
        mailbox, _, tracking = found
        since = (
            None
            if tracking.since is None
            else datetime.combine(tracking.since, time.min, tzinfo=UTC)
        )
        looked = added = 0
        while looked < MAX_SCANNED_PER_RUN:
            async with self._engine.begin() as conn:
                after = await scanned_until(conn, self._space, mailbox.id)
                page = await not_yet_scanned(
                    conn, self._space, mailbox.id, after=after, since=since, limit=SCAN_PAGE
                )
                if not page:
                    break
                candidates = [m for m, _ in page if is_candidate(m, tracking.rules)]
                last, seen_at = page[-1]
                added += await note_scanned(
                    conn, self._space, mailbox.id, (seen_at, last.provider_id), candidates
                )
            looked += len(page)
        return JobsScanned(outcome=TriageOutcome.OK, looked=looked, found=added)

    @activity.defn(name=JOBS_PENDING)
    async def pending(self, request: TrackMailbox) -> TriageBatch:
        """Claim the messages that wait and read each one for the reader. A message
        that cannot be read now is not claimed, and waits for the next start."""
        self._own(request.space)
        found = self._tracked(request.mailbox_id)
        if isinstance(found, TriageOutcome):
            return TriageBatch(outcome=found)
        mailbox, mailboxes, _ = found
        now = self._now()
        async with self._engine.connect() as conn:
            room = MAX_READ_PER_DAY - await read_since(conn, self._space, mailbox.id, now - DAY)
            if room <= 0:
                log.warning("job_tracker_daily_limit", mailbox_id=mailbox.id)
                return TriageBatch(outcome=TriageOutcome.DAILY_LIMIT)
            ids = await to_read(
                conn,
                self._space,
                mailbox.id,
                again_before=now - AGAIN_AFTER,
                max_attempts=MAX_ATTEMPTS,
                limit=min(MAX_READ_PER_RUN, room),
            )
            wanted = [await get_message(conn, self._space, mailbox.id, one) for one in ids]
        messages = [message for message in wanted if message is not None]
        if not messages:
            return TriageBatch(outcome=TriageOutcome.OK)
        items: list[TriageItem] = []
        outcome = TriageOutcome.OK
        try:
            async with self._reach.reading(mailbox, mailboxes) as reader:
                for message in messages:
                    async with asyncio.timeout(self._provider_budget_s):
                        content = await reader.content(message.provider_id)
                    if content is None:
                        continue
                    brief = reading_brief_for(mailbox.id, message, content)
                    task_id = uuid4()
                    async with self._engine.begin() as conn:
                        claimed = await claim_mail(
                            conn,
                            self._space,
                            mailbox.id,
                            message.provider_id,
                            task_id,
                            cv_file=cv_file(content) if message.in_sent else None,
                        )
                    if claimed:
                        items.append(
                            TriageItem(
                                provider_id=message.provider_id, task_id=task_id, brief=brief
                            )
                        )
        except (NoAccessError, MailCredentialRefusedError):
            outcome = TriageOutcome.NO_ACCESS
        except (MailAuthError, MailRateLimitedError, MailUnavailableError, TimeoutError):
            outcome = TriageOutcome.NO_ANSWER
        return TriageBatch(outcome=outcome, items=tuple(items))

    @activity.defn(name=JOBS_STORE)
    async def store(self, request: StoreReading) -> ReadingStored:
        """Write down what the reader's run means for its message, and which application
        the message belongs to. Code decides that, from the thread and from the names in
        the reading: the reading has no field that names an application or a message."""
        self._own(request.space)
        reading, reason, counted = read_as(request.result)
        where = (self._space, request.mailbox_id, request.provider_id, request.task_id)
        async with self._engine.begin() as conn:
            if reading is None:
                stored = await fail_reading(
                    conn, *where, reason=reason or "failed", counted=counted
                )
                return ReadingStored(read=False if stored else None)
            # One linking at a time in the space: two mailboxes that hold the two halves
            # of one application must not each begin it.
            await lock_linking(conn, self._space)
            waits = await awaited(conn, *where)
            if waits is None:
                return ReadingStored()
            application_id, needs_review = None, False
            if reading.is_job_related:
                thread_id, sent_by_owner = waits
                same_thread = await thread_application(
                    conn, self._space, request.mailbox_id, thread_id
                )
                known = await known_applications(conn, self._space)
                linked = link(reading, same_thread, known)
                application_id, needs_review = linked.application, linked.needs_review
                if not sent_by_owner and (linked.new or application_id is not None):
                    # Read from the copy by this code. The reading says what the message
                    # claims, and anyone can write a message that names a company.
                    message = await get_message(
                        conn, self._space, request.mailbox_id, request.provider_id
                    )
                    if message is not None:
                        earlier = (
                            None
                            if application_id is None
                            else await parties_of(conn, self._space, application_id)
                        )
                        needs_review = needs_review or doubtful(
                            reading.event,
                            message.sender,
                            message.sender_check,
                            earlier,
                            reading.company,
                        )
                if linked.new:
                    application_id = uuid4()
                    await add_application(
                        conn,
                        self._space,
                        application_id,
                        company=reading.company,
                        role=reading.role,
                        needs_review=needs_review,
                    )
                elif application_id is not None:
                    await touch_application(
                        conn,
                        self._space,
                        application_id,
                        role=reading.role,
                        needs_review=needs_review,
                    )
            await store_reading(
                conn, *where, reading, application_id=application_id, needs_review=needs_review
            )
        # A state and nothing of the message or of what the reader said.
        log.info(
            "job_mail_read",
            mailbox_id=request.mailbox_id,
            task_id=str(request.task_id),
            job_related=reading.is_job_related,
            linked=application_id is not None,
        )
        return ReadingStored(read=True)

    @activity.defn(name=JOBS_LIST)
    async def listed(self, request: ListJobs) -> JobsListed:
        """Every application on record with how it stands today, the latest news first."""
        self._own(request.space)
        try:
            tracking = self._tracking()
        except ConfigFileError:
            tracking = OFF
        now = self._now()
        async with self._engine.connect() as conn:
            applications, _ = await tracked(conn, self._space)
            waiting = await waiting_count(conn, self._space)
        lines = [line_of(one, now, tracking.no_response_days) for one in applications]
        lines.sort(key=lambda line: line.last_at, reverse=True)
        return JobsListed(
            enabled=tracking.enabled, waiting=waiting, lines=tuple(lines[:MAX_LISTED])
        )

    @activity.defn(name=JOBS_SET_STATUS)
    async def set_status(self, request: SetJobStatus) -> JobStatusSet:
        """Write the status the owner gave one application, or clear it. Nothing is
        written unless exactly one application begins with the id he typed."""
        self._own(request.space)
        async with self._engine.begin() as conn:
            found, count = await set_owner_status(
                conn, self._space, request.id_prefix, request.status, now=self._now()
            )
            if found is None:
                outcome = SetOutcome.NOT_FOUND if count == 0 else SetOutcome.AMBIGUOUS
                return JobStatusSet(outcome=outcome, found=count)
            named = await named_application(conn, self._space, found)
        log.info(
            "job_status_set",
            space=self._space.value,
            application_id=str(found),
            status=None if request.status is None else request.status.value,
        )
        return JobStatusSet(
            outcome=SetOutcome.OK,
            application_id=found,
            company=named[0] if named else "",
            role=named[1] if named else "",
            found=1,
        )

    @activity.defn(name=JOBS_MERGE)
    async def merge(self, request: MergeApplications) -> ApplicationsMerged:
        """Which applications the tracker now reads as the same one, and, if the owner
        says so, join them: the messages of each double move onto the application made
        first, and the doubles are left without any.

        Without `apply` nothing is written. That is what the owner reads before he
        decides, and it is the same reading the join is then made from. A group he set a
        status on in more than one place is shown and left alone: which of them he meant
        is his to say, not something to guess at while joining.
        """
        self._own(request.space)
        try:
            tracking = self._tracking()
        except ConfigFileError:
            tracking = OFF
        if not tracking.enabled:
            return ApplicationsMerged(outcome=SetOutcome.OFF)
        now = self._now()
        groups: list[MergedGroup] = []
        async with self._engine.begin() as conn:
            if request.apply:
                # Nothing else may link a message while the messages are moving.
                await lock_linking(conn, self._space)
            applications, _ = await tracked(conn, self._space)
            with_messages = {one.id: one for one in applications}
            for same in same_applications(await known_applications(conn, self._space)):
                # An application an earlier join emptied is nobody's double any more:
                # it has no message left to move.
                members = [
                    with_messages[one] for one in (same.kept, *same.joined) if one in with_messages
                ]
                if len(members) < 2 or len(groups) >= MAX_MERGED:
                    continue
                kept, joined = members[0], members[1:]
                said = [one for one in members if one.owner_status is not None]
                alone = len(said) > 1
                moving = sum(len(one.messages) for one in joined)
                if request.apply and not alone:
                    moving = await join_applications(
                        conn, self._space, kept.id, [one.id for one in joined]
                    )
                    if said and said[0].id != kept.id and said[0].owner_status is not None:
                        await carry_owner_status(
                            conn, self._space, kept.id, said[0].owner_status.value, now
                        )
                groups.append(
                    MergedGroup(
                        company=kept.company,
                        role=kept.role,
                        kept=kept.id,
                        joined=len(joined),
                        messages=moving,
                        left_alone=alone,
                    )
                )
        # Counts only. No company, role or anything else out of a message.
        log.info(
            "job_applications_merged",
            space=self._space.value,
            applied=request.apply,
            groups=len(groups),
            left_alone=sum(1 for one in groups if one.left_alone),
        )
        return ApplicationsMerged(
            outcome=SetOutcome.OK, applied=request.apply, groups=tuple(groups)
        )

    async def workbook(self) -> tuple[bytes, int] | None:
        """The owner's report as the bytes of a file, and how many applications it holds.
        None if the tracker is switched off.

        For sending it to him when he asks for it himself (docs/CONVERSATION.md). It is
        made from the record as it stands and written nowhere, so it is the same report
        whether or not he has the file of his folder open. This is not an activity and
        no agent reaches it.
        """
        try:
            tracking = self._tracking()
        except ConfigFileError:
            tracking = OFF
        if not tracking.enabled:
            return None
        async with self._engine.connect() as conn:
            applications, loose = await tracked(conn, self._space)
            unread = await waiting_count(conn, self._space)
        report = report_of(
            applications,
            loose,
            now=self._now(),
            no_response_days=tracking.no_response_days,
            unread=unread,
        )
        # Off the event loop: it reads a file and builds one.
        content = await asyncio.to_thread(rendered, report, self._reports_dir)
        # A count. Nothing out of a message.
        log.info("job_report_made_to_send", applications=len(report.applications))
        return content, len(report.applications)

    @activity.defn(name=JOBS_REPORT)
    async def report(self, request: ListJobs) -> ReportWritten:
        """Write the owner's report of his applications into his folder, if anything in
        it is new. A problem with the file is an outcome and not an error: the tracker
        goes on, and the report is written at a later start."""
        self._own(request.space)
        try:
            tracking = self._tracking()
        except ConfigFileError:
            tracking = OFF
        if not tracking.enabled:
            return ReportWritten(outcome=ReportOutcome.OFF)
        folder = self._reports_dir
        if folder is None or not folder.is_dir():
            return ReportWritten(outcome=ReportOutcome.NO_FOLDER)
        async with self._engine.connect() as conn:
            applications, loose = await tracked(conn, self._space)
            unread = await waiting_count(conn, self._space)
        report = report_of(
            applications,
            loose,
            now=self._now(),
            no_response_days=tracking.no_response_days,
            unread=unread,
        )
        try:
            # Off the event loop: it reads and writes a file.
            written = await asyncio.to_thread(write, report, folder)
        except ReportInUseError:
            outcome = ReportOutcome.IN_USE
        except UnreadableReportError:
            outcome = ReportOutcome.UNREADABLE
        except FolderNotWritableError:
            outcome = ReportOutcome.NO_FOLDER
        else:
            outcome = ReportOutcome.WRITTEN if written else ReportOutcome.UNCHANGED
        # A count and an outcome. Nothing out of a message, and no path.
        log.info("job_report", outcome=outcome.value, applications=len(report.applications))
        return ReportWritten(outcome=outcome, applications=len(report.applications))
