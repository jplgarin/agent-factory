"""Reads a space's mailboxes from `spaces/<space>/mailboxes.yaml` of the private
configuration (SPEC 1). The addresses in it are personal data: errors name the file and the
field, never a value."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.mail import MAILBOX_ID_PATTERN, Mailbox, MailProviderKind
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
    drafts_folder: str | None = None
    # Shadow mode is on unless the file says `shadow: false` in so many words. A number
    # or a word in quotes is refused, and not read as a yes or a no.
    shadow: StrictBool = True
    # Sending is off unless the file says `sending: true` in so many words.
    sending: StrictBool = False
    # Sorting by the email agent is off unless the file says `triage: true`.
    triage: StrictBool = False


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
        mailboxes = tuple(
            Mailbox(
                id=entry.id,
                space=space,
                provider=entry.provider,
                address=entry.address,
                login=entry.login,
                sent_folder=entry.sent_folder,
                drafts_folder=entry.drafts_folder,
                shadow=entry.shadow,
                sending=entry.sending,
                triage=entry.triage,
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
