"""The owner's job applications as an Excel file (SPEC 5.4, stage 6; G8).

Every cell that holds text holds it as text: a company called `=HYPERLINK(...)` is shown
as those characters and works nothing out. A link is the address written out, and not
something to click. The figures are worked out by code before the file is written, so
the file holds no formula at all.

The owner writes in two columns, `My notes` and `CV`. They are read out of the file
that is there and put back into the one that replaces it.
"""

import contextlib
import io
import os
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import cast
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.properties import PageSetupProperties
from openpyxl.worksheet.worksheet import Worksheet

from core.jobs.reading import JobEvent
from core.jobs.report import MessageRow, Report, cell_text, fingerprint
from core.jobs.track import Status

FILE_NAME = "job_applications.xlsx"
MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
APPLICATIONS = "Applications"
TIMELINE = "Timeline"
APPROACHES = "Approaches"
SUMMARY = "Summary"
ID = "Id"
NOTES = "My notes"
CV = "CV"
# A file bigger than this is not one this code wrote.
MAX_FILE_BYTES = 20 * 1024 * 1024
DAY_FORMAT = "yyyy-mm-dd"
TIME_FORMAT = "yyyy-mm-dd hh:mm"
SHARE_FORMAT = "0%"

STATUS_WORDS = {
    Status.APPLIED: "Applied",
    Status.ACKNOWLEDGED: "Received by them",
    Status.ASSESSMENT: "Assessment",
    Status.INTERVIEW: "Interview",
    Status.OFFER: "Offer",
    Status.REJECTED: "Rejected",
    Status.NO_RESPONSE: "No response",
}
EVENT_WORDS = {
    JobEvent.APPLICATION_SENT: "Application sent",
    JobEvent.APPLICATION_CONFIRMATION: "Confirmation of receipt",
    JobEvent.ASSESSMENT: "Assessment",
    JobEvent.INTERVIEW_INVITE: "Interview",
    JobEvent.OFFER: "Offer",
    JobEvent.REJECTION: "Rejection",
    JobEvent.RECRUITER_OUTREACH: "Approach from a recruiter",
    JobEvent.OTHER: "Other",
}
_STATUS_FILL = {
    Status.APPLIED: "DDEBF7",
    Status.ACKNOWLEDGED: "DDEBF7",
    Status.ASSESSMENT: "FFF2CC",
    Status.INTERVIEW: "FFE699",
    Status.OFFER: "C6E0B4",
    Status.REJECTED: "F8CBAD",
    Status.NO_RESPONSE: "E7E6E6",
}
_HEAD_FILL = PatternFill("solid", start_color="1F3864")
_HEAD_FONT = Font(bold=True, color="FFFFFF")
_OWN_FILL = PatternFill("solid", start_color="E2EFDA")
_WIDTHS = {
    "Company": 26,
    "Role": 34,
    "Status": 24,
    "Next step": 40,
    "Tracking link": 46,
    "Link": 46,
    "Subject": 44,
    NOTES: 40,
    CV: 28,
    ID: 38,
}
_DEFAULT_WIDTH = 16

_APPLICATION_HEAD = (
    "Company",
    "Role",
    "Status",
    "Answered",
    "Their answer",
    "Applied on",
    "Last news",
    "Days since last news",
    "Days to first answer",
    "Next step",
    "Deadline",
    "Tracking link",
    "Location",
    "Source",
    "Contact",
    "Reference",
    "Applied from",
    "Messages",
    CV,
    NOTES,
    "Check",
    ID,
)
_MESSAGE_HEAD = (
    "When",
    "Company",
    "Role",
    "What",
    "Direction",
    "Subject",
    "Mailbox",
    "Next step",
    "Link",
    "Contact",
    "Source",
)


class UnreadableReportError(Exception):
    """A file stands where the report goes, and it is not a report this code can read.
    It is left as it is."""


class ReportInUseError(Exception):
    """The file could not be replaced: a program holds it open."""


class FolderNotWritableError(Exception):
    """Nothing can be written into the folder of the report."""


@dataclass(frozen=True)
class Kept:
    """What the file that is there holds of the owner's, by the id of the application."""

    notes: dict[str, str] = field(default_factory=dict[str, str])
    cv: dict[str, str] = field(default_factory=dict[str, str])
    fingerprint: str | None = None


def open_marker(path: Path) -> Path:
    """The file Excel keeps next to a workbook while it has it open."""
    return path.with_name(f"~${path.name}")


def read_kept(path: Path) -> Kept:
    """The owner's own cells out of the report that is there. An empty `Kept` if there
    is no file yet."""
    if not path.exists():
        return Kept()
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            raise UnreadableReportError
        # Formulas as he typed them, not what they came to: a workbook does not always
        # hold that, and his cell would read as empty.
        book = load_workbook(path)
    except (OSError, BadZipFile, InvalidFileException, KeyError, ValueError) as error:
        raise UnreadableReportError from error
    if APPLICATIONS not in book.sheetnames:
        raise UnreadableReportError
    rows = book[APPLICATIONS].iter_rows(values_only=True)
    head = [str(name) if name is not None else "" for name in next(rows, ())]
    if not {ID, NOTES, CV} <= set(head):
        raise UnreadableReportError
    at_id, at_notes, at_cv = head.index(ID), head.index(NOTES), head.index(CV)
    notes: dict[str, str] = {}
    cv: dict[str, str] = {}
    for row in rows:
        key = cell_text(_written(row[at_id]))
        if not key:
            continue
        if note := cell_text(_written(row[at_notes])):
            notes[key] = note
        if file := cell_text(_written(row[at_cv])):
            cv[key] = file
    return Kept(notes, cv, book.properties.identifier or None)


def _written(value: object) -> str:
    return "" if value is None else str(value)


def _text(cell: Cell, value: str) -> None:
    """Text as text, whatever it begins with (G8)."""
    cell.value = cell_text(value)
    cell.data_type = "s"


def _put(sheet: Worksheet, row: int, column: int, value: object) -> Cell:
    # No cell of these sheets is merged with another.
    cell = cast(Cell, sheet.cell(row=row, column=column))
    if isinstance(value, bool):
        _text(cell, "Yes" if value else "No")
    elif isinstance(value, datetime):
        cell.value = value
        cell.number_format = TIME_FORMAT
    elif isinstance(value, date):
        cell.value = value
        cell.number_format = DAY_FORMAT
    elif isinstance(value, int | float):
        cell.value = value
    elif value is not None:
        _text(cell, str(value))
    return cell


def _head(sheet: Worksheet, names: tuple[str, ...]) -> None:
    for column, name in enumerate(names, start=1):
        cell = _put(sheet, 1, column, name)
        cell.fill, cell.font = _HEAD_FILL, _HEAD_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        letter = get_column_letter(column)
        sheet.column_dimensions[letter].width = _WIDTHS.get(name, _DEFAULT_WIDTH)
    sheet.freeze_panes = "A2"
    # Printed, a sheet is one page wide.
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(names))}1"


def _applications(sheet: Worksheet, report: Report, kept: Kept) -> None:
    _head(sheet, _APPLICATION_HEAD)
    own = {_APPLICATION_HEAD.index(NOTES) + 1, _APPLICATION_HEAD.index(CV) + 1}
    at_status = _APPLICATION_HEAD.index("Status") + 1
    for line, row in enumerate(report.applications, start=2):
        values = (
            row.company or "(no company named)",
            row.role or "(no role named)",
            STATUS_WORDS[row.status] + (" (you said so)" if row.set_by_owner else ""),
            row.responded,
            EVENT_WORDS[row.response] if row.response else "",
            row.applied_on,
            row.last_news,
            row.days_quiet,
            row.days_to_answer,
            row.next_step,
            row.deadline,
            row.link,
            row.location,
            row.source,
            row.contact,
            row.reference,
            row.applied_from,
            row.messages,
            # What the owner wrote stands. The name found in his mail fills an empty cell.
            kept.cv.get(row.id) or row.cv,
            kept.notes.get(row.id, ""),
            "Check" if row.needs_review else "",
            row.id,
        )
        for column, value in enumerate(values, start=1):
            cell = _put(sheet, line, column, value)
            if column in own:
                cell.fill = _OWN_FILL
            elif column == at_status:
                cell.fill = PatternFill("solid", start_color=_STATUS_FILL[row.status])


def _messages(sheet: Worksheet, rows: tuple[MessageRow, ...]) -> None:
    _head(sheet, _MESSAGE_HEAD)
    for line, row in enumerate(rows, start=2):
        values = (
            row.at,
            row.company,
            row.role,
            EVENT_WORDS[row.event],
            "Sent by me" if row.sent_by_owner else "Received",
            row.subject,
            row.mailbox,
            row.next_step,
            row.link,
            row.contact,
            row.source,
        )
        for column, value in enumerate(values, start=1):
            _put(sheet, line, column, value)


def _summary(sheet: Worksheet, report: Report) -> None:
    figures = report.summary
    average = figures.average_days_to_answer
    average = None if average is None else round(average, 1)
    lines: list[tuple[str, object]] = [
        ("Written on", report.generated_at),
        ("Applications", figures.total),
        ("Answered by the employer", figures.answered),
        ("Not answered", figures.total - figures.answered),
        ("Response rate", figures.response_rate),
        ("Average days to the first answer", average),
        ("To check by hand", figures.needs_review),
        ("Approaches from recruiters", figures.approaches),
        ("Messages not read yet", figures.unread),
    ]
    line = 1
    for label, value in lines:
        _put(sheet, line, 1, label).font = Font(bold=True)
        cell = _put(sheet, line, 2, value)
        if label == "Response rate":
            cell.number_format = SHARE_FORMAT
        line += 1
    line += 1
    for column, name in enumerate(("Status", "Applications"), start=1):
        cell = _put(sheet, line, column, name)
        cell.fill, cell.font = _HEAD_FILL, _HEAD_FONT
    for status, count in figures.by_status:
        line += 1
        _put(sheet, line, 1, STATUS_WORDS[status])
        _put(sheet, line, 2, count)
    line += 2
    for column, name in enumerate(("Month", "Applied", "Answered"), start=1):
        cell = _put(sheet, line, column, name)
        cell.fill, cell.font = _HEAD_FILL, _HEAD_FONT
    for month in figures.by_month:
        line += 1
        _put(sheet, line, 1, month.month)
        _put(sheet, line, 2, month.applied)
        _put(sheet, line, 3, month.answered)
    sheet.column_dimensions["A"].width = 34
    sheet.column_dimensions["B"].width = 18
    sheet.column_dimensions["C"].width = 12


def render(report: Report, kept: Kept) -> Workbook:
    """The report as a workbook, with the owner's own cells put back."""
    book = Workbook()
    # The sheet a new workbook comes with makes way for the four of the report.
    del book[book.sheetnames[0]]
    _applications(book.create_sheet(APPLICATIONS), report, kept)
    _messages(book.create_sheet(TIMELINE), report.timeline)
    _messages(book.create_sheet(APPROACHES), report.approaches)
    _summary(book.create_sheet(SUMMARY), report)
    book.properties.title = "Job applications"
    book.properties.creator = "agent-factory"
    # How the next writing knows whether anything is new.
    book.properties.identifier = fingerprint(report)
    return book


def rendered(report: Report, folder: Path | None) -> bytes:
    """The report as the bytes of a workbook, for sending it to the owner when he asks.

    Made from the record as it stands and written nowhere, so it is up to date whether or
    not a program has the file of his folder open. His own cells are taken from that
    file as it was last saved. If it is not there or cannot be read, they are left empty
    rather than the report not being made.
    """
    kept = Kept()
    if folder is not None:
        with contextlib.suppress(UnreadableReportError):
            kept = read_kept(folder / FILE_NAME)
    out = io.BytesIO()
    render(report, kept).save(out)
    return out.getvalue()


def write(report: Report, folder: Path) -> bool:
    """Put the report into `folder`, in place of the one that is there. True if a file
    was written, False if the one that is there says the same already.

    The file that is there is never left half written: the new one is written next to
    it and takes its place in one step.
    """
    path = folder / FILE_NAME
    kept = read_kept(path)
    if kept.fingerprint == fingerprint(report):
        return False
    if open_marker(path).exists():
        # Excel has it open. Replacing it under Excel would lose what he is typing.
        raise ReportInUseError
    fresh = folder / f".{FILE_NAME}.{uuid.uuid4().hex}.tmp"
    try:
        try:
            render(report, kept).save(fresh)
        except OSError as error:
            raise FolderNotWritableError from error
        try:
            os.replace(fresh, path)
        except OSError as error:
            raise ReportInUseError from error
    finally:
        with contextlib.suppress(OSError):
            fresh.unlink(missing_ok=True)
    return True
