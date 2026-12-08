"""A space's mailboxes come from its own folder of the private configuration (SPEC 1)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from apps.shared.mailboxes import load_mailboxes
from apps.shared.space_config import ConfigFileError
from core.domain.mail import Mailbox, MailProviderKind
from core.domain.space import Space

EXAMPLE = Path(__file__).resolve().parents[2] / "config.example"


def write(tmp_path: Path, text: str, space: Space = Space.PERSONAL) -> Path:
    folder = tmp_path / "spaces" / space.value
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "mailboxes.yaml").write_text(text)
    return tmp_path


def test_the_example_configuration_has_the_three_mailboxes_each_in_its_own_space() -> None:
    personal = load_mailboxes(EXAMPLE, Space.PERSONAL)
    synaption = load_mailboxes(EXAMPLE, Space.SYNAPTION)
    assert [(m.id, m.provider, m.space) for m in personal] == [
        ("personal_gmail", MailProviderKind.GMAIL, Space.PERSONAL),
        ("personal_icloud", MailProviderKind.ICLOUD, Space.PERSONAL),
    ]
    assert [(m.id, m.provider, m.space) for m in synaption] == [
        ("synaption_workspace", MailProviderKind.GMAIL, Space.SYNAPTION)
    ]
    # A worker is given only its own space's folder, so no file names both spaces.
    assert not (EXAMPLE / "mailboxes.yaml").exists()


def test_a_space_without_the_file_has_no_mailboxes(tmp_path: Path) -> None:
    assert load_mailboxes(tmp_path, Space.PERSONAL) == ()
    write(tmp_path, "mailboxes: []\n")
    assert load_mailboxes(tmp_path, Space.PERSONAL) == ()
    assert load_mailboxes(tmp_path, Space.SYNAPTION) == ()


def test_a_mailbox_belongs_to_the_space_whose_folder_names_it(tmp_path: Path) -> None:
    text = "mailboxes:\n  - {id: box, provider: gmail, address: Someone@Example.com}\n"
    write(tmp_path, text, Space.SYNAPTION)
    (mailbox,) = load_mailboxes(tmp_path, Space.SYNAPTION)
    assert (mailbox.space, mailbox.address) == (Space.SYNAPTION, "someone@example.com")
    assert load_mailboxes(tmp_path, Space.PERSONAL) == ()


def test_a_mailbox_read_over_imap_may_name_its_login_and_its_sent_folder(tmp_path: Path) -> None:
    text = (
        "mailboxes:\n"
        "  - {id: plain, provider: icloud, address: Alex.Example@example.org}\n"
        "  - id: named\n    provider: icloud\n    address: other@example.org\n"
        "    login: other@example.org\n    sent_folder: Sent Messages\n"
    )
    plain, named = load_mailboxes(write(tmp_path, text), Space.PERSONAL)
    # Apple: the name is usually the part of the address before the @.
    assert (plain.login_name, plain.sent_folder) == ("alex.example", None)
    assert (named.login_name, named.sent_folder) == ("other@example.org", "Sent Messages")
    # Like the address, they stay out of what a mailbox prints.
    assert "other@example.org" not in repr(named)
    assert "Sent Messages" not in repr(named)


SECRET_ADDRESS = "very.private@example.net"


@pytest.mark.parametrize(
    "text",
    [
        "mailboxes: [{id: a, provider: gmail}]",
        f"mailboxes: [{{id: A, provider: gmail, address: {SECRET_ADDRESS}}}]",
        f"mailboxes: [{{id: a, provider: outlook, address: {SECRET_ADDRESS}}}]",
        f"mailboxes: [{{id: a, provider: gmail, address: {SECRET_ADDRESS}, space: synaption}}]",
        f"mailboxes: [{{id: a, provider: gmail, address: '{SECRET_ADDRESS} x'}}]",
        f"mailboxes: [{{id: a, provider: gmail, address: '<{SECRET_ADDRESS}>'}}]",
        "mailboxes: [{id: a, provider: gmail, address: no-at-sign.example.net}]",
        f"mailboxes: [{{id: a, provider: gmail, address: {SECRET_ADDRESS}}},"
        f" {{id: a, provider: icloud, address: other@example.net}}]",
        f"mailboxes: [{{id: a, provider: gmail, address: {SECRET_ADDRESS}}},"
        f" {{id: b, provider: icloud, address: {SECRET_ADDRESS.upper()}}}]",
        # A login and a sent folder are for IMAP, and each is one plain line.
        f"mailboxes: [{{id: a, provider: gmail, address: {SECRET_ADDRESS}, login: private}}]",
        f"mailboxes: [{{id: a, provider: gmail, address: {SECRET_ADDRESS}, sent_folder: Sent}}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS},"
        " login: 'very private'}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS}, login: ''}}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS}, sent_folder: Inbox}}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS},"
        " sent_folder: ' Private'}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS},"
        ' sent_folder: "Private\\nX"}]',
        f"- {SECRET_ADDRESS}",
        f"mailboxes: [{SECRET_ADDRESS}",
        f"mailbox: [{{id: a, provider: gmail, address: {SECRET_ADDRESS}}}]",
    ],
)
def test_a_wrong_file_is_refused_without_showing_what_is_in_it(tmp_path: Path, text: str) -> None:
    write(tmp_path, text)
    with pytest.raises(ConfigFileError) as refused:
        load_mailboxes(tmp_path, Space.PERSONAL)
    message = str(refused.value)
    assert message.startswith("spaces/personal/mailboxes.yaml: ")
    assert SECRET_ADDRESS not in message.lower()
    assert "private" not in message.lower()


def test_an_address_stays_out_of_what_a_mailbox_prints() -> None:
    mailbox = Mailbox(
        id="personal_gmail",
        space=Space.PERSONAL,
        provider=MailProviderKind.GMAIL,
        address=SECRET_ADDRESS,
    )
    assert SECRET_ADDRESS not in repr(mailbox)
    assert SECRET_ADDRESS not in str(mailbox)
    assert mailbox.is_address(f"  {SECRET_ADDRESS.upper()} ")
    assert not mailbox.is_address("other@example.net")
    assert not mailbox.is_address(SECRET_ADDRESS + ".evil.example")
    with pytest.raises(ValidationError) as refused:
        Mailbox(
            id="x", space=Space.PERSONAL, provider=MailProviderKind.GMAIL, address="a b@c.example"
        )
    assert "a b@c.example" not in str(refused.value.errors(include_input=False))
