from datetime import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from apps.shared.messaging import DEFAULT_BRIEF_AT, OFF, Messaging, load_messaging
from apps.shared.space_config import ConfigFileError
from core.domain.space import Space
from core.messaging.models import Channel

CHAT = "1000000001"


def write(root: Path, body: str, space: Space = Space.PERSONAL) -> Path:
    folder = root / "spaces" / space.value
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "messaging.yaml").write_text(body, encoding="utf-8")
    return root


def test_a_space_without_the_file_says_nothing(tmp_path: Path) -> None:
    # The owner's switch, and not a default: a channel carries what his mail did out of
    # his machine to somebody else's.
    assert load_messaging(tmp_path, Space.PERSONAL) == OFF
    assert OFF.enabled is False


def test_a_channel_starts_in_shadow_mode_like_a_mailbox(tmp_path: Path) -> None:
    write(tmp_path, f"enabled: true\nchannel: telegram\nto: '{CHAT}'\n")
    read = load_messaging(tmp_path, Space.PERSONAL)
    assert (read.enabled, read.channel, read.to) == (True, Channel.TELEGRAM, CHAT)
    assert read.shadow is True
    assert read.brief_at == DEFAULT_BRIEF_AT == time(8, 0)


def test_who_wrote_is_said_only_once_the_owner_writes_it(tmp_path: Path) -> None:
    write(tmp_path, f"enabled: true\nto: '{CHAT}'\n")
    assert load_messaging(tmp_path, Space.PERSONAL).senders is False
    write(tmp_path, f"enabled: true\nto: '{CHAT}'\nsenders: true\n")
    assert load_messaging(tmp_path, Space.PERSONAL).senders is True


def test_the_hour_of_the_brief_is_the_owners_to_set(tmp_path: Path) -> None:
    write(tmp_path, f"enabled: true\nto: '{CHAT}'\nshadow: false\nbrief_at: '06:30'\n")
    read = load_messaging(tmp_path, Space.PERSONAL)
    assert (read.brief_at, read.shadow) == (time(6, 30), False)


def test_a_space_reads_its_own_file_and_not_the_others(tmp_path: Path) -> None:
    write(tmp_path, f"enabled: true\nto: '{CHAT}'\n", Space.PERSONAL)
    assert load_messaging(tmp_path, Space.PERSONAL).enabled is True
    assert load_messaging(tmp_path, Space.SYNAPTION) == OFF


def test_a_channel_switched_on_without_a_destination_is_refused(tmp_path: Path) -> None:
    write(tmp_path, "enabled: true\nchannel: telegram\n")
    with pytest.raises(ConfigFileError) as refusal:
        load_messaging(tmp_path, Space.PERSONAL)
    # Its own sentence: a field nobody filled in is not a field filled in wrongly, and
    # "a chat id is a whole number" explains nothing to somebody who wrote none.
    assert str(refusal.value) == (
        "spaces/personal/messaging.yaml: to: a destination is needed once the channel is enabled"
    )


@pytest.mark.parametrize("to", ["+44 1632 960123", "@joan", "", "not a chat"])
def test_a_destination_telegram_cannot_reach_is_refused(tmp_path: Path, to: str) -> None:
    write(tmp_path, f"enabled: true\nchannel: telegram\nto: '{to}'\n")
    with pytest.raises(ConfigFileError):
        load_messaging(tmp_path, Space.PERSONAL)


@pytest.mark.parametrize("to", ["1000000001", "-1001234567890"])
def test_a_chat_id_is_what_telegram_takes(tmp_path: Path, to: str) -> None:
    write(tmp_path, f"enabled: true\nchannel: telegram\nto: '{to}'\n")
    assert load_messaging(tmp_path, Space.PERSONAL).to == to


@pytest.mark.parametrize("to", ["1000000001", "00441632960123", "+44-1632-960123"])
def test_a_destination_whatsapp_cannot_reach_is_refused(tmp_path: Path, to: str) -> None:
    write(tmp_path, f"enabled: true\nchannel: whatsapp\nto: '{to}'\n")
    with pytest.raises(ConfigFileError):
        load_messaging(tmp_path, Space.PERSONAL)


def test_a_telephone_number_is_what_whatsapp_takes(tmp_path: Path) -> None:
    write(tmp_path, "enabled: true\nchannel: whatsapp\nto: '+441632960123'\n")
    read = load_messaging(tmp_path, Space.PERSONAL)
    assert (read.channel, read.to) == (Channel.WHATSAPP, "+441632960123")


def test_a_destination_without_the_channel_switched_on_is_left_alone(tmp_path: Path) -> None:
    # Nothing is carried while it is off, so there is nothing to check.
    write(tmp_path, "enabled: false\nto: ''\n")
    assert load_messaging(tmp_path, Space.PERSONAL).enabled is False


@pytest.mark.parametrize(
    "body",
    [
        "enabled: yes please\n",
        "channel: signal\nenabled: true\nto: '1'\n",
        "enabled: true\nto: '1'\nbrief_at: 'half past eight'\n",
        "enabled: true\nto: '1'\nwhat: ever\n",
    ],
)
def test_a_mistake_in_the_file_names_the_file_and_the_field(tmp_path: Path, body: str) -> None:
    write(tmp_path, body)
    with pytest.raises(ConfigFileError) as refusal:
        load_messaging(tmp_path, Space.PERSONAL)
    assert "spaces/personal/messaging.yaml" in str(refusal.value)


@pytest.mark.parametrize("body", ["{\n", "- a list\n", "a string\n"])
def test_a_file_that_is_not_a_mapping_is_refused(tmp_path: Path, body: str) -> None:
    write(tmp_path, body)
    with pytest.raises(ConfigFileError):
        load_messaging(tmp_path, Space.PERSONAL)


def test_nothing_of_the_file_reaches_the_message_of_an_error(tmp_path: Path) -> None:
    write(tmp_path, "enabled: true\nchannel: telegram\nto: 'a-secret-looking-value'\n")
    with pytest.raises(ConfigFileError) as refusal:
        load_messaging(tmp_path, Space.PERSONAL)
    assert "a-secret-looking-value" not in str(refusal.value)


def test_the_settings_cannot_be_changed_once_read() -> None:
    read = Messaging()
    with pytest.raises(ValidationError, match=r"[Ff]rozen"):
        read.enabled = True  # type: ignore[misc]
