"""Reads a space's mailboxes from `spaces/<space>/mailboxes.yaml` of the private
configuration (SPEC 1). The addresses in it are personal data: errors name the file and the
field, never a value."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.mail import CHANGEABLE, MAILBOX_ID_PATTERN, Mailbox, MailProviderKind
from core.domain.space import Space
from core.domain.tool import validation_problems

MAX_MAILBOXES = 20


class _Entry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=MAILBOX_ID_PATTERN)
    provider: MailProviderKind
    address: str
    login: str | None = None
    sent_folder: str | None = None
    # Shadow mode is on unless the file says `shadow: false` in so many words. A number
    # or a word in quotes is refused, and not read as a yes or a no.
    shadow: StrictBool = True


class _MailboxesFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mailboxes: tuple[_Entry, ...] = Field(max_length=MAX_MAILBOXES)


def load_mailboxes(config_dir: Path, space: Space) -> tuple[Mailbox, ...]:
    """The mailboxes of `space`. The file is optional: a space may have none."""
    relative = f"spaces/{space.value}/mailboxes.yaml"
    if not (config_dir / "spaces" / space.value / "mailboxes.yaml").is_file():
        return ()
    file = read_config_file(config_dir, relative)
    try:
        document = yaml.safe_load(file.data.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        raise ConfigFileError(f"{relative}: not valid YAML") from None
    if not isinstance(document, dict):
        raise ConfigFileError(f"{relative}: must be a YAML mapping")
    try:
        parsed = _MailboxesFile.model_validate(document)
        for entry in parsed.mailboxes:
            if not entry.shadow and entry.provider not in CHANGEABLE:
                # Said in words, with the mailbox named: this is the one line of the file
                # that lets the tools change a mailbox, and a refusal of it should be clear.
                raise ConfigFileError(
                    f"{relative}: mailbox {entry.id}: shadow mode cannot be switched off"
                    " for a mailbox of this kind yet"
                )
        mailboxes = tuple(
            Mailbox(
                id=entry.id,
                space=space,
                provider=entry.provider,
                address=entry.address,
                login=entry.login,
                sent_folder=entry.sent_folder,
                shadow=entry.shadow,
            )
            for entry in parsed.mailboxes
        )
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None
    ids = [mailbox.id for mailbox in mailboxes]
    if len(set(ids)) != len(ids):
        raise ConfigFileError(f"{relative}: a mailbox ID appears twice")
    addresses = [mailbox.address for mailbox in mailboxes]
    if len(set(addresses)) != len(addresses):
        raise ConfigFileError(f"{relative}: an address appears twice")
    return mailboxes
