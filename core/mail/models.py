"""What the system keeps about a message, whatever the provider (SPEC 1).

Everything here that came out of an email is text written by other people. It is data: it
is stored and shown, and never followed as an instruction (SPEC 2.5).
"""

from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

MAX_HEADER_CHARS = 1000
MAX_SUBJECT_CHARS = 1000
MAX_SNIPPET_CHARS = 500
MAX_RECIPIENTS = 50
MAX_LABELS = 100
# A provider's cursor and page token are stored between runs.
MAX_CURSOR_CHARS = 200
MAX_PAGE_CHARS = 2000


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


class Listing(BaseModel):
    """One page of the messages a full sync has to look at."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ids: tuple[str, ...]
    next_page: str | None = None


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
    # Looking at every message of the window: the first sync, or a resync.
    FULL = "full"
    # Following the provider's record of changes.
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
