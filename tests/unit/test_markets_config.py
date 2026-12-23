from datetime import time
from pathlib import Path

import pytest

from apps.shared.markets import OFF, load_markets
from apps.shared.space_config import ConfigFileError
from core.domain.space import Space
from core.markets.models import Instrument

ROOT = Path(__file__).resolve().parents[2]


def write(root: Path, body: str) -> Path:
    folder = root / "spaces" / "personal"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "markets.yaml").write_text(body, encoding="utf-8")
    return root


def test_a_space_without_the_file_asks_nothing(tmp_path: Path) -> None:
    assert load_markets(tmp_path, Space.PERSONAL) == OFF
    assert (OFF.enabled, OFF.shadow) == (False, True)


def test_switched_on_it_starts_in_shadow_mode_with_every_market(tmp_path: Path) -> None:
    read = load_markets(write(tmp_path, "enabled: true\nat: 8:30\n"), Space.PERSONAL)
    # An hour without quotes is read as it is written.
    assert (read.enabled, read.shadow, read.at) == (True, True, time(8, 30))
    assert read.show == tuple(Instrument)


def test_the_example_is_switched_off_and_shows_everything_there_is() -> None:
    read = load_markets(ROOT / "config.example", Space.PERSONAL)
    assert read == OFF


def test_the_owner_says_what_is_told_and_in_which_order(tmp_path: Path) -> None:
    read = load_markets(write(tmp_path, "show: [bitcoin, gold]\n"), Space.PERSONAL)
    assert read.show == (Instrument.BITCOIN, Instrument.GOLD)


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("show: [ftse_secret]\n", "show"),
        ("show: []\n", "show"),
        ("show: [gold, gold]\n", "show: market_repeats"),
        ("at: ['08:30']\n", "at"),
        ("at: 9999\n", "at"),
        ("enabled: 'yes'\n", "enabled"),
        ("key: ftse_secret\n", "key"),
        ("- a list\n", "must be a YAML mapping"),
        ("enabled: [", "not valid YAML"),
    ],
)
def test_a_file_that_is_wrong_says_where_and_never_what(
    tmp_path: Path, body: str, problem: str
) -> None:
    with pytest.raises(ConfigFileError) as error:
        load_markets(write(tmp_path, body), Space.PERSONAL)
    assert problem in str(error.value)
    assert "spaces/personal/markets.yaml" in str(error.value)
    assert "ftse_secret" not in str(error.value)
