"""What the gateway, the workflows and the activities send each other for the job
applications tracker (SPEC 5.4, PLAN M6). Plain data: it is stored in a workflow's
history, in the space's own Temporal namespace. A brief carries one message. Nothing here
carries a token or a password."""

from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from apps.worker.mail_triage_messages import TriageOutcome
from core.domain.mail import MAILBOX_ID_PATTERN
from core.domain.space import Space
from core.jobs.reading import MAX_LINK_CHARS, MAX_NAME_CHARS, MAX_STEP_CHARS, JobEvent
from core.jobs.track import Status
from core.runtime.state import RunResult

JOBS_WORKFLOW = "JobTracker"
JOBS_LIST_WORKFLOW = "JobTrackerListed"
JOBS_SCAN = "af.jobs_scan"
JOBS_PENDING = "af.jobs_pending"
JOBS_STORE = "af.jobs_store"
JOBS_LIST = "af.jobs_list"
JOBS_REPORT_WORKFLOW = "JobTrackerReported"
JOBS_REPORT = "af.jobs_report"
JOBS_SET_STATUS_WORKFLOW = "JobApplicationStatusSet"
JOBS_SET_STATUS = "af.jobs_set_status"
JOBS_MERGE_WORKFLOW = "JobApplicationsMerged"
JOBS_MERGE = "af.jobs_merge"
# The most applications one call joins, and the most groups it reports.
MAX_MERGED = 200
# How much of an application's id the owner types to name it. Eight is enough to tell
# apart the few hundred an owner has, and short enough to copy by hand.
ID_PREFIX_CHARS = 8

# The agent that reads, by the name of its folder in `agents/`.
READER_AGENT = "job_reader"
# Who the tasks of the tracker are asked by, in the task and in the audit log.
TRACKER_ACTOR = "job_tracker"
MAX_LISTED = 500
# The spaces that have a job tracker (SPEC 5.4): the job reader is the personal space's.
TRACKED_SPACES = frozenset({Space.PERSONAL})


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TrackMailbox(_Message):
    space: Space
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)


class JobsScanned(_Message):
    """How looking through the copy went: how many messages were looked at, and how
    many of them may be about an application."""

    outcome: TriageOutcome
    looked: int = Field(default=0, ge=0)
    found: int = Field(default=0, ge=0)


class StoreReading(_Message):
    space: Space
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    provider_id: str = Field(min_length=1, max_length=200)
    task_id: UUID
    # How the reader's run ended. None if the run itself could not be carried out.
    result: RunResult | None = None


class ReadingStored(_Message):
    # True if the message was read, False if no reading came. None if the message was
    # not waiting for this attempt any more.
    read: bool | None = None


class ReportOutcome(StrEnum):
    WRITTEN = "written"
    # The file that is there says the same already.
    UNCHANGED = "unchanged"
    # The owner has not switched the tracker on, or its file cannot be read.
    OFF = "off"
    # The worker was given no folder for the report, or cannot write into it.
    NO_FOLDER = "no_folder"
    # A program has the file open. It is written at the next start.
    IN_USE = "in_use"
    # A file stands in its place that is not a report. It is left as it is.
    UNREADABLE = "unreadable"
    FAILED = "failed"


class ReportWritten(_Message):
    outcome: ReportOutcome
    applications: int = Field(default=0, ge=0)


class JobsTracked(_Message):
    outcome: TriageOutcome
    looked: int = Field(default=0, ge=0)
    found: int = Field(default=0, ge=0)
    read: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    # How writing the owner's report went. None if it was not tried.
    report: ReportOutcome | None = None


class ListJobs(_Message):
    space: Space


class SetOutcome(StrEnum):
    OK = "ok"
    # No application begins with that, or more than one does.
    NOT_FOUND = "not_found"
    AMBIGUOUS = "ambiguous"
    # The space has no job tracker, or its file cannot be read.
    OFF = "off"


class SetJobStatus(_Message):
    space: Space
    # The start of the application's id, as the owner reads it off his list.
    id_prefix: str = Field(min_length=ID_PREFIX_CHARS, max_length=36, pattern=r"^[0-9a-fA-F-]+$")
    # What he says it is, or None to go back to what the messages say.
    status: Status | None = None


class JobStatusSet(_Message):
    outcome: SetOutcome
    # Which application it was, when exactly one begins with the prefix.
    application_id: UUID | None = None
    company: str = Field(default="", max_length=MAX_NAME_CHARS)
    role: str = Field(default="", max_length=MAX_NAME_CHARS)
    # How many applications begin with the prefix, when it was not exactly one.
    found: int = Field(default=0, ge=0)


class MergeApplications(_Message):
    space: Space
    # False only says what would be joined and changes nothing.
    apply: bool = False


class MergedGroup(_Message):
    """Applications of one employer and one job that are now read as the same.
    Company and role are a model's words about mail somebody else wrote."""

    company: str = Field(max_length=MAX_NAME_CHARS)
    role: str = Field(max_length=MAX_NAME_CHARS)
    # The application the messages end up on, and how many were joined into it.
    kept: UUID
    joined: int = Field(ge=1)
    messages: int = Field(ge=0)
    # Left alone: the owner set a status on more than one of them, and which he meant
    # is his to say.
    left_alone: bool = False


class ApplicationsMerged(_Message):
    outcome: SetOutcome
    # Whether anything was changed, or this only says what would be.
    applied: bool = False
    groups: tuple[MergedGroup, ...] = Field(default=(), max_length=MAX_MERGED)


class JobLine(_Message):
    """One application as the owner sees it. Company, role, link and next step are a
    model's words about mail somebody else wrote."""

    # The whole id. The owner names an application by the first ID_PREFIX_CHARS of it.
    id: UUID
    company: str = Field(max_length=MAX_NAME_CHARS)
    role: str = Field(max_length=MAX_NAME_CHARS)
    status: Status
    applied_at: AwareDatetime
    last_at: AwareDatetime
    responded: bool
    response: JobEvent | None = None
    link: str = Field(default="", max_length=MAX_LINK_CHARS)
    next_step: str = Field(default="", max_length=MAX_STEP_CHARS)
    needs_review: bool = False
    messages: int = Field(ge=1)
    # The status is what the owner said it is, not what the messages say.
    set_by_owner: bool = False
    # He said so, and mail about this application arrived afterwards.
    news_since: bool = False


class JobsListed(_Message):
    # False while the owner has not switched the tracker on, or its file cannot be read.
    enabled: bool
    # Messages that may be about an application and were not read yet.
    waiting: int = Field(default=0, ge=0)
    lines: tuple[JobLine, ...] = Field(default=(), max_length=MAX_LISTED)
