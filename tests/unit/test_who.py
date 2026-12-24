"""Who wrote, in the words that may leave the owner's machine (core/mail/who.py)."""

import pytest

from core.mail.who import MAX_NAME_CHARS, Who, who_wrote


@pytest.mark.parametrize(
    ("line", "who"),
    [
        ('"Acme Talent" <no-reply@mail.hiring.example>', Who("Acme Talent", "hiring.example")),
        ("Alex Smith <alex@mail.example>", Who("Alex Smith", "mail.example")),
        # Its name says nothing its site does not.
        ("Northbank <service@e.northbank.example>", Who("", "northbank.example")),
        ("someone@example.com", Who("", "example.com")),
        ("Jos\u0065\u0301 Mu\u00f1oz <j@uni.example>", Who("Jos\u00e9 Mu\u00f1oz", "uni.example")),
        ("Smith & Sons <a@shop.example>", Who("Smith & Sons", "shop.example")),
        ("no address here", Who("", "")),
        ("", Who("", "")),
    ],
)
def test_a_sender_is_its_name_and_the_site_of_its_real_address(line: str, who: Who) -> None:
    assert who_wrote(line) == who


def test_the_site_is_the_one_the_message_came_from_and_not_the_one_it_shows() -> None:
    disguised = '"Northbank <service@northbank.example>" <a@evil.example>'
    assert who_wrote(disguised) == Who("", "evil.example")
    # What stands before the site is the sender's to choose, and is not shown.
    assert who_wrote("Bank <a@northbank.example.evil.example>").site == "evil.example"


@pytest.mark.parametrize(
    "name",
    [
        "Call 0800 123 456 now",
        "evil.example/pay",
        "@handle #tag",
        "https://evil.example",
        "\u202eknaB\u202c",
        "a\tb",
        "9" * 200,
    ],
)
def test_a_name_leaves_no_number_to_ring_and_no_address_to_open(name: str) -> None:
    said = who_wrote(f'"{name}" <a@site.example>').name
    assert len(said) <= MAX_NAME_CHARS
    assert all(c.isalpha() or c in " &'-" for c in said)


def test_a_long_name_is_cut_between_words() -> None:
    long = who_wrote("The Department of Everything That Happens <a@site.example>").name
    assert long == "The Department of Everything"
    assert who_wrote(f"{'x' * 80} <a@site.example>").name == "x" * MAX_NAME_CHARS
