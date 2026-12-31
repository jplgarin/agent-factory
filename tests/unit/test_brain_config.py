"""Whether a space has a brain, from its own file (docs/BRAIN.md)."""

from pathlib import Path

import pytest

from apps.shared.brain import FILE, OFF, Brain, load_brain
from apps.shared.space_config import ConfigFileError
from core.domain.space import Space

EXAMPLE = Path(__file__).resolve().parents[2] / "config.example"


def write(root: Path, text: str, space: Space = Space.PERSONAL) -> Path:
    folder = root / "spaces" / space.value
    folder.mkdir(parents=True, exist_ok=True)
    (folder / FILE).write_text(text)
    return root


def test_without_the_file_there_is_no_brain(tmp_path: Path) -> None:
    assert load_brain(tmp_path, Space.PERSONAL) is OFF
    assert OFF.enabled is False


def test_the_example_is_off() -> None:
    assert load_brain(EXAMPLE, Space.PERSONAL) == Brain(enabled=False)
    assert load_brain(EXAMPLE, Space.SYNAPTION) is OFF


def test_a_space_reads_its_own_file_and_not_its_neighbours(tmp_path: Path) -> None:
    assert load_brain(write(tmp_path, "enabled: true\n"), Space.PERSONAL).enabled is True
    assert load_brain(tmp_path, Space.SYNAPTION) is OFF


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("enabled: yes please\n", "enabled"),
        ("enabled: true\nowner: 1000000001\n", "owner"),
        ("- enabled\n", "must be a YAML mapping"),
        ("enabled: [\n", "not valid YAML"),
    ],
)
def test_a_bad_file_names_the_file_and_the_field_and_no_value(
    tmp_path: Path, text: str, problem: str
) -> None:
    with pytest.raises(ConfigFileError) as error:
        load_brain(write(tmp_path, text), Space.PERSONAL)
    said = str(error.value)
    assert said.startswith("spaces/personal/brain.yaml: ")
    assert problem in said
    assert "1000000001" not in said
    assert "please" not in said
