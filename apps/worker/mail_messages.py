"""What the schedules, the gateway, the workflows and the activities send each other to keep
the copy of a mailbox up to date and to say how it is doing (SPEC 5.2). Plain data: it is
stored in a workflow's history. Nothing here carries a token, an address or anything out of
a message."""

from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.mail import MAILBOX_ID_PATTERN, MailProviderKind
from core.domain.space import Space
from core.mail.models import DEFAULT_WINDOW_DAYS, SyncPhase

SYNC_WORKFLOW = "MailSync"
STATUS_WORKFLOW = "MailboxStatus"
CHECK_WORKFLOW = "MailboxCheck"
SYNC_MAILBOX = "af.sync_mailbox"
MAILBOX_STATUS = "af.mailbox_status"
CHECK_MAILBOX = "af.check_mailbox"


class SyncOutcome(StrEnum):
    # The copy is up to date.
    OK = "ok"
    # The run did what one run may do, and there is more. The next run continues.
    MORE = "more"
    # The space's configuration no longer names this mailbox.
    UNKNOWN_MAILBOX = "unknown_mailbox"
    # No sync exists yet for this kind of mailbox.
    NOT_SUPPORTED = "not_supported"
    # The worker has no encryption key or no Google client, or its key does not open the
    # stored credential. For iCloud: the worker was given no app-specific password.
    NOT_CONFIGURED = "not_configured"
    # The owner has not authorised the mailbox yet.
    NOT_AUTHORISED = "not_authorised"
    # Google refuses the stored token, or the mail server the password. Nothing is tried
    # again until the owner authorises the mailbox again, or has its password checked.
    CREDENTIAL_REFUSED = "credential_refused"
    # Google refuses the project's client: its ID or secret is wrong, or it was deleted.
    CLIENT_REFUSED = "client_refused"
    # The mail API refused a token Google had just issued.
    ACCESS_REFUSED = "access_refused"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    # The run took longer than a run may. What it stored stays.
    TIMED_OUT = "timed_out"
    # An error nobody foresaw. The worker's log has it.
    FAILED = "failed"


# A run that ended with one of these did its work.
SYNCED = frozenset({SyncOutcome.OK, SyncOutcome.MORE})


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# While there is more to do, runs follow each other with a pause between them, so that the
# first sync of a large mailbox stays well inside the provider's quota per minute.
PAUSE_BETWEEN_RUNS_S = 30.0
# Then the workflow ends, and the schedule starts the next one.
MAX_RUNS = 6
# No new run begins once this much of a start has passed. It is less than the time between
# two starts of the schedule, so that a start has ended when the next one is due. A start
# that is still going is not interrupted: the schedule leaves the next one out, which
# halves the pace. The first real sync did exactly that with six runs in 5 min 6 s.
RUNS_WITHIN_S = 240.0


class SyncMailbox(_Message):
    space: Space
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    # How many runs one start of the schedule may make, the pause between them, and how
    # long after the start a new one may still begin.
    max_runs: int = Field(default=MAX_RUNS, ge=1, le=20)
    pause_s: float = Field(default=PAUSE_BETWEEN_RUNS_S, ge=0, le=300)
    runs_within_s: float = Field(default=RUNS_WITHIN_S, ge=0, le=900)


class MailboxSynced(_Message):
    outcome: SyncOutcome
    fetched: int = 0
    stored: int = 0
    gone: int = 0
    # The provider had lost track of changes, and a full sync was started again.
    resynced: bool = False
    # The owner asked to look further back, and the copy was begun again from there.
    widened: bool = False
    # The provider's own word for what went wrong, where it gave one.
    detail: str | None = Field(default=None, max_length=80)


class MailboxStatusRequest(_Message):
    space: Space


class CheckMailbox(_Message):
    space: Space
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    # Who asked, for the audit log.
    requested_by: str = Field(min_length=1, max_length=100)


class MailboxChecked(_Message):
    """What one login to a mailbox's server showed. Nothing out of a message."""

    outcome: SyncOutcome
    detail: str | None = Field(default=None, max_length=80)
    # What the server says it can do, in its own words, such as `UIDPLUS`.
    capabilities: tuple[str, ...] = Field(default=(), max_length=100)
    # How the folder of sent mail was found: marked by the server, named in the
    # configuration, or not at all.
    sent: Literal["marked", "named", "missing"] | None = None
    # The folders there are, given only when the one for sent mail or the one for drafts
    # is missing.
    folders: tuple[str, ...] = Field(default=(), max_length=50)
    # How the folder for drafts was found, in the same three words.
    drafts: Literal["marked", "named", "missing"] | None = None
    # Whether the server keeps a record of changes that the sync follows. Otherwise the
    # mailbox is kept up to date by looking at its last 30 days again each time.
    follows_changes: bool | None = None


class MailboxState(_Message):
    mailbox_id: str
    provider: MailProviderKind
    # A credential is there for the mailbox: stored, for Google, or given to the worker,
    # for iCloud.
    authorised: bool
    # The provider refuses the credential. Authorise the mailbox again, or have its
    # password checked.
    needs_authorisation: bool
    # None until the first run of its sync.
    phase: SyncPhase | None = None
    last_run_at: AwareDatetime | None = None
    # The last run that did its work.
    last_ok_at: AwareDatetime | None = None
    last_outcome: str | None = None
    last_detail: str | None = None
    # Messages kept and not gone.
    messages: int = 0
    # How far back, in days, the mailbox has been copied from (AF_MAIL_WINDOW_DAYS).
    window_days: int = DEFAULT_WINDOW_DAYS
    # Of those, how many carry each verdict of the provider on their sender
    # (core.mail.models.SenderCheck). The rest carry none: it was not read for them.
    sender_checks: dict[str, int] = Field(default_factory=dict[str, int])
    # Shadow mode: the tools record what they would change in the mailbox and change
    # nothing. Off only where the owner switched it off in the configuration.
    shadow: bool = True
    # Whether the owner may have a draft of the mailbox sent. On only where he switched
    # it on in the configuration.
    sending: bool = False
    # Whether the email agent sorts the mailbox's new messages. On only where the owner
    # switched it on in the configuration.
    triage: bool = False


class MailboxStates(_Message):
    # False when the worker cannot read its space's mailboxes file.
    configured: bool = True
    mailboxes: tuple[MailboxState, ...] = ()
