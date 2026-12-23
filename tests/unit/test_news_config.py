from datetime import time
from pathlib import Path

import pytest

from apps.shared.news import DEFAULT_SECTIONS, MAX_FEEDS, OFF, load_news
from apps.shared.space_config import ConfigFileError
from core.domain.space import Space
from core.news.models import FeedRef

ROOT = Path(__file__).resolve().parents[2]
ONE = """
outlets:
  - name: Alpha
    feeds:
      - {section: world, url: "https://alpha.example/rss"}
"""


def write(root: Path, body: str) -> Path:
    folder = root / "spaces" / "personal"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "news.yaml").write_text(body, encoding="utf-8")
    return root


def test_a_space_without_the_file_reads_nothing(tmp_path: Path) -> None:
    assert load_news(tmp_path, Space.PERSONAL) == OFF
    assert (OFF.enabled, OFF.feeds()) == (False, ())


def test_switched_on_it_starts_in_shadow_mode_once_a_day(tmp_path: Path) -> None:
    read = load_news(write(tmp_path, "enabled: true\nat: [8:15]" + ONE), Space.PERSONAL)
    assert (read.enabled, read.shadow, read.per_section) == (True, True, 2)
    # An hour without quotes is read as it is written.
    assert read.at == (time(8, 15),)
    assert read.sections == DEFAULT_SECTIONS
    assert read.feeds() == (
        FeedRef(outlet="Alpha", section="world", url="https://alpha.example/rss"),
    )
    assert read.order() == ("Alpha",)


def test_the_example_is_switched_off_and_names_the_outlets_in_order() -> None:
    read = load_news(ROOT / "config.example", Space.PERSONAL)
    assert (read.enabled, read.shadow) == (False, True)
    assert read.order()[0] == "BBC News"
    assert len(read.order()) == 11
    assert {feed.section for feed in read.feeds()} == set(DEFAULT_SECTIONS)


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("enabled: true\n", "(root): switched_on_with_no_outlets"),
        (ONE + "sections: [science]\n", "(root): feed_of_a_section_not_in_sections"),
        (ONE.replace("https://", "http://"), "url: not_a_plain_https_address"),
        (ONE.replace("alpha.example", "127.0.0.1"), "url: not_a_plain_https_address"),
        (ONE.replace("alpha.example", "alpha.example:8443"), "url: not_a_plain_https_address"),
        (ONE.replace("alpha.example", "user:pw@alpha.example"), "url: not_a_plain_https_address"),
        (ONE + ONE.replace("outlets:\n", ""), "(root): outlet_repeats"),
        (ONE + ONE.replace("outlets:\n", "").replace("Alpha", "Beta"), "(root): feed_repeats"),
        (ONE + "sections: [world, world]\n", "(root): section_repeats"),
        (ONE + "at: ['08:15', '08:15']\n", "at: hour_repeats"),
        (ONE + "at: ['07:00', '08:00', '09:00', '10:00']\n", "at"),
        (ONE + "per_section: 9\n", "per_section"),
        (ONE + "anything: else\n", "anything"),
        ("- a list\n", "must be a YAML mapping"),
        ("enabled: [", "not valid YAML"),
    ],
)
def test_a_file_that_is_wrong_says_where_and_never_what(
    tmp_path: Path, body: str, problem: str
) -> None:
    with pytest.raises(ConfigFileError) as error:
        load_news(write(tmp_path, body), Space.PERSONAL)
    assert problem in str(error.value)
    assert "spaces/personal/news.yaml" in str(error.value)
    assert "alpha.example" not in str(error.value)


def test_only_so_many_feeds_are_read(tmp_path: Path) -> None:
    outlets = "outlets:\n" + "".join(
        f"  - name: Outlet {o}\n    feeds:\n"
        + "".join(
            f'      - {{section: world, url: "https://o{o}.example/{f}"}}\n' for f in range(8)
        )
        for o in range(MAX_FEEDS // 8 + 1)
    )
    with pytest.raises(ConfigFileError, match="too_many_feeds"):
        load_news(write(tmp_path, outlets), Space.PERSONAL)
