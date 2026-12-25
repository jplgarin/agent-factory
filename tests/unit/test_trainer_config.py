"""Whether a space has a trainer, from its own file (docs/TRAINER.md)."""

from pathlib import Path

import pytest

from apps.shared.space_config import ConfigFileError
from apps.shared.trainer import FILE, OFF, Trainer, load_trainer
from core.domain.space import Space

EXAMPLE = Path(__file__).resolve().parents[2] / "config.example"


def write(root: Path, text: str, space: Space = Space.PERSONAL) -> Path:
    folder = root / "spaces" / space.value
    folder.mkdir(parents=True, exist_ok=True)
    (folder / FILE).write_text(text)
    return root


def test_without_the_file_there_is_no_trainer(tmp_path: Path) -> None:
    assert load_trainer(tmp_path, Space.PERSONAL) is OFF
    assert (OFF.enabled, OFF.shadow) == (False, True)


def test_the_example_is_off_and_in_its_shadow_mode() -> None:
    assert load_trainer(EXAMPLE, Space.PERSONAL) == Trainer(enabled=False, shadow=True)
    assert load_trainer(EXAMPLE, Space.SYNAPTION) is OFF


def test_switching_it_on_keeps_the_shadow_mode_until_he_says_otherwise(tmp_path: Path) -> None:
    on = load_trainer(write(tmp_path, "enabled: true\n"), Space.PERSONAL)
    assert (on.enabled, on.shadow) == (True, True)
    kept = load_trainer(write(tmp_path, "enabled: true\nshadow: false\n"), Space.PERSONAL)
    assert (kept.enabled, kept.shadow) == (True, False)
    # A space reads its own file and not its neighbour's.
    assert load_trainer(tmp_path, Space.SYNAPTION) is OFF


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("enabled: yes please\n", "enabled"),
        ("enabled: true\nshadow: 0\n", "shadow"),
        ("enabled: true\nuser: 1000000001\n", "user"),
        ("- enabled\n", "must be a YAML mapping"),
        ("enabled: [\n", "not valid YAML"),
    ],
)
def test_a_bad_file_names_the_file_and_the_field_and_no_value(
    tmp_path: Path, text: str, problem: str
) -> None:
    with pytest.raises(ConfigFileError) as error:
        load_trainer(write(tmp_path, text), Space.PERSONAL)
    said = str(error.value)
    assert said.startswith("spaces/personal/trainer.yaml: ")
    assert problem in said
    assert "1000000001" not in said
    assert "please" not in said
