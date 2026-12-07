"""Mailboxes (SPEC 1, 5).

A mailbox belongs to one space and is named by an ID everywhere: in agent permissions, tool
arguments, the audit log and the database. Its address lives only in the private
configuration.
"""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.domain.space import Space

MAILBOX_ID_PATTERN = r"^[a-z][a-z0-9_]{0,62}$"


class MailProviderKind(StrEnum):
    # The Gmail API, for consumer Gmail and for Google Workspace alike.
    GMAIL = "gmail"
    # IMAP with an app-specific password.
    ICLOUD = "icloud"


class Mailbox(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=MAILBOX_ID_PATTERN)
    space: Space
    provider: MailProviderKind
    # Personal data. Kept out of `repr`, so it does not reach a log or an error by accident.
    address: str = Field(min_length=3, max_length=254, repr=False)

    @field_validator("address")
    @classmethod
    def _one_plain_address(cls, value: str) -> str:
        local, at, domain = value.partition("@")
        if not (local and at and "." in domain) or any(c.isspace() or c in "<>," for c in value):
            raise ValueError("not an email address")
        return value.lower()

    def is_address(self, other: str) -> bool:
        """Whether `other` is this mailbox's address. Providers report it in any case."""
        return other.strip().lower() == self.address
