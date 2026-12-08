"""The mail tools an agent can be given (SPEC 5.1), as this repository defines them: their
names, what they take, how risky they are and how much they may answer (ADR 0003).

These are the tools that read. They look at the copy of a mailbox the sync keeps, and at one
message at the provider when its text is asked for. Nothing here changes a mailbox. The
tools that write come next, behind shadow mode.

Every tool names its mailbox by ID, and the policy engine lets an agent name only the
mailboxes its space's configuration gives it (`mailboxes` in `agents.yaml`).
"""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.mail import MAILBOX_ID_PATTERN
from core.domain.tool import ArgumentLimit, ToolDefinition, ToolRisk

SEARCH = "mail.search"
GET_MESSAGE = "mail.get_message"
LIST_LABELS = "mail.list_labels"

# The permission that says which mailboxes an agent may name.
MAILBOXES_PERMISSION = "mailboxes"
MAILBOX_LIMIT = ArgumentLimit(argument="mailbox_id", permission=MAILBOXES_PERMISSION)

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

# The mail tools that read. Every space is given these.
READ_TOOLS = (SEARCH_TOOL, GET_MESSAGE_TOOL, LIST_LABELS_TOOL)
