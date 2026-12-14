"""What the system keeps about a message, whatever the provider (SPEC 1).

Everything here that came out of an email is text written by other people. It is data: it
is stored and shown, and never followed as an instruction (SPEC 2.5).
"""

from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

MAX_HEADER_CHARS = 1000
MAX_SUBJECT_CHARS = 1000
MAX_SNIPPET_CHARS = 500
MAX_RECIPIENTS = 50
MAX_LABELS = 100
# A provider's cursor and page token are stored between runs.
MAX_CURSOR_CHARS = 200
MAX_PAGE_CHARS = 2000
MAX_STAMP_CHARS = 64
# How far back a mailbox is copied, unless the owner says further (AF_MAIL_WINDOW_DAYS).
DEFAULT_WINDOW_DAYS = 30
# As far back as he may ask for. Ten years of one mailbox is already more than this
# system is built to hold.
MAX_WINDOW_DAYS = 3650
# The text of one message, as it is handed to a tool. Longer mail is cut.
MAX_BODY_CHARS = 100_000
MAX_ATTACHMENTS = 50
MAX_FILENAME_CHARS = 200
MAX_CONTENT_TYPE_CHARS = 100
MAX_LABEL_NAME_CHARS = 250
# Labels one call may give a message.
MAX_ACTION_LABELS = 10


class SenderCheck(StrEnum):
    """What the provider's own check says about the address in the From line
    (core.mail.sender_check)."""

    # The domain of the address vouches for the message (DMARC pass). It says the address
    # was not borrowed. It says nothing about whose address it is.
    PASSED = "passed"
    # The domain of the address publishes how its mail is recognised, and this message is
    # not recognised (DMARC fail).
    FAILED = "failed"
    # The provider wrote down its checks, and none of them is a verdict on the address:
    # the domain publishes nothing to check against, or the check could not be made.
    SILENT = "silent"


class MessageMeta(BaseModel):
    """One message of a mailbox, without its body."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The provider's own ID for the message in this mailbox.
    provider_id: str = Field(min_length=1, max_length=200)
    thread_id: str | None = Field(default=None, max_length=200)
    # The Message-ID header, which stays the same when a provider moves the message.
    message_id: str | None = Field(default=None, max_length=MAX_HEADER_CHARS)
    sender: str = Field(max_length=MAX_HEADER_CHARS)
    recipients: tuple[str, ...] = Field(default=(), max_length=MAX_RECIPIENTS)
    subject: str = Field(max_length=MAX_SUBJECT_CHARS)
    snippet: str = Field(max_length=MAX_SNIPPET_CHARS)
    received_at: AwareDatetime
    labels: tuple[str, ...] = Field(default=(), max_length=MAX_LABELS)
    in_inbox: bool
    in_sent: bool
    unread: bool
    size_bytes: int = Field(ge=0)
    # What the provider's listing says about the state of the message, where it says
    # anything (`Listing.stamps`). Equal stamps mean nothing about it has changed.
    stamp: str | None = Field(default=None, max_length=MAX_STAMP_CHARS)
    # What the mailbox's provider found out about the address in `sender`. None where
    # it was not read: an older copy, or a message the provider wrote no result into.
    sender_check: SenderCheck | None = None


class Attachment(BaseModel):
    """A file that came with a message: what it is called and how big it is. Its content
    is never read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Chosen by the sender.
    name: str = Field(max_length=MAX_FILENAME_CHARS)
    content_type: str = Field(max_length=MAX_CONTENT_TYPE_CHARS)
    # None where it is not known: the message was not read as far as the file's end.
    size_bytes: int | None = Field(ge=0)


class BodySource(StrEnum):
    # The sender wrote the text as plain text.
    PLAIN = "plain"
    # The message has only HTML, and the text was taken out of it.
    HTML = "html"
    # No text was found.
    NONE = "none"


class MessageContent(BaseModel):
    """What a message says, as text. It is read from the provider when it is asked for and
    is not part of the stored copy."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(max_length=MAX_BODY_CHARS)
    source: BodySource
    # The message has more text than `text` holds.
    truncated: bool = False
    # Only the beginning of the message was read from the provider. Its text may be cut
    # short and attachments may be missing from the list.
    partial: bool = False
    attachments: tuple[Attachment, ...] = Field(default=(), max_length=MAX_ATTACHMENTS)


class MailLabel(BaseModel):
    """A label of a mailbox: the ID messages carry, and the name the owner sees."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=200)
    name: str = Field(max_length=MAX_LABEL_NAME_CHARS)
    # Made by the provider, such as the inbox, and not by the owner.
    system: bool


class MailAction(StrEnum):
    """What a mail tool can do to a message. Each can be undone by the owner."""

    MARK_READ = "mark_read"
    APPLY_LABELS = "apply_labels"
    # Out of the inbox. The message itself stays.
    ARCHIVE = "archive"


class Listing(BaseModel):
    """One page of the messages a full sync has to look at."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ids: tuple[str, ...]
    # One per ID, or none at all. A provider that keeps no record of changes says here
    # what state each message is in, so that a pass over the mailbox fetches only what is
    # new or different.
    stamps: tuple[str, ...] = ()
    next_page: str | None = None

    @model_validator(mode="after")
    def _a_stamp_for_each_or_none(self) -> Self:
        if self.stamps and len(self.stamps) != len(self.ids):
            raise ValueError("stamps must be one per ID, or left out")
        return self


class Changes(BaseModel):
    """One page of what changed in a mailbox since a cursor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Messages that are new or whose labels changed. Their current state is fetched.
    changed: tuple[str, ...] = ()
    # Messages that were deleted for good.
    removed: tuple[str, ...] = ()
    next_page: str | None = None
    # Where the next incremental sync starts. Set on the last page.
    cursor: str | None = None


class SyncPhase(StrEnum):
    # Looking at every message of the window: the first sync, a resync, or a pass over a
    # mailbox whose provider keeps no record of changes.
    FULL = "full"
    # Up to date as of the last look. What follows is the provider's record of changes,
    # or the next pass.
    INCREMENTAL = "incremental"


class SyncState(BaseModel):
    """Where the sync of one mailbox stands. Stored after every page, so a sync that is
    cut off continues where it was."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: SyncPhase = SyncPhase.FULL
    # Where incremental sync continues from. Taken before a full sync starts to list, so
    # that nothing which happens during the listing is missed.
    cursor: str | None = Field(default=None, max_length=MAX_CURSOR_CHARS)
    # Where the listing under way continues.
    page: str | None = Field(default=None, max_length=MAX_PAGE_CHARS)
    full_started_at: AwareDatetime | None = None
    # How far back, in days, the full pass that led to this state looked. A state stored
    # before this field existed carries the only value it could have had, 30. When the
    # owner asks for further back than this, the mailbox is copied again from there
    # (core.mail.sync.sync_mailbox).
    window_days: int = Field(default=DEFAULT_WINDOW_DAYS, ge=1, le=MAX_WINDOW_DAYS)
