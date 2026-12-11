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
        "    drafts_folder: Drafts\n"
    )
    plain, named = load_mailboxes(write(tmp_path, text), Space.PERSONAL)
    # Apple: the name is usually the part of the address before the @.
    assert (plain.login_name, plain.sent_folder) == ("alex.example", None)
    assert (named.login_name, named.sent_folder) == ("other@example.org", "Sent Messages")
    assert (plain.drafts_folder, named.drafts_folder) == (None, "Drafts")
    # Like the address, they stay out of what a mailbox prints.
    assert "other@example.org" not in repr(named)
    assert "Sent Messages" not in repr(named)


def test_a_mailbox_is_in_shadow_mode_unless_its_file_says_otherwise(tmp_path: Path) -> None:
    text = (
        "mailboxes:\n"
        "  - {id: quiet, provider: gmail, address: quiet@example.com}\n"
        "  - {id: stated, provider: gmail, address: stated@example.com, shadow: true}\n"
        "  - {id: live, provider: gmail, address: live@example.com, shadow: false}\n"
        "  - {id: apple, provider: icloud, address: apple@example.org}\n"
    )
    mailboxes = load_mailboxes(write(tmp_path, text), Space.PERSONAL)
    assert [(m.id, m.shadow) for m in mailboxes] == [
        ("quiet", True),
        ("stated", True),
        ("live", False),
        ("apple", True),
    ]
    # In the example every mailbox is, and none of them says so: it is how one starts.
    for space in Space:
        assert all(mailbox.shadow for mailbox in load_mailboxes(EXAMPLE, space))
    # And so is a mailbox that anything else builds without saying.
    built = Mailbox(
        id="a", space=Space.PERSONAL, provider=MailProviderKind.GMAIL, address="a@example.com"
    )
    assert built.shadow is True


@pytest.mark.parametrize("value", ["0", "'false'", "'no'", "null", "1", "'off'", "[]", "maybe"])
def test_shadow_mode_is_switched_only_by_a_plain_true_or_false(tmp_path: Path, value: str) -> None:
    text = f"mailboxes: [{{id: a, provider: gmail, address: a@example.com, shadow: {value}}}]"
    with pytest.raises(ConfigFileError, match="shadow"):
        load_mailboxes(write(tmp_path, text), Space.PERSONAL)


def test_nothing_is_sent_from_a_mailbox_unless_its_file_says_so(tmp_path: Path) -> None:
    text = (
        "mailboxes:\n"
        "  - {id: quiet, provider: gmail, address: quiet@example.com}\n"
        "  - {id: stated, provider: gmail, address: stated@example.com, sending: false}\n"
        "  - {id: sends, provider: gmail, address: sends@example.com, sending: true}\n"
        "  - {id: apple, provider: icloud, address: apple@example.org, sending: true}\n"
    )
    mailboxes = load_mailboxes(write(tmp_path, text), Space.PERSONAL)
    assert [(m.id, m.sending) for m in mailboxes] == [
        ("quiet", False),
        ("stated", False),
        ("sends", True),
        ("apple", True),
    ]
    # Switching it on takes a mailbox out of nothing else: shadow mode is its own switch.
    assert all(mailbox.shadow for mailbox in mailboxes)
    # In the example no mailbox sends, and neither does one that anything else builds.
    for space in Space:
        assert not any(mailbox.sending for mailbox in load_mailboxes(EXAMPLE, space))
    built = Mailbox(
        id="a", space=Space.PERSONAL, provider=MailProviderKind.GMAIL, address="a@example.com"
    )
    assert built.sending is False


def test_no_mailbox_is_sorted_by_the_agent_unless_its_file_says_so(tmp_path: Path) -> None:
    text = (
        "mailboxes:\n"
        "  - {id: quiet, provider: gmail, address: quiet@example.com}\n"
        "  - {id: stated, provider: gmail, address: stated@example.com, triage: false}\n"
        "  - {id: sorted, provider: gmail, address: sorted@example.com, triage: true}\n"
        "  - {id: apple, provider: icloud, address: apple@example.org, triage: true}\n"
    )
    mailboxes = load_mailboxes(write(tmp_path, text), Space.PERSONAL)
    assert [(m.id, m.triage) for m in mailboxes] == [
        ("quiet", False),
        ("stated", False),
        ("sorted", True),
        ("apple", True),
    ]
    # Sorting changes nothing in a mailbox: it leaves shadow mode and sending as they are.
    assert all(mailbox.shadow and not mailbox.sending for mailbox in mailboxes)
    for space in Space:
        assert not any(mailbox.triage for mailbox in load_mailboxes(EXAMPLE, space))
    # Nor is one that anything else builds: a test, or a mailbox of a kind yet to come.
    built = Mailbox(
        id="a", space=Space.PERSONAL, provider=MailProviderKind.GMAIL, address="a@example.com"
    )
    assert built.triage is False


@pytest.mark.parametrize("value", ["1", "'true'", "'yes'", "null", "0", "'on'", "[]", "maybe"])
def test_sorting_is_switched_only_by_a_plain_true_or_false(tmp_path: Path, value: str) -> None:
    text = f"mailboxes: [{{id: a, provider: gmail, address: a@example.com, triage: {value}}}]"
    with pytest.raises(ConfigFileError, match="triage"):
        load_mailboxes(write(tmp_path, text), Space.PERSONAL)


@pytest.mark.parametrize("value", ["1", "'true'", "'yes'", "null", "0", "'on'", "[]", "maybe"])
def test_sending_is_switched_only_by_a_plain_true_or_false(tmp_path: Path, value: str) -> None:
    text = f"mailboxes: [{{id: a, provider: gmail, address: a@example.com, sending: {value}}}]"
    with pytest.raises(ConfigFileError, match="sending"):
        load_mailboxes(write(tmp_path, text), Space.PERSONAL)


def test_a_mailbox_of_either_kind_can_leave_shadow_mode(tmp_path: Path) -> None:
    text = (
        "mailboxes:\n"
        "  - {id: g, provider: gmail, address: g@example.com, shadow: false}\n"
        "  - {id: a, provider: icloud, address: a@example.org, shadow: false}\n"
    )
    mailboxes = load_mailboxes(write(tmp_path, text), Space.PERSONAL)
    assert [(m.id, m.provider.value, m.shadow) for m in mailboxes] == [
        ("g", "gmail", False),
        ("a", "icloud", False),
    ]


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
        # The same for the folder of drafts, which is not the one of sent mail either.
        f"mailboxes: [{{id: a, provider: gmail, address: {SECRET_ADDRESS},"
        " drafts_folder: Drafts}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS},"
        " drafts_folder: inbox}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS},"
        " drafts_folder: 'Private '}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS}, drafts_folder: ''}}]",
        f"mailboxes: [{{id: a, provider: icloud, address: {SECRET_ADDRESS},"
        " sent_folder: Mail, drafts_folder: Mail}]",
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


def test_an_icloud_mailbox_logs_in_to_send_with_its_whole_address() -> None:
    """Apple asks for the part before the @ to read mail, and for the whole address to
    send it. A `login` that is a whole address is the account's name for both."""

    def box(login: str | None = None) -> Mailbox:
        return Mailbox(
            id="a",
            space=Space.PERSONAL,
            provider=MailProviderKind.ICLOUD,
            address="alex.example@example.org",
            login=login,
        )

    plain = box()
    assert (plain.login_name, plain.send_login_name) == ("alex.example", "alex.example@example.org")
    short = box(login="alex")
    assert (short.login_name, short.send_login_name) == ("alex", "alex.example@example.org")
    whole = box(login="primary@example.net")
    assert (whole.login_name, whole.send_login_name) == ("primary@example.net",) * 2
