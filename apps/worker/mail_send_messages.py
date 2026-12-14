"""What the gateway, the workflows and the activities send each other for the owner's send
of a draft (SPEC 5.1, PLAN M5a-4d-3). Plain data: it is stored in a workflow's history.

Unlike the messages of the sync, these carry mail: who a draft goes to, what it is called
and what it says. The owner asks to be shown exactly that before he approves it. It stays
in the space's own Temporal namespace, where the text of a draft already is from the tool
call that wrote it. Nothing here carries a token or a password."""

from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.mail import MAILBOX_ID_PATTERN
from core.domain.space import Space
from core.mail.reply import KEY_CHARS, MAX_DRAFT_CHARS, MAX_REPLY_SUBJECT_CHARS

DRAFTS_WORKFLOW = "MailDrafts"
SHOW_WORKFLOW = "MailDraftShown"
SEND_WORKFLOW = "MailDraftSend"
LIST_DRAFTS = "af.list_drafts"
SHOW_DRAFT = "af.show_draft"
SEND_DRAFT = "af.send_draft"

# The fewest characters of a draft's ID that name it. The owner types them.
MIN_DRAFT_ID_CHARS = 8
# A draft's ID, or the beginning of one.
DRAFT_ID_START = rf"^[0-9a-f]{{{MIN_DRAFT_ID_CHARS},{KEY_CHARS}}}$"
DRAFT_ID = rf"^[0-9a-f]{{{KEY_CHARS}}}$"
MAX_DRAFTS_LISTED = 50
MAX_ADDRESS_CHARS = 254


class SendOutcome(StrEnum):
    # The draft is shown.
    OK = "ok"
    # The provider took the message.
    SENT = "sent"
    # The worker cannot read its space's mailboxes file.
    NOT_CONFIGURED = "not_configured"
    NO_SUCH_DRAFT = "no_such_draft"
    # Several drafts begin with these characters.
    AMBIGUOUS = "ambiguous"
    # The space's configuration no longer names the draft's mailbox.
    UNKNOWN_MAILBOX = "unknown_mailbox"
    # The copy no longer holds the message the draft answers, or the draft's text was
    # deleted by retention. What the draft says cannot be shown, so it is not sent.
    NOT_KEPT = "not_kept"
    SHADOW_MODE = "shadow_mode"
    # The owner has not switched sending on for the mailbox.
    SENDING_OFF = "sending_off"
    # The mailbox's server has no safe way to do this.
    NOT_SUPPORTED = "not_supported"
    # What would be sent is not what the owner approved.
    NOT_AS_SHOWN = "not_as_shown"
    # The mailbox no longer holds the draft as it was written: it was changed, sent or
    # thrown away there.
    DRAFT_CHANGED = "draft_changed"
    ALREADY_SENT = "already_sent"
    # An earlier send of this draft was begun and nobody knows how it ended.
    EARLIER_UNKNOWN = "earlier_unknown"
    # The provider said no, and nothing went out.
    NOT_SENT = "not_sent"
    # This send was cut off. Nobody knows whether the message went out.
    UNKNOWN = "unknown"
    # The mailbox is not connected, or the provider refuses the access held for it.
    NO_ACCESS = "no_access"
    # The provider did not answer. Nothing had been asked of it that sends.
    NO_ANSWER = "no_answer"
    # No order of the owner's to send this draft under this seal is on record, or the
    # one there was is used or too old. The gateway writes an order when the owner asks;
    # a request that did not come through the gateway has none.
    NOT_ORDERED = "not_ordered"


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ListDrafts(_Message):
    space: Space


class DraftListed(_Message):
    draft_id: str = Field(pattern=DRAFT_ID)
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    made_at: AwareDatetime
    # None where the draft can no longer be shown (`SendOutcome.NOT_KEPT`).
    to: str | None = Field(default=None, max_length=MAX_ADDRESS_CHARS)
    subject: str | None = Field(default=None, max_length=MAX_REPLY_SUBJECT_CHARS)
    # How far a send got: `asked`, `sent`, `not_sent`, or None if none was asked for.
    send_state: str | None = Field(default=None, max_length=20)


class DraftsListed(_Message):
    # False when the worker cannot read its space's mailboxes file.
    configured: bool = True
    drafts: tuple[DraftListed, ...] = Field(default=(), max_length=MAX_DRAFTS_LISTED)


class ShowDraft(_Message):
    space: Space
    draft_id: str = Field(pattern=DRAFT_ID_START)


class DraftShown(_Message):
    """A draft as a recipient would get it, for the owner to read before he approves."""

    outcome: SendOutcome
    draft_id: str | None = Field(default=None, pattern=DRAFT_ID)
    mailbox_id: str | None = Field(default=None, pattern=MAILBOX_ID_PATTERN)
    made_at: AwareDatetime | None = None
    sender: str | None = Field(default=None, max_length=MAX_ADDRESS_CHARS)
    to: str | None = Field(default=None, max_length=MAX_ADDRESS_CHARS)
    subject: str | None = Field(default=None, max_length=MAX_REPLY_SUBJECT_CHARS)
    body: str | None = Field(default=None, max_length=MAX_DRAFT_CHARS)
    # The word that stands for everything above. A send is asked for under it.
    seal: str | None = Field(default=None, pattern=DRAFT_ID)
    send_state: str | None = Field(default=None, max_length=20)
    # What the mailbox's configuration says now.
    shadow: bool | None = None
    sending: bool | None = None


class SendDraft(_Message):
    space: Space
    draft_id: str = Field(pattern=DRAFT_ID)
    # The word the owner was shown the draft under.
    seal: str = Field(pattern=DRAFT_ID)
    # Who asked, for the audit log.
    requested_by: str = Field(min_length=1, max_length=100)


class DraftSent(_Message):
    outcome: SendOutcome
    mailbox_id: str | None = Field(default=None, pattern=MAILBOX_ID_PATTERN)
    # The provider's own word for what went wrong, where it gave one.
    detail: str | None = Field(default=None, max_length=80)
    # For a message that was sent: whether it is in the folder of sent mail and the
    # draft out of the drafts. False means that the message went out and the mailbox
    # could not be tidied after it, so the draft may still be there.
    filed: bool | None = None
