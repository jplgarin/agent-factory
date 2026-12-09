"""The mail tools an agent can be given (SPEC 5.1), as this repository defines them: their
names, what they take, how risky they are and how much they may answer (ADR 0003).

Three tools read. They look at the copy of a mailbox the sync keeps, and at one message at
the provider when its text is asked for.

Three tools change a message, each in a way the owner can undo: mark it as read, give it
labels, take it out of the inbox. One writes a reply into the mailbox's drafts, where it
stays until the owner sends it or throws it away. None deletes and none sends. In shadow
mode, which a mailbox is in unless its owner switches it off, they record what they would
do and change nothing (SPEC 5.2).

A draft is a reply to a message the mailbox was sent, and the tool takes its text and
nothing else. Who it goes to and what it is called are decided by code, from the message
that is answered (`core/mail/reply.py`).

Every tool names its mailbox by ID, and the policy engine lets an agent name only the
mailboxes its space's configuration gives it (`mailboxes` in `agents.yaml`). A label must
begin with one of the agent's `label_prefixes`, and the tools take no label outside `AF/`
whatever an agent was given.
"""

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from core.domain.mail import MAILBOX_ID_PATTERN
from core.domain.tool import ArgumentLimit, LimitMatch, ToolDefinition, ToolRisk
from core.mail.models import MAX_ACTION_LABELS
from core.mail.reply import MAX_DRAFT_CHARS, NOT_TEXT

SEARCH = "mail.search"
GET_MESSAGE = "mail.get_message"
LIST_LABELS = "mail.list_labels"
MARK_READ = "mail.mark_read"
APPLY_LABELS = "mail.apply_labels"
ARCHIVE = "mail.archive"
CREATE_DRAFT = "mail.create_draft"

# The permission that says which mailboxes an agent may name.
MAILBOXES_PERMISSION = "mailboxes"
MAILBOX_LIMIT = ArgumentLimit(argument="mailbox_id", permission=MAILBOXES_PERMISSION)
# The permission that says how the labels an agent gives may begin.
LABELS_PERMISSION = "label_prefixes"
LABEL_LIMIT = ArgumentLimit(
    argument="labels", permission=LABELS_PERMISSION, match=LimitMatch.PREFIX
)
# Every label this system gives is its own (SPEC 5.2): `AF/` and a category.
LABEL_PATTERN = r"^AF/[a-z][a-z0-9_]{0,39}$"
# Longer than a mailbox takes to answer one change, shorter than a run waits for a tool.
CHANGE_TIMEOUT_S = 30
MAX_CHANGE_CHARS = 2_000

MAX_SEARCH_RESULTS = 50
DEFAULT_SEARCH_RESULTS = 20
MAX_QUERY_CHARS = 200
MAX_MESSAGE_ID_CHARS = 200
# How much of a message's text one call hands over, at most and unless asked otherwise.
MAX_TEXT_CHARS = 30_000
DEFAULT_TEXT_CHARS = 8_000
MIN_TEXT_CHARS = 200

_MAILBOX = Field(
    pattern=MAILBOX_ID_PATTERN,
    description="The ID of the mailbox, such as personal_gmail.",
)


class SearchInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mailbox_id: str = _MAILBOX
    text: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_QUERY_CHARS,
        description=(
            "Words to look for in the sender, the recipients, the subject and the preview."
            " Every word must be found. Upper and lower case are the same."
        ),
    )
    sender: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_QUERY_CHARS,
        description="A name or an address, or a part of one, to look for in the sender.",
    )
    received_after: AwareDatetime | None = Field(
        default=None, description="Only messages received after this moment, with its offset."
    )
    received_before: AwareDatetime | None = Field(
        default=None, description="Only messages received before this moment, with its offset."
    )
    unread: bool | None = Field(
        default=None, description="true for unread messages only, false for read ones only."
    )
    folder: Literal["inbox", "sent"] | None = Field(
        default=None, description="Only the inbox, or only sent mail. Both if left out."
    )
    label: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_QUERY_CHARS,
        description="Only messages that carry this label, by its ID as mail.list_labels gives it.",
    )
    limit: int = Field(
        default=DEFAULT_SEARCH_RESULTS,
        ge=1,
        le=MAX_SEARCH_RESULTS,
        description="How many messages to return at most. The newest come first.",
    )


class GetMessageInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mailbox_id: str = _MAILBOX
    message_id: str = Field(
        min_length=1,
        max_length=MAX_MESSAGE_ID_CHARS,
        description="The ID of the message, as mail.search gives it.",
    )
    max_chars: int = Field(
        default=DEFAULT_TEXT_CHARS,
        ge=MIN_TEXT_CHARS,
        le=MAX_TEXT_CHARS,
        description="How much of the message's text to return at most, in characters.",
    )


class ListLabelsInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mailbox_id: str = _MAILBOX


SEARCH_TOOL = ToolDefinition(
    name=SEARCH,
    description=(
        "Find messages of a mailbox's inbox and sent mail. It looks at the copy this system"
        " keeps: the last 30 days before the mailbox was connected and everything since."
        " Returns each message's ID, sender, recipients, subject, a preview where there is"
        " one, when it was received, whether it is unread, and its labels. Use"
        " mail.get_message to read one."
    ),
    input_model=SearchInput,
    risk=ToolRisk.READ,
    external_effect=False,
    # Senders, subjects and previews are written by other people.
    returns_untrusted=True,
    timeout_s=15,
    max_output_chars=30_000,
    idempotent=True,
    argument_limits=(MAILBOX_LIMIT,),
)

GET_MESSAGE_TOOL = ToolDefinition(
    name=GET_MESSAGE,
    description=(
        "Read one message: who it is from and to, its subject, and its text. A message"
        " written as a web page is turned into plain text. Files that came with it are"
        " named, with their kind and size, and never opened. Reading a message this way"
        " does not mark it as read."
    ),
    input_model=GetMessageInput,
    risk=ToolRisk.READ,
    external_effect=False,
    returns_untrusted=True,
    timeout_s=45,
    max_output_chars=40_000,
    idempotent=True,
    argument_limits=(MAILBOX_LIMIT,),
)

LIST_LABELS_TOOL = ToolDefinition(
    name=LIST_LABELS,
    description=(
        "List a mailbox's labels: the ID that messages carry and the name the owner sees."
        " A mailbox without labels of its own, such as iCloud, lists the marks its"
        " messages carry, such as \\Seen."
    ),
    input_model=ListLabelsInput,
    risk=ToolRisk.READ,
    external_effect=False,
    # A label's name is text this system did not write.
    returns_untrusted=True,
    timeout_s=30,
    max_output_chars=20_000,
    idempotent=True,
    argument_limits=(MAILBOX_LIMIT,),
)

# The mail tools that read.
READ_TOOLS = (SEARCH_TOOL, GET_MESSAGE_TOOL, LIST_LABELS_TOOL)

_MESSAGE = Field(
    min_length=1,
    max_length=MAX_MESSAGE_ID_CHARS,
    description="The ID of the message, as mail.search gives it.",
)
_SHADOW = (
    " If the mailbox is in shadow mode, the change is recorded for the owner to review and"
    " nothing is changed. The answer says which of the two happened."
)


class MarkReadInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mailbox_id: str = _MAILBOX
    message_id: str = _MESSAGE


class ApplyLabelsInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mailbox_id: str = _MAILBOX
    message_id: str = _MESSAGE
    labels: tuple[Annotated[str, Field(pattern=LABEL_PATTERN)], ...] = Field(
        min_length=1,
        max_length=MAX_ACTION_LABELS,
        description=(
            "The labels to give the message, each as AF/ and a category in lower case,"
            " such as AF/finance."
        ),
    )

    @model_validator(mode="after")
    def _each_once(self) -> Self:
        if len(set(self.labels)) != len(self.labels):
            raise ValueError("a label is named twice")
        return self


class ArchiveInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mailbox_id: str = _MAILBOX
    message_id: str = _MESSAGE


def _change(
    name: str, description: str, model: type[BaseModel], *more: ArgumentLimit
) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=description + _SHADOW,
        input_model=model,
        # It changes the owner's mailbox, in a way the owner can undo.
        risk=ToolRisk.WRITE,
        # Nothing leaves the mailbox, so a run that has read mail may still do this.
        external_effect=False,
        # The answer is this system's own words.
        returns_untrusted=False,
        timeout_s=CHANGE_TIMEOUT_S,
        max_output_chars=MAX_CHANGE_CHARS,
        # Doing it twice leaves the message as doing it once.
        idempotent=True,
        argument_limits=(MAILBOX_LIMIT, *more),
    )


MARK_READ_TOOL = _change(MARK_READ, "Mark one message as read.", MarkReadInput)
APPLY_LABELS_TOOL = _change(
    APPLY_LABELS,
    "Give one message labels. The labels it already has stay. A label that does not exist"
    " yet is made. In a mailbox that has folders and no labels, the label is kept by this"
    " system and shows in the mailbox once the message is archived.",
    ApplyLabelsInput,
    LABEL_LIMIT,
)
ARCHIVE_TOOL = _change(
    ARCHIVE,
    "Take one message out of the inbox. The message is not deleted: it stays in the mailbox"
    " and keeps its labels. In a mailbox that has folders and no labels, it is moved into"
    " the folder named like the label it was given last, so give it a label first.",
    ArchiveInput,
)


class CreateDraftInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mailbox_id: str = _MAILBOX
    message_id: str = Field(
        min_length=1,
        max_length=MAX_MESSAGE_ID_CHARS,
        description="The ID of the message to answer, as mail.search gives it.",
    )
    body: str = Field(
        min_length=1,
        max_length=MAX_DRAFT_CHARS,
        description=(
            "The text of the reply, as plain text. Only the text: who the reply goes to and"
            " its subject are taken from the message that is answered."
        ),
    )

    @model_validator(mode="after")
    def _is_text(self) -> Self:
        if NOT_TEXT.search(self.body) is not None or not self.body.strip():
            raise ValueError("the body is not text")
        return self


CREATE_DRAFT_TOOL = _change(
    CREATE_DRAFT,
    "Write a reply to one message into the mailbox's drafts. Nothing is sent: the draft"
    " stays there until the owner sends it or throws it away. The reply goes to the"
    " address the message came from. Asking again with the same text makes no second draft.",
    CreateDraftInput,
)

# The mail tools that change a mailbox. Each can be undone by the owner.
WRITE_TOOLS = (MARK_READ_TOOL, APPLY_LABELS_TOOL, ARCHIVE_TOOL, CREATE_DRAFT_TOOL)
# Every mail tool a space is given.
MAIL_TOOLS = (*READ_TOOLS, *WRITE_TOOLS)
