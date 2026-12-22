"""Which part of a page the checker is shown (docs/FACTS.md)."""

from core.facts.excerpts import excerpts
from core.facts.models import MAX_QUOTE_CHARS

CLAIM = "In August 1986, Lake Nyos in Cameroon released a cloud of gas that killed 1,700 people."
VENTS = "Engineers later installed pipes that let the gas out of the lake slowly."
PAGE = """# Lake Nyos

Lake Nyos is a crater lake in the [Northwest Region](https://evil.example/x) of Cameroon.
It is deep and its water is still.

On 21 August 1986 the lake suddenly gave off a **large cloud** of carbon dioxide. The gas
rolled into the valleys and suffocated 1,746 people and 3,500 animals.

Tourists come to the region for its hills, its markets and its music.

Since 2001 a pipe installed by French engineers lets the gas escape slowly from the bottom.

Subscribe to our newsletter.
"""


def test_the_lines_that_speak_of_each_sentence_are_found_wherever_they_are() -> None:
    first, second = excerpts(PAGE, [CLAIM, VENTS])
    assert "On 21 August 1986 the lake suddenly gave off a large cloud of carbon dioxide." in first
    assert "suffocated 1,746 people" in first
    assert "a pipe installed by French engineers lets the gas escape" in second
    assert "newsletter" not in first + second


def test_what_is_shown_is_the_pages_words_on_one_line_without_its_addresses() -> None:
    (shown,) = excerpts(PAGE, ["Lake Nyos is a crater lake in the Northwest Region of Cameroon."])
    assert "crater lake in the Northwest Region of Cameroon" in shown
    assert "evil.example" not in shown
    assert shown.isprintable()


def test_a_page_about_something_else_gives_nothing() -> None:
    assert excerpts(PAGE, ["Octopuses have three hearts and blue blood in their veins."]) == ()
    assert excerpts("", [CLAIM]) == ()
    assert excerpts(PAGE, ["1986"]) == ()


def test_a_passage_that_speaks_of_two_sentences_is_there_once() -> None:
    page = "Lake Nyos in Cameroon released a cloud of gas in August 1986."
    assert excerpts(page, [CLAIM, "Lake Nyos released the cloud of gas in August."]) == (page,)


def test_a_figure_decides_between_two_lines_that_are_otherwise_alike() -> None:
    lines = ["The cloud of gas killed many people near the lake.", "x " * 300]
    lines.append("The cloud of gas killed 1,700 people near the lake.")
    (shown,) = excerpts("\n".join(lines), ["The cloud of gas killed 1,700 people near the lake."])
    assert "1,700" in shown


def test_no_passage_is_longer_than_is_kept_and_nothing_unseen_is_in_one() -> None:
    endless = "Lake Nyos in Cameroon released a cloud of gas\u200b\x1b[2J " * 100
    for shown in excerpts(endless, [CLAIM]) + excerpts("lakenyos" * 200, [CLAIM]):
        assert len(shown) <= MAX_QUOTE_CHARS
        assert shown.isprintable()
        assert "\u200b" not in shown
