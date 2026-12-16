"""The Excel report of the job applications (SPEC 5.4, stage 6), through the real
activities and workflows: it is written when the tracker has read something new, into
the folder the worker was given, and what the owner typed into it stays.
"""

import uuid
from pathlib import Path
from typing import Any, cast

import pytest
from openpyxl import load_workbook
from openpyxl.cell.cell import Cell
from temporalio.exceptions import ApplicationError

from apps.gateway.runs import TemporalRuns
from apps.shared.job_tracker import JobTracking
from apps.shared.space_config import ConfigFileError
from apps.worker import jobs as jobs_module
from apps.worker.jobs_messages import (
    ID_PREFIX_CHARS,
    ListJobs,
    ReportOutcome,
    ReportWritten,
    SetJobStatus,
    SetOutcome,
)
from apps.worker.mail_triage_messages import TriageOutcome
from core.domain.agent import AgentSpec
from core.domain.space import Space
from core.jobs.track import Status
from integrations.sheets.job_workbook import APPLICATIONS, FILE_NAME, ID, NOTES, open_marker
from tests.db.workflows.conftest import Harness, MailAuth
from tests.db.workflows.test_job_tracker import READER, WORKDAY, read, track
from tests.db.workflows.test_mail_triage import SORTER, sync


@pytest.fixture
def space() -> Space:
    return Space.PERSONAL


@pytest.fixture
def specs() -> tuple[AgentSpec, ...]:
    return (SORTER, READER)


@pytest.fixture
async def box(mail_auth: MailAuth) -> str:
    """An authorised mailbox, the tracker switched on, and a folder for the report."""
    mailbox_id = mail_auth.add_mailbox()
    await mail_auth.authorise(mailbox_id)
    mail_auth.tracking[0] = JobTracking(enabled=True)
    folder(mail_auth).mkdir()
    return mailbox_id


def folder(mail_auth: MailAuth) -> Path:
    assert mail_auth.reports_dir is not None
    return mail_auth.reports_dir


def lines(mail_auth: MailAuth, company: str) -> list[dict[str, Any]]:
    """The rows of one company in the report that is in the folder."""
    rows = load_workbook(folder(mail_auth) / FILE_NAME)[APPLICATIONS].iter_rows(values_only=True)
    head = [str(name) for name in next(rows)]
    found = [dict(zip(head, row, strict=True)) for row in rows]
    return [row for row in found if row["Company"] == company]


async def an_application(harness: Harness, mail_auth: MailAuth, box: str) -> str:
    """One confirmation of an application, synced and waiting to be read."""
    company = f"Globex {uuid.uuid4().hex[:8]}"
    mail_auth.gmail.deliver(
        "confirm", days_old=1.9, sender=WORKDAY, subject="Application received", body="Thanks."
    )
    await sync(mail_auth, box)
    harness.llm.script(READER, read(company=company))
    return company


async def test_the_report_is_written_when_the_tracker_read_something_new(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    company = await an_application(harness, mail_auth, box)
    tracked = await track(harness, box)
    assert (tracked.read, tracked.report) == (1, ReportOutcome.WRITTEN)
    (line,) = lines(mail_auth, company)
    assert (line["Status"], line["Answered"], line["Messages"], line["Applied from"]) == (
        "Received by them",
        "No",
        1,
        box,
    )
    assert line["Tracking link"] == "https://acme.myworkdayjobs.example/candidate/123"

    # He writes a note. Nothing new arrives, and his file is not touched.
    path = folder(mail_auth) / FILE_NAME
    book = load_workbook(path)
    sheet = book[APPLICATIONS]
    head = [cell.value for cell in sheet[1]]
    row = next(r for r in sheet.iter_rows(min_row=2) if r[head.index(ID)].value == line[ID])
    cast(Cell, row[head.index(NOTES)]).value = "Ana referred me"
    book.save(path)
    typed = path.read_bytes()
    again = await track(harness, box)
    assert (again.read, again.report) == (0, ReportOutcome.UNCHANGED)
    assert path.read_bytes() == typed

    # The rejection comes. The report says so, and his note is still there.
    mail_auth.gmail.deliver(
        "reject", days_old=0.5, sender=WORKDAY, subject="Your application", body="Unfortunately."
    )
    await sync(mail_auth, box)
    harness.llm.script(READER, read(event="rejection", company=company, role="", link=""))
    assert (await track(harness, box)).report is ReportOutcome.WRITTEN
    (line,) = lines(mail_auth, company)
    assert (line["Status"], line["Answered"], line["Their answer"], line["Messages"]) == (
        "Rejected",
        "Yes",
        "Rejection",
        2,
    )
    assert line[NOTES] == "Ana referred me"


async def test_no_report_is_written_while_the_tracker_is_off_or_has_no_folder(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    ask = ListJobs(space=harness.space)
    mail_auth.tracking[0] = JobTracking()
    tracked = await track(harness, box)
    # Off: the report is not even tried.
    assert (tracked.outcome, tracked.report) == (TriageOutcome.OFF, None)
    assert await mail_auth.jobs.report(ask) == ReportWritten(outcome=ReportOutcome.OFF)
    assert list(folder(mail_auth).iterdir()) == []

    def unreadable() -> JobTracking:
        raise ConfigFileError("job_tracker.yaml: enabled: not a yes or a no")

    jobs = mail_auth.jobs
    jobs._tracking = unreadable  # pyright: ignore[reportPrivateUsage]
    assert await jobs.report(ask) == ReportWritten(outcome=ReportOutcome.OFF)
    jobs._tracking = lambda: JobTracking(enabled=True)  # pyright: ignore[reportPrivateUsage]

    # On, and the folder the worker was told of is not there.
    folder(mail_auth).rmdir()
    assert await jobs.report(ask) == ReportWritten(outcome=ReportOutcome.NO_FOLDER)
    # Or it is a file.
    folder(mail_auth).write_bytes(b"")
    assert await jobs.report(ask) == ReportWritten(outcome=ReportOutcome.NO_FOLDER)
    folder(mail_auth).unlink()
    # Or the worker was told of none at all.
    jobs._reports_dir = None  # pyright: ignore[reportPrivateUsage]
    assert await jobs.report(ask) == ReportWritten(outcome=ReportOutcome.NO_FOLDER)


async def test_a_report_that_cannot_be_written_now_does_not_stop_the_tracker(
    harness: Harness, mail_auth: MailAuth, box: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask = ListJobs(space=harness.space)
    path = folder(mail_auth) / FILE_NAME
    # A file of his own stands where the report goes.
    path.write_bytes(b"his own notes, not a workbook")
    company = await an_application(harness, mail_auth, box)
    tracked = await track(harness, box)
    # The message was read and stored all the same.
    assert (tracked.read, tracked.report) == (1, ReportOutcome.UNREADABLE)
    assert path.read_bytes() == b"his own notes, not a workbook"
    path.unlink()

    # He has the report open in Excel.
    assert (await mail_auth.jobs.report(ask)).outcome is ReportOutcome.WRITTEN
    before = path.read_bytes()
    open_marker(path).write_bytes(b"")
    mail_auth.gmail.deliver(
        "reject", days_old=0.5, sender=WORKDAY, subject="Your application", body="Unfortunately."
    )
    await sync(mail_auth, box)
    harness.llm.script(READER, read(event="rejection", company=company, role="", link=""))
    tracked = await track(harness, box)
    assert (tracked.read, tracked.report) == (1, ReportOutcome.IN_USE)
    assert path.read_bytes() == before
    # He closes it, and the next start writes what he missed.
    open_marker(path).unlink()
    written = await mail_auth.jobs.report(ask)
    assert written.outcome is ReportOutcome.WRITTEN
    assert written.applications >= 1
    assert lines(mail_auth, company)[0]["Status"] == "Rejected"

    # The folder turns out not to take a file.
    def refuse(report: Any, into: Path) -> bool:
        raise jobs_module.FolderNotWritableError

    monkeypatch.setattr(jobs_module, "write", refuse)
    assert (await mail_auth.jobs.report(ask)).outcome is ReportOutcome.NO_FOLDER

    # And something nobody thought of fails the step, not the run.
    def broken(report: Any, into: Path) -> bool:
        raise RuntimeError("the disk went away")

    monkeypatch.setattr(jobs_module, "write", broken)
    tracked = await track(harness, box)
    assert (tracked.outcome, tracked.report) == (TriageOutcome.OK, ReportOutcome.FAILED)


async def test_a_status_the_owner_set_is_in_the_report_marked_as_his(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    company = await an_application(harness, mail_auth, box)
    assert (await track(harness, box)).report is ReportOutcome.WRITTEN
    assert lines(mail_auth, company)[0]["Status"] == "Received by them"
    (found,) = [
        line
        for line in (await mail_auth.jobs.listed(ListJobs(space=harness.space))).lines
        if line.company == company
    ]
    said = await mail_auth.jobs.set_status(
        SetJobStatus(
            space=harness.space,
            id_prefix=str(found.id)[:ID_PREFIX_CHARS],
            status=Status.REJECTED,
        )
    )
    assert said.outcome is SetOutcome.OK
    runs = TemporalRuns(harness.client, harness.space)
    assert (await runs.write_job_report(ListJobs(space=harness.space))).outcome is (
        ReportOutcome.WRITTEN
    )
    assert lines(mail_auth, company)[0]["Status"] == "Rejected (you said so)"


async def test_the_owner_has_the_report_written_when_he_asks(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    company = await an_application(harness, mail_auth, box)
    assert (await track(harness, box)).report is ReportOutcome.WRITTEN
    (folder(mail_auth) / FILE_NAME).unlink()
    runs = TemporalRuns(harness.client, harness.space)
    written = await runs.write_job_report(ListJobs(space=harness.space))
    assert written.outcome is ReportOutcome.WRITTEN
    assert written.applications >= 1
    assert len(lines(mail_auth, company)) == 1
    again = await runs.write_job_report(ListJobs(space=harness.space))
    assert again.outcome is ReportOutcome.UNCHANGED
    assert lines(mail_auth, company)[0]["Status"] == "Received by them"
    # How long silence may last is the owner's to say, and the report goes by it.
    mail_auth.tracking[0] = JobTracking(enabled=True, no_response_days=1)
    impatient = await runs.write_job_report(ListJobs(space=harness.space))
    assert impatient.outcome is ReportOutcome.WRITTEN
    assert lines(mail_auth, company)[0]["Status"] == "No response"
    # The other space's worker writes no report of this one.
    with pytest.raises(ApplicationError, match="wrong_space"):
        await mail_auth.jobs.report(ListJobs(space=Space.SYNAPTION))
