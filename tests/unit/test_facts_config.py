from datetime import date, time, timedelta
from pathlib import Path

import pytest

from apps.shared.facts import DEFAULT_AT, DEFAULT_TOPICS, OFF, load_facts
from apps.shared.messaging import load_messaging
from apps.shared.space_config import ConfigFileError
from apps.worker.facts import topic_of
from core.domain.space import Space

ROOT = Path(__file__).resolve().parents[2]


def write(root: Path, body: str, name: str = "facts.yaml") -> Path:
    folder = root / "spaces" / "personal"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(body, encoding="utf-8")
    return root


def test_a_space_without_the_file_makes_nothing(tmp_path: Path) -> None:
    assert load_facts(tmp_path, Space.PERSONAL) == OFF
    assert OFF.enabled is False


def test_switched_on_it_starts_in_shadow_mode_three_times_a_day(tmp_path: Path) -> None:
    read = load_facts(write(tmp_path, "enabled: true\n"), Space.PERSONAL)
    assert (read.enabled, read.shadow) == (True, True)
    assert read.at == DEFAULT_AT == (time(10, 30), time(14, 0), time(19, 30))
    assert read.topics == DEFAULT_TOPICS


def test_the_example_is_what_a_space_gets_without_changing_it() -> None:
    read = load_facts(ROOT / "config.example", Space.PERSONAL)
    assert read == OFF
    assert (read.at, read.topics) == (DEFAULT_AT, DEFAULT_TOPICS)


@pytest.mark.parametrize("quoted", [True, False])
def test_an_hour_means_what_it_says_with_or_without_quotes(tmp_path: Path, quoted: bool) -> None:
    # YAML reads 10:30 without quotes as the number 630, which is ten minutes past
    # midnight to anything that takes it for seconds.
    hours = '["19:30", "08:05", "10:30"]' if quoted else "[19:30, 08:05, 10:30]"
    read = load_facts(write(tmp_path, f"enabled: true\nat: {hours}\n"), Space.PERSONAL)
    assert read.at == (time(8, 5), time(10, 30), time(19, 30))


def test_the_hour_of_the_brief_means_what_it_says_too(tmp_path: Path) -> None:
    write(tmp_path, "enabled: true\nto: '1000000001'\nbrief_at: 10:30\n", "messaging.yaml")
    assert load_messaging(tmp_path, Space.PERSONAL).brief_at == time(10, 30)


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ("at: []", "at"),
        ("at: ['10:30', '10:30']", "at"),
        ("at: [1500]", "at.0"),
        ("at: [-1]", "at.0"),
        ("at: [true]", "at.0"),
        ("at: ['01:00','02:00','03:00','04:00','05:00','06:00','07:00']", "at"),
        ("topics: []", "topics"),
        ("topics: ['PRIVATE-VALUE" + "x" * 60 + "']", "topics.0"),
        ('topics: ["PRIVATE\\nVALUE"]', "topics.0"),
        ("enabled: 'yes'", "enabled"),
        ("surprise: 1", "surprise"),
    ],
)
def test_a_mistake_names_the_field_and_never_the_value(
    tmp_path: Path, body: str, field: str
) -> None:
    with pytest.raises(ConfigFileError) as refusal:
        load_facts(write(tmp_path, body), Space.PERSONAL)
    assert f"facts.yaml: {field}: " in str(refusal.value)
    assert "PRIVATE" not in str(refusal.value)


@pytest.mark.parametrize("body", ["- a list\n", "at: [unclosed\n"])
def test_a_file_that_is_no_mapping_is_refused(tmp_path: Path, body: str) -> None:
    with pytest.raises(ConfigFileError):
        load_facts(write(tmp_path, body), Space.PERSONAL)


def test_every_subject_comes_round_before_any_comes_back() -> None:
    first = date(2026, 12, 23)
    told = [
        topic_of(DEFAULT_TOPICS, first + timedelta(days=day), nth, 3)
        for day in range(11)
        for nth in range(3)
    ]
    for at in range(0, 33, 11):
        assert set(told[at : at + 11]) == set(DEFAULT_TOPICS)
    # And no subject is tied to one hour of the day.
    assert set(told[0::3]) == set(DEFAULT_TOPICS)
