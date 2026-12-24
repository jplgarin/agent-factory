"""The report of the job applications (SPEC 5.4, stage 6; G8): the rows, the figures and
the Excel file.

What these tests pin down: text out of mail stays text in the file, whatever it begins
with; a link is an address written out and nothing to click; the owner's own columns
survive every rewriting; and a file that is open, or is not a report, is left alone.
"""

import io
import os
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell

from apps.worker.job_report import report_of
from core.jobs.reading import JobEvent
from core.jobs.report import (
    MAX_CELL_CHARS,
    Report,
    cell_text,
    fingerprint,
    shown_link,
    summarise,
)
from core.jobs.track import Status
from db.jobs import JobApplication, JobMessage
from integrations.sheets import job_workbook
from integrations.sheets.job_workbook import (
    APPLICATIONS,
    APPROACHES,
    CV,
    FILE_NAME,
    ID,
    NOTES,
    SUMMARY,
    TIMELINE,
    FolderNotWritableError,
    Kept,
    ReportInUseError,
    UnreadableReportError,
    open_marker,
    read_kept,
    render,
    rendered,
    write,
)

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
ACME, GLOBEX = uuid.UUID(int=1), uuid.UUID(int=2)


def message(event: JobEvent, days_ago: float, **changes: Any) -> JobMessage:
    fields: dict[str, Any] = {
        "mailbox_id": "personal_gmail",
        "provider_id": uuid.uuid4().hex,
        "event": event,
        "occurred_at": NOW - timedelta(days=days_ago),
        "sent_by_owner": event is JobEvent.APPLICATION_SENT,
        "company": "Acme Robotics",
        "role": "ML Engineer",
        "location": "",
        "source": "",
        "contact": "",
        "link": "",
        "reference": "",
        "next_step": "",
        "deadline": None,
        "confidence": 0.9,
        "cv_file": None,
        "needs_review": False,
        "subject": "Your application",
    }
    return JobMessage(**(fields | changes))


def application(
    id: uuid.UUID, *messages: JobMessage, company: str = "Acme Robotics", **changes: Any
) -> JobApplication:
    fields: dict[str, Any] = {"role": "ML Engineer", "needs_review": False}
    return JobApplication(id=id, company=company, messages=messages, **(fields | changes))


def report(*applications: JobApplication, loose: tuple[JobMessage, ...] = (), **changes: Any):
    settings: dict[str, Any] = {"now": NOW, "no_response_days": 21, "unread": 0}
    return report_of(applications, loose, **(settings | changes))


def acme() -> JobApplication:
    return application(
        ACME,
        message(
            JobEvent.APPLICATION_SENT,
            10,
            cv_file="CV_Engineer.pdf",
            mailbox_id="personal_icloud",
            location="London",
        ),
        message(
            JobEvent.APPLICATION_CONFIRMATION,
            9.9,
            link="https://jobs.acme.example/status/1",
            source="Workday",
            reference="REQ-77",
        ),
        message(
            JobEvent.INTERVIEW_INVITE,
            4,
            next_step="Pick a time for a call",
            deadline=date(2026, 12, 15),
            contact="Kim Park",
        ),
    )


def sheet_rows(path: Path, sheet: str) -> list[dict[str, Any]]:
    rows = load_workbook(path)[sheet].iter_rows(values_only=True)
    head = [str(name) for name in next(rows)]
    return [dict(zip(head, row, strict=True)) for row in rows]


# -- the rows ---------------------------------------------------------------------------


def test_an_application_is_one_row_with_how_it_stands_today() -> None:
    (row,) = report(acme()).applications
    assert (row.id, row.company, row.role) == (str(ACME), "Acme Robotics", "ML Engineer")
    assert (row.status, row.responded, row.response) == (
        Status.INTERVIEW,
        True,
        JobEvent.INTERVIEW_INVITE,
    )
    assert (row.applied_on, row.last_news) == (date(2026, 12, 1), date(2026, 12, 7))
    assert (row.days_quiet, row.days_to_answer, row.messages) == (4, 6, 3)
    # The latest a message gave of each, whichever message that was.
    assert (row.next_step, row.deadline) == ("Pick a time for a call", date(2026, 12, 15))
    assert (row.link, row.source, row.reference) == (
        "https://jobs.acme.example/status/1",
        "Workday",
        "REQ-77",
    )
    assert (row.location, row.contact) == ("London", "Kim Park")
    # The mailbox he applied from, and the file he attached there.
    assert (row.applied_from, row.cv) == ("personal_icloud", "CV_Engineer.pdf")


def test_an_application_nobody_answered_goes_quiet_with_the_days() -> None:
    quiet = application(
        GLOBEX,
        message(JobEvent.APPLICATION_CONFIRMATION, 30, cv_file="not_his.pdf"),
        company="Globex",
    )
    (row,) = report(quiet).applications
    assert (row.status, row.responded, row.response) == (Status.NO_RESPONSE, False, None)
    assert (row.days_quiet, row.days_to_answer) == (30, None)
    # He applied on a website: the mailbox is the one the mail came to, and a file
    # somebody else attached is no CV of his.
    assert (row.applied_from, row.cv) == ("personal_gmail", "")
    (patient,) = report(quiet, no_response_days=40).applications
    assert patient.status is Status.ACKNOWLEDGED


def test_the_days_are_the_days_of_the_owners_clock() -> None:
    late = datetime(2026, 6, 30, 23, 30, tzinfo=UTC)
    one = application(ACME, message(JobEvent.APPLICATION_SENT, 0, occurred_at=late))
    made = report(one, now=late + timedelta(minutes=10))
    # Half past eleven at night in UTC is the next day in London in summer.
    assert made.applications[0].applied_on == date(2026, 7, 1)
    assert made.timeline[0].at == datetime(2026, 7, 1, 0, 30)
    assert made.generated_at == datetime(2026, 7, 1, 0, 40)
    assert made.applications[0].days_quiet == 0


def test_the_latest_news_comes_first_and_approaches_stand_apart() -> None:
    old = application(GLOBEX, message(JobEvent.REJECTION, 20, company="Globex"), company="Globex")
    approach = message(
        JobEvent.RECRUITER_OUTREACH,
        2,
        company="Initech",
        contact="Sam Lee",
        link="https://initech.example/role",
    )
    made = report(old, acme(), loose=(approach,), unread=5)
    assert [row.company for row in made.applications] == ["Acme Robotics", "Globex"]
    assert [row.event for row in made.timeline] == [
        JobEvent.INTERVIEW_INVITE,
        JobEvent.APPLICATION_CONFIRMATION,
        JobEvent.APPLICATION_SENT,
        JobEvent.REJECTION,
    ]
    assert made.timeline[-1].sent_by_owner is False
    assert made.timeline[2].sent_by_owner is True
    (loose,) = made.approaches
    assert (loose.company, loose.contact, loose.link) == (
        "Initech",
        "Sam Lee",
        "https://initech.example/role",
    )
    assert (made.summary.approaches, made.summary.unread, made.summary.total) == (1, 5, 2)


def test_a_status_the_owner_set_is_the_rows_status_and_is_marked_as_his() -> None:
    """Some things never arrive by mail. What he said wins, and mail that came after he
    said it marks the row for him to look at again."""
    told = application(
        ACME,
        message(JobEvent.APPLICATION_CONFIRMATION, 3),
        owner_status=Status.REJECTED,
        owner_status_at=NOW - timedelta(days=2),
    )
    (row,) = report(told).applications
    assert (row.status, row.set_by_owner, row.needs_review) == (Status.REJECTED, True, False)

    after = application(
        GLOBEX,
        message(JobEvent.APPLICATION_CONFIRMATION, 3),
        message(JobEvent.INTERVIEW_INVITE, 1),
        company="Globex",
        owner_status=Status.REJECTED,
        owner_status_at=NOW - timedelta(days=2),
    )
    (later,) = report(after).applications
    assert (later.status, later.set_by_owner, later.needs_review) == (Status.REJECTED, True, True)
    # Without a word from him the messages decide, as before.
    (plain,) = report(application(ACME, message(JobEvent.INTERVIEW_INVITE, 1))).applications
    assert (plain.status, plain.set_by_owner) == (Status.INTERVIEW, False)


def test_an_application_or_a_message_marked_to_check_is_marked_in_its_row() -> None:
    marked = application(ACME, message(JobEvent.APPLICATION_SENT, 1), needs_review=True)
    doubtful = application(
        GLOBEX, message(JobEvent.APPLICATION_SENT, 1, needs_review=True), company="Globex"
    )
    sure = application(uuid.UUID(int=3), message(JobEvent.APPLICATION_SENT, 1), company="Hooli")
    made = report(marked, doubtful, sure)
    assert sorted((row.company, row.needs_review) for row in made.applications) == [
        ("Acme Robotics", True),
        ("Globex", True),
        ("Hooli", False),
    ]
    assert made.summary.needs_review == 2


@pytest.mark.parametrize(
    "link",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "mailto:someone@attacker.example",
        '=HYPERLINK("https://attacker.example")',
        "https://attacker.example/a b",
        "see https://attacker.example",
        "",
    ],
)
def test_only_a_web_address_is_shown_as_a_link(link: str) -> None:
    assert shown_link(link) == ""
    one = application(
        ACME,
        message(JobEvent.APPLICATION_CONFIRMATION, 3, link="https://jobs.acme.example/1"),
        message(JobEvent.INTERVIEW_INVITE, 1, link=link),
    )
    made = report(one)
    # What is no web address is left out, and the latest that is one stands.
    assert made.applications[0].link == "https://jobs.acme.example/1"
    assert made.timeline[0].link == ""


def test_text_for_a_cell_is_one_line_without_hidden_characters() -> None:
    hidden = "".join(chr(code) for code in (0, 7, 0x1B, 0x7F, 0x85, 0x200B, 0x202E, 0x2028, 0x2066))
    assert cell_text(f"Acme{hidden}Ltd\r\n\tLondon ") == "Acme Ltd London"
    assert cell_text(None) == ""
    assert len(cell_text("x" * (MAX_CELL_CHARS + 50))) == MAX_CELL_CHARS
    assert shown_link("https://jobs.acme.example/a?b=1&c=2#d") == (
        "https://jobs.acme.example/a?b=1&c=2#d"
    )
    assert shown_link("HTTP://jobs.acme.example/") == "HTTP://jobs.acme.example/"


def test_the_figures_count_an_answer_and_not_a_confirmation() -> None:
    made = report(
        acme(),
        application(
            GLOBEX,
            message(JobEvent.APPLICATION_SENT, 40),
            message(JobEvent.REJECTION, 30),
            company="Globex",
        ),
        application(
            uuid.UUID(int=3), message(JobEvent.APPLICATION_CONFIRMATION, 5), company="Hooli"
        ),
        application(
            uuid.UUID(int=4), message(JobEvent.APPLICATION_CONFIRMATION, 60), company="Umbrella"
        ),
    )
    figures = made.summary
    assert (figures.total, figures.answered, figures.response_rate) == (4, 2, 0.5)
    # Six days to the invitation and ten to the rejection.
    assert figures.average_days_to_answer == 8.0
    assert dict(figures.by_status) == {
        Status.APPLIED: 0,
        Status.ACKNOWLEDGED: 1,
        Status.ASSESSMENT: 0,
        Status.INTERVIEW: 1,
        Status.OFFER: 0,
        Status.REJECTED: 1,
        Status.NO_RESPONSE: 1,
    }
    assert [(m.month, m.applied, m.answered) for m in figures.by_month] == [
        ("2026-10", 1, 0),
        ("2026-11", 1, 1),
        ("2026-12", 2, 1),
    ]
    empty = summarise((), approaches=0, unread=0)
    assert (empty.total, empty.response_rate, empty.average_days_to_answer) == (0, None, None)
    assert empty.by_month == ()


def test_a_report_is_the_same_report_until_something_in_it_or_the_day_changes() -> None:
    first = report(acme())
    assert fingerprint(report(acme(), now=NOW + timedelta(hours=3))) == fingerprint(first)
    assert fingerprint(report(acme(), now=NOW + timedelta(days=1))) != fingerprint(first)
    # With no application there are no days to count, and the day changes nothing.
    assert fingerprint(report(now=NOW + timedelta(days=1))) == fingerprint(report())
    assert fingerprint(report(acme(), unread=1)) != fingerprint(first)
    more = application(ACME, *acme().messages, message(JobEvent.OFFER, 0.1))
    assert fingerprint(report(more)) != fingerprint(first)


# -- the file ---------------------------------------------------------------------------

HOSTILE = (
    '=HYPERLINK("https://attacker.example","Click")',
    "+SUM(1,2)",
    "-2+3",
    "@SUM(A1)",
    "=cmd|' /C calc'!A0",
    "\t=1+1",
    "\r=1+1",
)


def hostile_report() -> Report:
    messages = [
        message(
            JobEvent.APPLICATION_CONFIRMATION,
            index + 1,
            company=text,
            role=text,
            location=text,
            source=text,
            contact=text,
            reference=text,
            next_step=text,
            subject=text,
            link=text,
            cv_file=text,
            sent_by_owner=True,
        )
        for index, text in enumerate(HOSTILE)
    ]
    applications = [
        application(uuid.UUID(int=index + 10), one, company=one.company, role=one.role)
        for index, one in enumerate(messages)
    ]
    return report(*applications, loose=tuple(messages))


def test_text_out_of_mail_is_text_in_the_file_whatever_it_begins_with(tmp_path: Path) -> None:
    assert write(hostile_report(), tmp_path) is True
    book = load_workbook(tmp_path / FILE_NAME)
    assert book.sheetnames == [APPLICATIONS, TIMELINE, APPROACHES, SUMMARY]
    seen = set[str]()
    for sheet in book:
        assert not sheet.merged_cells.ranges
        for row in sheet.iter_rows():
            for cell in row:
                # No formula anywhere, and nothing to click.
                assert cell.data_type != "f", (sheet.title, cell.coordinate)
                assert cell.hyperlink is None
                if isinstance(cell.value, str):
                    assert cell.data_type == "s"
                    seen.add(cell.value)
    # Each is there as the characters it is. What began with a tab or a line break
    # begins with the sign after it, and is text all the same.
    assert {text.strip() for text in HOSTILE} <= seen
    # The same with formulas worked out: not one cell changes.
    worked_out = load_workbook(tmp_path / FILE_NAME, data_only=True)
    assert {text.strip() for text in HOSTILE} <= {
        str(cell.value) for sheet in worked_out for row in sheet.iter_rows() for cell in row
    }


def test_the_file_holds_the_applications_the_messages_and_the_figures(tmp_path: Path) -> None:
    approach = message(JobEvent.RECRUITER_OUTREACH, 2, company="Initech", contact="Sam Lee")
    quiet = application(GLOBEX, message(JobEvent.APPLICATION_CONFIRMATION, 30), company="", role="")
    write(report(acme(), quiet, loose=(approach,), unread=3), tmp_path)
    first, second = sheet_rows(tmp_path / FILE_NAME, APPLICATIONS)
    assert first == {
        "Company": "Acme Robotics",
        "Role": "ML Engineer",
        "Status": "Interview",
        "Answered": "Yes",
        "Their answer": "Interview",
        "Applied on": datetime(2026, 12, 1),
        "Last news": datetime(2026, 12, 7),
        "Days since last news": 4,
        "Days to first answer": 6,
        "Next step": "Pick a time for a call",
        "Deadline": datetime(2026, 12, 15),
        "Tracking link": "https://jobs.acme.example/status/1",
        "Location": "London",
        "Source": "Workday",
        "Contact": "Kim Park",
        "Reference": "REQ-77",
        "Applied from": "personal_icloud",
        "Messages": 3,
        CV: "CV_Engineer.pdf",
        NOTES: None,
        "Check": None,
        ID: str(ACME),
    }
    assert (second["Company"], second["Role"]) == ("(no company named)", "(no role named)")
    assert (second["Status"], second["Answered"], second["Their answer"]) == (
        "No response",
        "No",
        None,
    )
    assert (second["Days to first answer"], second["Deadline"]) == (None, None)

    timeline = sheet_rows(tmp_path / FILE_NAME, TIMELINE)
    assert [(row["What"], row["Direction"]) for row in timeline] == [
        ("Interview", "Received"),
        ("Confirmation of receipt", "Received"),
        ("Application sent", "Sent by me"),
        ("Confirmation of receipt", "Received"),
    ]
    assert timeline[0]["When"] == datetime(2026, 12, 7, 10, 0)
    assert (timeline[0]["Subject"], timeline[0]["Mailbox"]) == (
        "Your application",
        "personal_gmail",
    )
    (loose,) = sheet_rows(tmp_path / FILE_NAME, APPROACHES)
    assert (loose["What"], loose["Company"], loose["Contact"]) == (
        "Approach from a recruiter",
        "Initech",
        "Sam Lee",
    )

    summary = load_workbook(tmp_path / FILE_NAME)[SUMMARY]
    figures = {row[0]: row[1:] for row in summary.iter_rows(values_only=True) if row[0]}
    assert figures["Written on"][0] == datetime(2026, 12, 11, 10, 0)
    assert figures["Applications"][0] == 2
    assert figures["Answered by the employer"][0] == 1
    assert figures["Not answered"][0] == 1
    assert figures["Response rate"][0] == 0.5
    assert figures["Average days to the first answer"][0] == 6
    assert figures["Approaches from recruiters"][0] == 1
    assert figures["Messages not read yet"][0] == 3
    assert figures["To check by hand"][0] == 0
    assert (figures["Interview"][0], figures["No response"][0], figures["Offer"][0]) == (1, 1, 0)
    assert figures["2026-11"] == (1, 0)
    assert figures["2026-12"] == (1, 1)
    # Dates are dates a person can sort and filter by, and the head stays in sight.
    book = load_workbook(tmp_path / FILE_NAME)
    assert book[APPLICATIONS]["F2"].number_format == "yyyy-mm-dd"
    assert book[TIMELINE]["A2"].number_format == "yyyy-mm-dd hh:mm"
    assert summary["B5"].number_format == "0%"
    for name in (APPLICATIONS, TIMELINE, APPROACHES):
        assert book[name].freeze_panes == "A2"
        assert book[name].auto_filter.ref.startswith("A1:")
        assert book[name]["A1"].font.bold is True
        # Printed, it is one page wide however many columns it has.
        assert book[name].page_setup.orientation == "landscape"
        fit = book[name].sheet_properties.pageSetUpPr
        assert fit is not None
        assert fit.fitToPage is True
        assert (book[name].page_setup.fitToWidth, book[name].page_setup.fitToHeight) == (1, 0)


def test_a_row_that_was_not_cleaned_is_cleaned_when_it_is_written() -> None:
    made = report(acme())
    raw = "Acme" + chr(7) + chr(0x202E) + "=Ltd"
    dirty = replace(made, applications=(replace(made.applications[0], company=raw),))
    # The writer does not count on whoever made the rows.
    sheet = render(dirty, Kept())[APPLICATIONS]
    assert (sheet["A2"].value, sheet["A2"].data_type) == ("Acme =Ltd", "s")


def test_a_report_without_applications_is_still_a_report(tmp_path: Path) -> None:
    assert write(report(), tmp_path) is True
    assert sheet_rows(tmp_path / FILE_NAME, APPLICATIONS) == []
    summary = load_workbook(tmp_path / FILE_NAME)[SUMMARY]
    figures = {row[0]: row[1] for row in summary.iter_rows(values_only=True) if row[0]}
    assert (figures["Applications"], figures["Response rate"]) == (0, None)
    assert figures["Average days to the first answer"] is None


def owner_writes(path: Path, id: uuid.UUID, **cells: str) -> None:
    """The owner types into his columns and saves, as Excel would."""
    book = load_workbook(path)
    sheet = book[APPLICATIONS]
    head = [cell.value for cell in sheet[1]]
    line = next(row for row in sheet.iter_rows(min_row=2) if row[head.index(ID)].value == str(id))
    for name, text in cells.items():
        cell = cast(Cell, line[head.index(name)])
        # Typed after an apostrophe, a text that begins with a sign stays text in Excel.
        cell.value, cell.data_type = text, "s"
    # Excel keeps none of what this system noted in the file's properties.
    book.properties.identifier = None
    book.save(path)


def test_what_the_owner_wrote_survives_every_rewriting(tmp_path: Path) -> None:
    path = tmp_path / FILE_NAME
    quiet = application(GLOBEX, message(JobEvent.APPLICATION_SENT, 3), company="Globex")
    write(report(acme(), quiet), tmp_path)
    owner_writes(path, ACME, **{NOTES: "Kim was friendly. Ask about the team.", CV: "cv_v7.pdf"})
    owner_writes(path, GLOBEX, **{NOTES: "=referral from Ana", CV: "cv_short.pdf"})
    # And a formula he typed, which this code cannot work out.
    typed = load_workbook(path)
    typed[APPLICATIONS]["T2"] = '=HYPERLINK("https://drive.example/cv","my CV")'
    assert typed[APPLICATIONS]["T2"].data_type == "f"
    assert typed[APPLICATIONS]["V2"].value == str(GLOBEX)
    typed.save(path)
    # It is kept as he typed it, and not as the nothing an unworked formula comes to.
    assert read_kept(path).notes[str(GLOBEX)] == '=HYPERLINK("https://drive.example/cv","my CV")'
    owner_writes(path, GLOBEX, **{NOTES: "=referral from Ana"})

    # News for one of them, and the other moves down the sheet.
    news = application(GLOBEX, *quiet.messages, message(JobEvent.OFFER, 0.1), company="Globex")
    assert write(report(acme(), news), tmp_path) is True
    by_id = {row[ID]: row for row in sheet_rows(path, APPLICATIONS)}
    assert [row["Company"] for row in sheet_rows(path, APPLICATIONS)] == ["Globex", "Acme Robotics"]
    # His file name stands over the one found in his mail.
    assert (by_id[str(ACME)][NOTES], by_id[str(ACME)][CV]) == (
        "Kim was friendly. Ask about the team.",
        "cv_v7.pdf",
    )
    assert (by_id[str(GLOBEX)][NOTES], by_id[str(GLOBEX)][CV], by_id[str(GLOBEX)]["Status"]) == (
        "=referral from Ana",
        "cv_short.pdf",
        "Offer",
    )
    # What he wrote is text too.
    sheet = load_workbook(path)[APPLICATIONS]
    assert all(cell.data_type != "f" for row in sheet.iter_rows() for cell in row)
    # And again, with nothing typed in between.
    more = application(ACME, *acme().messages, message(JobEvent.REJECTION, 0.1))
    write(report(more, news), tmp_path)
    by_id = {row[ID]: row for row in sheet_rows(path, APPLICATIONS)}
    assert (by_id[str(ACME)][NOTES], by_id[str(ACME)]["Status"]) == (
        "Kim was friendly. Ask about the team.",
        "Rejected",
    )
    assert by_id[str(GLOBEX)][CV] == "cv_short.pdf"


def test_a_report_with_nothing_new_is_not_written_again(tmp_path: Path) -> None:
    path = tmp_path / FILE_NAME
    assert write(report(acme()), tmp_path) is True
    before = path.read_bytes()
    os.utime(path, (1, 1))
    assert write(report(acme(), now=NOW + timedelta(hours=2)), tmp_path) is False
    assert (path.read_bytes(), path.stat().st_mtime) == (before, 1)
    # The next day the days have changed, and so has the report.
    assert write(report(acme(), now=NOW + timedelta(days=1)), tmp_path) is True
    (row,) = sheet_rows(path, APPLICATIONS)
    assert row["Days since last news"] == 5
    # Nothing is left next to it.
    assert [file.name for file in tmp_path.iterdir()] == [FILE_NAME]


def test_a_file_that_is_open_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / FILE_NAME
    write(report(acme()), tmp_path)
    before = path.read_bytes()
    news = report(application(ACME, *acme().messages, message(JobEvent.OFFER, 0.1)))
    # Excel keeps a file of this name next to a workbook it has open.
    marker = open_marker(path)
    assert marker.name == f"~${FILE_NAME}"
    marker.write_bytes(b"")
    with pytest.raises(ReportInUseError):
        write(news, tmp_path)
    assert path.read_bytes() == before
    assert sorted(file.name for file in tmp_path.iterdir()) == [FILE_NAME, marker.name]
    # A report that says the same is no reason to complain about an open file.
    assert write(report(acme()), tmp_path) is False
    marker.unlink()

    # Or the system refuses to replace it.
    def refuse(source: Any, target: Any) -> None:
        raise PermissionError("the file is in use")

    monkeypatch.setattr(job_workbook.os, "replace", refuse)
    with pytest.raises(ReportInUseError):
        write(news, tmp_path)
    assert path.read_bytes() == before
    assert [file.name for file in tmp_path.iterdir()] == [FILE_NAME]
    monkeypatch.undo()
    assert write(news, tmp_path) is True
    assert sheet_rows(path, APPLICATIONS)[0]["Status"] == "Offer"


def test_a_folder_that_cannot_be_written_into_is_reported_as_that(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Workbook, filename: Any) -> None:
        raise PermissionError("read-only file system")

    monkeypatch.setattr(Workbook, "save", refuse)
    with pytest.raises(FolderNotWritableError):
        write(report(acme()), tmp_path)
    assert list(tmp_path.iterdir()) == []


def foreign_workbook(path: Path, head: tuple[str, ...], sheet: str = APPLICATIONS) -> None:
    book = Workbook()
    book.create_sheet(sheet).append(head)
    book.save(path)


def test_a_file_that_is_no_report_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / FILE_NAME
    made = report(acme())

    def refused() -> bytes:
        before = path.read_bytes()
        with pytest.raises(UnreadableReportError):
            write(made, tmp_path)
        assert path.read_bytes() == before
        assert [file.name for file in tmp_path.iterdir()] == [FILE_NAME]
        return before

    path.write_bytes(b"not a workbook at all")
    refused()
    path.write_bytes(b"PK\x03\x04 cut short")
    refused()
    # A workbook of his own that happens to have the name.
    foreign_workbook(path, ("Company", "Salary"))
    refused()
    foreign_workbook(path, (ID, NOTES, CV), sheet="Budget")
    refused()
    foreign_workbook(path, (ID, NOTES))
    refused()
    # A real report, and far bigger than any this code writes.
    path.unlink()
    write(made, tmp_path)
    monkeypatch.setattr(job_workbook, "MAX_FILE_BYTES", path.stat().st_size - 1)
    refused()
    monkeypatch.undo()
    assert read_kept(path).fingerprint == fingerprint(made)
    # A folder of that name.
    path.unlink()
    path.mkdir()
    with pytest.raises(UnreadableReportError):
        write(made, tmp_path)
    assert path.is_dir()


def test_the_owners_cells_are_read_by_the_id_of_the_application(tmp_path: Path) -> None:
    path = tmp_path / FILE_NAME
    assert read_kept(path) == Kept()
    book = Workbook()
    sheet = book.create_sheet(APPLICATIONS)
    # His own order of columns, a column of his own, and rows this system knows nothing of.
    sheet.append(("Mine", NOTES, ID, CV))
    sheet.append(("x", "  call  them\n back ", str(ACME), None))
    sheet.append(("x", None, str(GLOBEX), 42))
    sheet.append(("x", "a note without an application", None, "lost.pdf"))
    sheet.append((None, None, None, None))
    book.save(path)
    kept = read_kept(path)
    assert kept == Kept({str(ACME): "call them back"}, {str(GLOBEX): "42"}, None)
    # What the file held of his goes into the next one, and what he never wrote does not.
    rendered = render(report(acme()), kept)
    head = [cell.value for cell in rendered[APPLICATIONS][1]]
    line = [cell.value for cell in rendered[APPLICATIONS][2]]
    assert (line[head.index(NOTES)], line[head.index(CV)]) == ("call them back", "CV_Engineer.pdf")
    assert rendered.properties.identifier == fingerprint(report(acme()))


# The report as a file to send (docs/CONVERSATION.md)


def rows_of(content: bytes, sheet: str = APPLICATIONS) -> list[dict[str, Any]]:
    rows = load_workbook(io.BytesIO(content))[sheet].iter_rows(values_only=True)
    head = [str(name) for name in next(rows)]
    return [dict(zip(head, row, strict=True)) for row in rows]


def test_the_report_to_send_is_made_from_the_record_and_written_nowhere(tmp_path: Path) -> None:
    sent = rendered(report(acme()), tmp_path)
    assert [row["Company"] for row in rows_of(sent)] == ["Acme Robotics"]
    assert list(tmp_path.iterdir()) == []
    # With no folder at all it is the same report.
    assert [row["Company"] for row in rows_of(rendered(report(acme()), None))] == ["Acme Robotics"]


def test_the_report_to_send_is_up_to_date_while_the_owners_file_is_open(tmp_path: Path) -> None:
    """He left it open in Excel and asks for it from his telephone. The file of his folder
    cannot be replaced then, and what he is sent must not be the old one."""
    path = tmp_path / FILE_NAME
    write(report(acme()), tmp_path)
    owner_writes(path, ACME, **{NOTES: "Kim was friendly."})
    open_marker(path).write_bytes(b"")
    before = path.read_bytes()
    news = report(application(ACME, *acme().messages, message(JobEvent.OFFER, 0.1)))
    (row,) = rows_of(rendered(news, tmp_path))
    # The news of today, and his own note as he last saved it.
    assert (row["Status"], row[NOTES]) == ("Offer", "Kim was friendly.")
    assert path.read_bytes() == before


def test_a_file_in_his_folder_that_cannot_be_read_does_not_stop_the_report(tmp_path: Path) -> None:
    (tmp_path / FILE_NAME).write_bytes(b"not a workbook")
    (row,) = rows_of(rendered(report(acme()), tmp_path))
    assert (row["Company"], row[NOTES]) == ("Acme Robotics", None)


def test_text_out_of_mail_is_text_in_the_file_that_is_sent_too() -> None:
    sheet = load_workbook(io.BytesIO(rendered(hostile_report(), None)))[APPLICATIONS]
    assert all(cell.data_type != "f" for row in sheet.iter_rows() for cell in row)
