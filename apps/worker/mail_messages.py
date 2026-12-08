"""What the schedules, the gateway, the workflows and the activities send each other to keep
the copy of a mailbox up to date and to say how it is doing (SPEC 5.2). Plain data: it is
stored in a workflow's history. Nothing here carries a token, an address or anything out of
a message."""

from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.mail import MAILBOX_ID_PATTERN, MailProviderKind
from core.domain.space import Space
from core.mail.models import SyncPhase

SYNC_WORKFLOW = "MailSync"
STATUS_WORKFLOW = "MailboxStatus"
SYNC_MAILBOX = "af.sync_mailbox"
MAILBOX_STATUS = "af.mailbox_status"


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
    # stored credential.
    NOT_CONFIGURED = "not_configured"
    # The owner has not authorised the mailbox yet.
    NOT_AUTHORISED = "not_authorised"
    # Google refuses the stored token. Nothing is tried again until the owner authorises
    # the mailbox again.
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
    # The provider's own word for what went wrong, where it gave one.
    detail: str | None = Field(default=None, max_length=80)


class MailboxStatusRequest(_Message):
    space: Space


class MailboxState(_Message):
    mailbox_id: str
    provider: MailProviderKind
    # A credential is stored for the mailbox.
    authorised: bool
    # The provider refuses the stored credential. Authorise the mailbox again.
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


class MailboxStates(_Message):
    # False when the worker cannot read its space's mailboxes file.
    configured: bool = True
    mailboxes: tuple[MailboxState, ...] = ()
