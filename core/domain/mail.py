"""Mailboxes (SPEC 1, 5).

A mailbox belongs to one space and is named by an ID everywhere: in agent permissions, tool
arguments, the audit log and the database. Its address lives only in the private
configuration.
"""

from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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
    # For a mailbox read over IMAP. The name to log in with, where it is not the part of
    # the address before the @, which is what Apple names for iCloud Mail.
    login: str | None = Field(default=None, min_length=1, max_length=254, repr=False)
    # The folder that holds sent mail, where the server does not mark one as such.
    sent_folder: str | None = Field(default=None, min_length=1, max_length=200, repr=False)
    # The folder a reply is put into as a draft, where the server does not mark one.
    drafts_folder: str | None = Field(default=None, min_length=1, max_length=200, repr=False)
    # Shadow mode (SPEC 5.2): what a tool would change in the mailbox is recorded, and
    # nothing is changed. It is on unless the owner switches it off in the configuration.
    shadow: bool = True
    # Whether the owner may have a draft of this mailbox sent with `af mail send`. Off
    # unless the owner switches it on in the configuration. No agent can send either way.
    sending: bool = False
    # Whether the email agent is given this mailbox's new messages to sort (SPEC 5.2).
    # Off unless the owner switches it on: sorting sends what a message says to the
    # model's provider, and each message costs a little.
    triage: bool = False

    @field_validator("address")
    @classmethod
    def _one_plain_address(cls, value: str) -> str:
        local, at, domain = value.partition("@")
        if not (local and at and "." in domain) or any(c.isspace() or c in "<>," for c in value):
            raise ValueError("not an email address")
        return value.lower()

    @field_validator("login")
    @classmethod
    def _one_word(cls, value: str | None) -> str | None:
        if value is not None and any(c.isspace() or not c.isprintable() for c in value):
            raise ValueError("not a login name")
        return value

    @field_validator("sent_folder", "drafts_folder")
    @classmethod
    def _a_folder_name(cls, value: str | None) -> str | None:
        if value is not None and (value != value.strip() or not value.isprintable()):
            raise ValueError("not a folder name")
        if value is not None and value.upper() == "INBOX":
            # The inbox is copied as the inbox. Named as the folder of sent mail too,
            # every message of it would be kept twice. Named as the one for drafts, a
            # reply nobody sent would lie among the mail that was received.
            raise ValueError("neither folder can be the inbox")
        return value

    @model_validator(mode="after")
    def _imap_settings_only_for_imap(self) -> Self:
        named = self.login or self.sent_folder or self.drafts_folder
        if self.provider is not MailProviderKind.ICLOUD and named:
            raise ValueError("login and the folders are for a mailbox read over IMAP")
        if self.drafts_folder is not None and self.drafts_folder == self.sent_folder:
            # A draft among sent mail would be copied as mail that was sent.
            raise ValueError("drafts and sent mail cannot be the same folder")
        return self

    @property
    def login_name(self) -> str:
        """What to log in with over IMAP."""
        return self.login or self.address.partition("@")[0]

    @property
    def send_login_name(self) -> str:
        """What to log in with for sending. Apple asks for the whole address there, and
        for the part before the @ to read. A `login` that is a whole address is that
        account's name for both."""
        return self.login if self.login is not None and "@" in self.login else self.address

    def is_address(self, other: str) -> bool:
        """Whether `other` is this mailbox's address. Providers report it in any case."""
        return other.strip().lower() == self.address
