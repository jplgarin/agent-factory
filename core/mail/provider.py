"""The interface to a mailbox (SPEC 1, 2.10). Gmail and iCloud are adapters of it, and a
Microsoft Graph adapter can be added without touching anything that uses it.

`MailProvider` is the part a sync needs. `MailReader` is what reading one message takes,
and `MailWriter` what the tools that change a mailbox may do to one. Nothing here deletes
a message. `MailSender` is the one part that sends, and no tool is given it: it is used
for the owner alone, who asks for each send himself.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from core.mail.models import Changes, Listing, MessageContent, MessageMeta
from core.mail.reply import ReplyDraft


class MailError(Exception):
    """A mailbox could not be read. Never carries message content or a credential."""


class CursorExpiredError(MailError):
    """The provider no longer has the changes since the cursor. The mailbox must be looked
    at in full again."""


class PageExpiredError(MailError):
    """The provider no longer takes the page token of a listing. The listing has to start
    again from its first page, which is always safe: what was stored stays."""


class MailAuthError(MailError):
    """The provider refuses the credential. Whether the mailbox needs authorising again is
    for the caller to decide: a refusal can also be a passing one."""


class MailCredentialRefusedError(MailError):
    """The provider says the credential itself is wrong, such as a password it does not
    accept. Asking again with the same one changes nothing and can get the account locked,
    so it must not be tried again until the owner has replaced it or asks for it."""


class MailRateLimitedError(MailError):
    """The provider asks for fewer requests. Stop and come back later."""


class MailUnavailableError(MailError):
    """No usable answer: the network, a server error or an unexpected reply."""


class MailNotPossibleError(MailError):
    """The mailbox's server has no safe way to do what was asked. Asking again changes
    nothing."""


class MailNoDraftsFolderError(MailNotPossibleError):
    """The mailbox has no folder that is known to be the one for drafts. Its owner can
    name one in the configuration."""


class MailNotSentError(MailError):
    """A send that did not happen, for certain: the provider said no before it took the
    message, or was never asked. Trying again sends nothing twice. Any other error out of
    a send leaves open whether the message went out."""


class MailDraftGoneError(MailNotSentError):
    """The mailbox no longer holds the draft that was to be sent."""


class MailProvider(Protocol):
    @property
    def follows_changes(self) -> bool:
        """Whether the provider keeps a record of changes that `changes` can be asked for.

        Gmail does. Plain IMAP does not: there the mailbox is kept up to date by passes
        over its window, in which `list_recent` says what state each message is in, and
        `changes` is never called."""
        ...

    @property
    def ids_last(self) -> bool:
        """Whether a message keeps its ID for as long as it exists. Gmail's do. On an IMAP
        server a folder can be numbered anew, and then every ID is a new one.

        It decides what a look at the whole window leaves in the copy. Where IDs last, a
        stored message outside the window still names a real message, and stays. Where
        they do not, it may name nothing any more, and leaves the copy."""
        ...

    async def current_cursor(self) -> str:
        """A cursor for the mailbox as it is now. With a record of changes, the changes
        after it can be asked for. Without one, it only tells whether the provider still
        names the messages the way it did: when it differs from the one before, every
        message has a new ID and everything is looked at again."""
        ...

    async def list_recent(self, *, since: datetime, page: str | None) -> Listing:
        """A page of the messages in the inbox or in sent mail received after `since`."""
        ...

    async def fetch(self, provider_id: str) -> MessageMeta | None:
        """A message as it is now, or None if it no longer exists."""
        ...

    async def changes(self, *, cursor: str, page: str | None) -> Changes:
        """A page of what changed since `cursor`. Raises `CursorExpiredError` if the
        provider has forgotten that far back."""
        ...


class MailReader(Protocol):
    async def content(self, provider_id: str) -> MessageContent | None:
        """What a message says, as text, and what is attached to it. None if the message
        no longer exists. Nothing about the message is changed by reading it: it is not
        marked as read."""
        ...


class MailWriter(Protocol):
    """What can be changed about one message. Each change can be undone by the owner, and
    doing one twice leaves the message as doing it once. Each returns False if the message
    no longer exists."""

    async def mark_read(self, provider_id: str) -> bool: ...

    async def add_labels(self, provider_id: str, names: Sequence[str]) -> bool:
        """Give the message these labels, by the names the owner sees. A label that does
        not exist yet is made.

        Gmail has labels: a message carries any number of them and stays where it is. An
        IMAP server has folders and no labels. There a label is kept by this system, and
        this changes nothing at the server: it only says whether the message is there."""
        ...

    async def archive(self, provider_id: str, under: str | None = None) -> bool:
        """Take the message out of the inbox. It stays in the mailbox. On a server that
        has folders and no labels, the message goes to the folder that is named like the
        label `under`, which has to be given."""
        ...


class MailDrafter(Protocol):
    """Writes into a mailbox's drafts. Nothing here sends anything: a draft stays where it
    is until the owner sends it or throws it away."""

    async def find_draft(self, reply: ReplyDraft) -> str | None:
        """The provider's ID of the draft in the mailbox that is this reply, or None
        if the mailbox holds none."""
        ...

    async def create_draft(self, reply: ReplyDraft) -> str | None:
        """Put the reply into the mailbox's drafts. Returns the provider's ID of the
        draft, or None if the message it answers no longer exists."""
        ...


class MailSender(Protocol):
    """Sends a draft the mailbox holds. Only the owner's own request gets here, with the
    reply he was shown and approved."""

    async def draft_differs(self, reply: ReplyDraft, draft_id: str) -> str | None:
        """What about the draft in the mailbox is no longer as it was written, as one
        fixed word of `core.mail.reply`, such as `recipient` or `gone`. None if the
        mailbox holds it still exactly as written: to the same one address and nobody
        else, with the same subject and the same text. A draft that was changed in a
        mail program is not this draft any more."""
        ...

    async def send_draft(self, reply: ReplyDraft, draft_id: str) -> str | None:
        """Send the draft. Returns the provider's ID of the message that was sent, where
        it gives one.

        Raises `MailNotSentError` when it is certain that nothing was sent. Any other
        error leaves that open, and the caller must not try again by itself."""
        ...

    async def file_sent(self, reply: ReplyDraft, draft_id: str) -> bool:
        """After `send_draft` said yes: see that the message is in the folder of sent
        mail and the draft no longer among the drafts. True if both are so. A provider
        that does this itself when it sends, as Gmail does, has nothing to do here.

        Nothing that goes wrong here unsends the message. It is said, and no more."""
        ...
