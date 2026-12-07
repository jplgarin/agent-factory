"""What the worker writes down about an error in a sync that nobody foresaw
(apps/worker/mail_sync.py): where it was raised, and nothing of what it said."""

import json

import pytest
import yaml

from apps.worker.mail_sync import MAX_TRACE_FRAMES, _raised_at  # pyright: ignore[reportPrivateUsage]

PRIVATE = "A private subject line out of a mailbox"


def _caught(raiser: object) -> BaseException:
    assert callable(raiser)
    try:
        raiser()
    except Exception as error:
        return error
    raise AssertionError("it did not raise")


def _in_a_library() -> None:
    yaml.safe_load("{" + PRIVATE)


def _in_the_standard_library() -> None:
    json.loads("{" + PRIVATE)


def _deep(depth: int) -> None:
    if depth:
        _deep(depth - 1)
    raise ValueError(PRIVATE)


def test_an_error_is_placed_by_file_line_and_function_only() -> None:
    places = _raised_at(_caught(lambda: _deep(0)))
    assert [place.split(":")[0] for place in places] == ["tests/unit/test_mail_sync_log.py"] * 3
    assert places[-1].endswith(" _deep")
    assert PRIVATE not in "".join(places)


@pytest.mark.parametrize(
    ("raiser", "last"),
    [
        # A library is named from its package on, without where it is installed.
        (_in_a_library, "yaml/"),
        # Anything else by its file name alone.
        (_in_the_standard_library, "decoder.py"),
    ],
)
def test_the_line_that_raised_is_named_even_when_it_is_not_this_projects(
    raiser: object, last: str
) -> None:
    places = _raised_at(_caught(raiser))
    assert places[0].startswith("tests/unit/test_mail_sync_log.py:")
    assert places[-1].startswith(last)
    assert all(not place.startswith("/") and "site-packages" not in place for place in places)
    assert PRIVATE not in "".join(places)


def test_a_long_way_down_is_cut_to_its_last_lines() -> None:
    places = _raised_at(_caught(lambda: _deep(40)))
    assert len(places) == MAX_TRACE_FRAMES
    assert all(place.endswith(" _deep") for place in places)


def test_an_error_that_was_never_raised_has_no_place() -> None:
    assert _raised_at(ValueError(PRIVATE)) == []
