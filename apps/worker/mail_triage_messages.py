"""What the gateway, the workflows and the activities send each other for the triage of
mail (SPEC 5.2, PLAN M5b). Plain data: it is stored in a workflow's history.

A brief carries one message: who it is from, what it is called and the beginning of what
it says. It stays in the space's own Temporal namespace, where the model request made
from it is stored as well. Nothing here carries a token or a password."""

from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.mail import MAILBOX_ID_PATTERN
from core.domain.space import Space
from core.mail.reply import MAX_DRAFT_CHARS
from core.mail.triage import TriageState, Verdict
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult

TRIAGE_WORKFLOW = "MailTriage"
TRIAGE_LIST_WORKFLOW = "MailTriageListed"
TRIAGE_PENDING = "af.triage_pending"
TRIAGE_STORE = "af.triage_store"
TRIAGE_LIST = "af.triage_list"
TRIAGE_ACT = "af.triage_act"
DRAFT_PENDING = "af.triage_draft_pending"
DRAFT_STORE = "af.triage_draft_store"

# The agent that sorts, by the name of its folder in `agents/`.
TRIAGE_AGENT = "email"
# The agent that drafts a reply.
WRITER_AGENT = "email_writer"
# Who the tasks of the triage are asked by, in the task and in the audit log.
TRIAGE_ACTOR = "mail_triage"
# How many messages of one mailbox one start of the schedule gives the agent.
MAX_MESSAGES_PER_RUN = 10
MAX_LISTED = 100
SHOWN_SENDER_CHARS = 200
SHOWN_SUBJECT_CHARS = 300


class TriageOutcome(StrEnum):
    OK = "ok"
    # The owner has not switched sorting on for the mailbox.
    OFF = "off"
    # The worker cannot read its space's mailboxes file.
    NOT_CONFIGURED = "not_configured"
    UNKNOWN_MAILBOX = "unknown_mailbox"
    # As many messages as a day allows were given to the agent already.
    DAILY_LIMIT = "daily_limit"
    # The mailbox is not connected, or the provider refuses the access held for it.
    NO_ACCESS = "no_access"
    # The provider did not answer.
    NO_ANSWER = "no_answer"


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TriageMailbox(_Message):
    space: Space
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    max_messages: int = Field(default=MAX_MESSAGES_PER_RUN, ge=1, le=50)


class TriageItem(_Message):
    """One message claimed for the agent: the task its run is recorded under, and the
    brief it is shown in."""

    provider_id: str = Field(min_length=1, max_length=200)
    task_id: UUID
    brief: TaskBrief


class TriageBatch(_Message):
    outcome: TriageOutcome
    items: tuple[TriageItem, ...] = Field(default=(), max_length=50)


class StoreTriage(_Message):
    space: Space
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    provider_id: str = Field(min_length=1, max_length=200)
    task_id: UUID
    # How the agent's run ended. None if the run itself could not be carried out.
    result: RunResult | None = None


class TriageStored(_Message):
    # None if the message was not waiting for this attempt any more.
    state: TriageState | None = None


class StoreDraft(_Message):
    space: Space
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    provider_id: str = Field(min_length=1, max_length=200)
    task_id: UUID
    # How the writer's run ended. None if the run itself could not be carried out.
    result: RunResult | None = None


class DraftStored(_Message):
    # True if a reply is now on record for the message. None if the message was not
    # waiting for this attempt any more.
    drafted: bool | None = None


class MailboxActed(_Message):
    """How applying the space's rules to the mailbox's sorted messages went."""

    outcome: TriageOutcome
    acted: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)


class MailboxTriaged(_Message):
    outcome: TriageOutcome
    sorted: int = Field(default=0, ge=0)
    review: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    # Sorted messages the space's rules were applied to, and ones where that failed.
    acted: int = Field(default=0, ge=0)
    act_failed: int = Field(default=0, ge=0)
    # Replies drafted to messages whose sender expects one, and attempts that failed.
    drafted: int = Field(default=0, ge=0)
    draft_failed: int = Field(default=0, ge=0)


class ListTriage(_Message):
    space: Space
    limit: int = Field(default=30, ge=1, le=MAX_LISTED)


class TriageLine(_Message):
    """One message and what the agent said about it, for the owner. Sender, subject and
    summary are text written by other people, or about it."""

    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    state: TriageState
    reason: str | None = Field(default=None, max_length=60)
    verdict: Verdict | None = None
    asked_at: AwareDatetime
    # None once the copy no longer holds the message.
    sender: str | None = Field(default=None, max_length=SHOWN_SENDER_CHARS)
    subject: str | None = Field(default=None, max_length=SHOWN_SUBJECT_CHARS)
    received_at: AwareDatetime | None = None
    # What the space's rules had done with the message. `applied` is None while nothing
    # was done yet, False where the changes were only recorded in shadow mode.
    actions: tuple[str, ...] = Field(default=(), max_length=3)
    applied: bool | None = None
    act_note: str | None = Field(default=None, max_length=60)
    # The reply drafted to the message: `asked`, `drafted` or `failed`, or None if none
    # was asked for. Its text is the email writer's proposal, for the owner to read.
    draft_state: str | None = Field(default=None, max_length=20)
    draft_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    draft_reason: str | None = Field(default=None, max_length=60)
    draft_text: str | None = Field(default=None, max_length=MAX_DRAFT_CHARS)
    # Whether a mailbox holds the draft. False where it was only recorded in shadow mode.
    draft_in_mailbox: bool | None = None


class TriageListed(_Message):
    lines: tuple[TriageLine, ...] = Field(default=(), max_length=MAX_LISTED)
