from pathlib import Path

import pytest

from apps.shared.conversation import OFF, load_conversation
from apps.shared.space_config import ConfigFileError
from core.domain.space import Space

ROOT = Path(__file__).resolve().parents[2]


def write(root: Path, body: str, space: Space = Space.PERSONAL) -> Path:
    folder = root / "spaces" / space.value
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "conversation.yaml").write_text(body, encoding="utf-8")
    return root


def test_a_space_without_the_file_listens_to_nothing(tmp_path: Path) -> None:
    assert load_conversation(tmp_path, Space.PERSONAL) == OFF
    assert (OFF.enabled, OFF.shadow, OFF.files, OFF.sentences) == (False, True, False, False)


def test_listening_starts_in_shadow_mode_like_everything_new(tmp_path: Path) -> None:
    write(tmp_path, "enabled: true\n")
    read = load_conversation(tmp_path, Space.PERSONAL)
    assert (read.enabled, read.shadow) == (True, True)
    write(tmp_path, "enabled: true\nshadow: false\n")
    assert load_conversation(tmp_path, Space.PERSONAL).shadow is False


def test_the_example_file_can_be_read_and_listens_to_nothing() -> None:
    read = load_conversation(ROOT / "config.example", Space.PERSONAL)
    assert (read.enabled, read.shadow) == (False, True)


def test_files_are_sent_only_once_the_owner_writes_that_they_may_be(tmp_path: Path) -> None:
    write(tmp_path, "enabled: true\n")
    assert load_conversation(tmp_path, Space.PERSONAL).files is False
    write(tmp_path, "enabled: true\nfiles: true\n")
    assert load_conversation(tmp_path, Space.PERSONAL).files is True


def test_a_space_reads_its_own_file_and_not_the_others(tmp_path: Path) -> None:
    write(tmp_path, "enabled: true\n", Space.PERSONAL)
    assert load_conversation(tmp_path, Space.SYNAPTION) == OFF


@pytest.mark.parametrize(
    "body",
    ["enabled: yes please\n", "enabled: true\nowner: '1000000001'\n", "- enabled\n", ": :\n"],
)
def test_a_file_that_cannot_be_read_says_which_and_not_what_is_in_it(
    tmp_path: Path, body: str
) -> None:
    write(tmp_path, body)
    with pytest.raises(ConfigFileError) as problem:
        load_conversation(tmp_path, Space.PERSONAL)
    assert "spaces/personal/conversation.yaml" in str(problem.value)
    assert "1000000001" not in str(problem.value)
