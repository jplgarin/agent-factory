"""The interface to a mailbox (SPEC 1, 2.10). Gmail and iCloud are adapters of it, and a
Microsoft Graph adapter can be added without touching anything that uses it.

This is the part a sync needs. Reading a body and changing a mailbox come with the mail
tools.
"""

from datetime import datetime
from typing import Protocol

from core.mail.models import Changes, Listing, MessageMeta


class MailError(Exception):
    """A mailbox could not be read. Never carries message content or a credential."""


class CursorExpiredError(MailError):
    """The provider no longer has the changes since the cursor. The mailbox must be looked
    at in full again."""


class MailAuthError(MailError):
    """The provider refuses the credential. The mailbox needs authorising again, and
    trying again with the same credential is pointless."""


class MailRateLimitedError(MailError):
    """The provider asks for fewer requests. Stop and come back later."""


class MailUnavailableError(MailError):
    """No usable answer: the network, a server error or an unexpected reply."""


class MailProvider(Protocol):
    async def current_cursor(self) -> str:
        """A cursor for the mailbox as it is now. Changes after it can be asked for."""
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
