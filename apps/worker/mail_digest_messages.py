"""What the gateway, the workflows and the activities send each other for the owner's
daily digest of his mail and for the record of shadow mode (SPEC 5.2, PLAN M5b-4). Plain
data: it is stored in a workflow's history.

These carry mail: who wrote, what a message is called, what the agents said about it and
the text of a drafted reply. The owner asks to be shown exactly that. It stays in the
space's own Temporal namespace. Nothing here carries a token or a password."""

from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.mail import MAILBOX_ID_PATTERN
from core.domain.space import Space
from core.mail.reply import MAX_DRAFT_CHARS
from core.mail.who import MAX_NAME_CHARS, MAX_SITE_CHARS

DIGEST_WORKFLOW = "MailDigest"
SHADOW_WORKFLOW = "MailShadowRecord"
MAKE_DIGEST = "af.mail_digest"
SHADOW_RECORD = "af.mail_shadow_record"

# How many messages a digest looks at, and how many it names under one heading.
MAX_DIGEST_MESSAGES = 1000
MAX_DIGEST_LINES = 50
MAX_SHADOW_LINES = 100
SHOWN_SENDER_CHARS = 200
SHOWN_SUBJECT_CHARS = 300
SHOWN_SUMMARY_CHARS = 400


class Attention(StrEnum):
    """Why a mailbox needs the owner. Each is something only he can put right."""

    NEEDS_AUTHORISING = "needs_authorising"
    REFUSED = "password_refused"
    NOT_AUTHORISED = "not_authorised"
    NOT_GIVEN = "no_password"
    NEVER_SYNCED = "never_synced"
    # The last sync that did its work is more than a day old.
    SYNC_STALE = "sync_stale"


class ReplyState(StrEnum):
    BEING_DRAFTED = "being_drafted"
    # Drafted and recorded in shadow mode: no mailbox holds it.
    RECORDED = "recorded"
    IN_MAILBOX = "in_mailbox"
    NOT_DRAFTED = "not_drafted"


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DigestRequest(_Message):
    space: Space
    # The day that is still going, up to now, and not the last whole one.
    until_now: bool = False


class DigestMailbox(_Message):
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    sorting: bool
    shadow: bool
    attention: Attention | None = None
    # As many messages were sorted in the last 24 hours as a day allows, so sorting has
    # stopped for now. A flood of mail does that.
    day_limit_reached: bool = False
    # New messages of the inbox the agent was never asked about. Nothing was done to
    # them: they are in the inbox as they came.
    unsorted: int = Field(default=0, ge=0)


class DigestLine(_Message):
    """One message in the digest. Sender and subject are text from the mail, and the
    summary is a model's words about it."""

    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    sender: str | None = Field(default=None, max_length=SHOWN_SENDER_CHARS)
    # The same sender in the few words that may leave the machine (core/mail/who.py).
    who: str = Field(default="", max_length=MAX_NAME_CHARS)
    who_site: str = Field(default="", max_length=MAX_SITE_CHARS)
    subject: str | None = Field(default=None, max_length=SHOWN_SUBJECT_CHARS)
    received_at: AwareDatetime | None = None
    category: str = Field(max_length=40)
    priority: int = Field(ge=1, le=5)
    summary: str = Field(max_length=SHOWN_SUMMARY_CHARS)
    # Why the verdict is not taken as it stands, for a message left for the owner.
    reason: str | None = Field(default=None, max_length=60)
    reply: ReplyState | None = None


class MailDigest(_Message):
    space: Space
    since: AwareDatetime
    until: AwareDatetime
    # False if the worker cannot read its space's mailboxes file.
    configured: bool = True
    mailboxes: tuple[DigestMailbox, ...] = Field(default=(), max_length=50)
    # Messages whose sender expects a reply, the most urgent first.
    waiting_for_reply: tuple[DigestLine, ...] = Field(default=(), max_length=MAX_DIGEST_LINES)
    # Other mail of priority 4 or 5.
    urgent: tuple[DigestLine, ...] = Field(default=(), max_length=MAX_DIGEST_LINES)
    # Verdicts that are not taken as they stand.
    for_the_owner: tuple[DigestLine, ...] = Field(default=(), max_length=MAX_DIGEST_LINES)
    # How many messages were sorted into each category.
    sorted_into: dict[str, int] = Field(default_factory=dict[str, int])
    # Messages no verdict came for, by the fixed reason, and ones being sorted now.
    not_sorted: dict[str, int] = Field(default_factory=dict[str, int])
    being_sorted: int = Field(default=0, ge=0)
    # What the rules did, by change: made in a mailbox, or only recorded in shadow mode.
    done: dict[str, int] = Field(default_factory=dict[str, int])
    recorded: dict[str, int] = Field(default_factory=dict[str, int])
    # More messages than a digest looks at were sorted in the day.
    cut: bool = False


class ShadowRequest(_Message):
    space: Space
    limit: int = Field(default=30, ge=1, le=MAX_SHADOW_LINES)


class ShadowLine(_Message):
    """What was recorded in shadow mode for one message: the changes that would have
    been made, and the reply that would have been put among the drafts."""

    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    sender: str | None = Field(default=None, max_length=SHOWN_SENDER_CHARS)
    subject: str | None = Field(default=None, max_length=SHOWN_SUBJECT_CHARS)
    received_at: AwareDatetime | None = None
    last_at: AwareDatetime
    actions: tuple[str, ...] = Field(default=(), max_length=10)
    labels: tuple[str, ...] = Field(default=(), max_length=20)
    drafts: tuple[str | None, ...] = Field(default=(), max_length=5)


class ShadowRecord(_Message):
    lines: tuple[ShadowLine, ...] = Field(default=(), max_length=MAX_SHADOW_LINES)


def cut_draft(text: str | None) -> str | None:
    return None if text is None else text[:MAX_DRAFT_CHARS]
