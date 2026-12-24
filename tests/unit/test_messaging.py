from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from core.messaging.models import (
    MAX_ATTENTION_LINES,
    MAX_LINE_CHARS,
    MAX_MESSAGE_CHARS,
    Brief,
    Channel,
    Document,
    Fact,
    KindCount,
    MailLine,
    News,
    NewsLine,
    NewsLink,
    NewsSection,
    Outcome,
)
from core.messaging.render import (
    NOTHING_FOR_YOU,
    TEMPLATE_HOLES,
    one_line,
    template_parameters,
    written,
    written_message,
)

DAY = date(2026, 12, 21)


def brief(**changes: object) -> Brief:
    fields: dict[str, object] = {
        "day": DAY,
        "sorted_today": 12,
        "waiting_for_reply": 3,
        "urgent": 1,
    }
    return Brief.model_validate(fields | changes)


def test_a_brief_carries_counts_and_who_wrote_and_nothing_else() -> None:
    # Whoever carries the message learns that the owner had mail and, if he asked for it,
    # who wrote what needs him. A field for a subject or a text would have to be put here.
    assert set(Brief.model_fields) == {
        "day",
        "sorted_today",
        "waiting_for_reply",
        "urgent",
        "kinds",
        "urgent_from",
        "waiting_from",
        "attention",
        "attention_left_out",
    }
    assert set(MailLine.model_fields) == {"name", "site", "kind", "at"}


def test_a_count_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        brief(urgent=-1)


def test_more_lines_than_a_message_carries_are_refused() -> None:
    with pytest.raises(ValidationError):
        brief(attention=tuple(f"line {n}" for n in range(MAX_ATTENTION_LINES + 1)))


# What a template hole will take


@pytest.mark.parametrize(
    ("value", "squeezed"),
    [
        ("one\ntwo", "one two"),
        ("one\ttwo", "one two"),
        ("one     two", "one two"),
        ("one\r\ntwo", "one two"),
        ("  padded  ", "padded"),
        ("a\x07b", "a b"),
    ],
)
def test_a_hole_of_a_template_is_given_one_line(value: str, squeezed: str) -> None:
    # The provider refuses the whole message over a line break in a hole, so no value
    # reaches it with one.
    assert one_line(value) == squeezed


def test_a_value_too_long_for_a_hole_is_cut() -> None:
    assert len(one_line("x" * 500)) == MAX_LINE_CHARS


def test_every_hole_of_the_template_is_filled_in_its_order() -> None:
    holes = template_parameters(brief(attention=("personal_gmail needs you again",)))
    assert len(holes) == len(TEMPLATE_HOLES)
    assert holes == ("2026-12-21", "12", "3", "1", "personal_gmail needs you again")
    assert all(hole and "\n" not in hole for hole in holes)


def test_a_hole_is_never_left_empty() -> None:
    # A template refuses an empty hole, so a quiet day says so in words.
    assert template_parameters(brief())[-1] == NOTHING_FOR_YOU


def test_what_needs_the_owner_goes_into_the_one_hole_the_template_has() -> None:
    holes = template_parameters(brief(attention=("first thing", "second thing")))
    assert holes[-1] == "first thing; second thing"


def test_lines_left_out_are_counted_in_both_renderings() -> None:
    left_out = brief(attention=("first thing",), attention_left_out=4)
    assert template_parameters(left_out)[-1] == "first thing; and 4 more"
    assert "- and 4 more" in written_message(left_out)


def test_a_written_message_carries_the_counts_and_each_line_of_its_own() -> None:
    written = written_message(brief(attention=("first thing", "second thing")))
    assert "Mail of 2026-12-21." in written
    assert "Sorted 12. Waiting for your reply 3. Urgent 1." in written
    assert "- first thing" in written
    assert "- second thing" in written
    assert "af digest" in written


def test_a_brief_names_who_wrote_what_needs_him_and_makes_no_link_of_it() -> None:
    said = written(
        brief(
            kinds=(KindCount(kind="newsletters", count=10), KindCount(kind="jobs", count=2)),
            urgent=8,
            urgent_from=(
                MailLine(name="Acme Talent", site="hiring.example", kind="jobs", at="09:05"),
                MailLine(site="bank.example", kind="finance", at="14:20"),
                MailLine(kind="other"),
            ),
            waiting_from=(MailLine(name="Alex", site="mail.example", kind="personal"),),
            waiting_for_reply=1,
            attention=("first thing",),
        )
    )
    assert said.text == (
        "Mail of 2026-12-21.\nSorted 12. Waiting for your reply 1. Urgent 8.\n\n"
        "By kind: newsletters 10, jobs 2.\n\n"
        "Urgent:\n"
        "- Acme Talent (hiring.example), jobs, 09:05\n"
        "- bank.example, finance, 14:20\n"
        "- no readable address, other\n"
        "- and 5 more\n\n"
        "Waiting for your reply:\n- Alex (mail.example), personal\n\n"
        "For you:\n- first thing\n\n"
        "The whole of it: af digest"
    )
    # A stranger's site is not one for him to open with his thumb.
    marked = [(said.text[at.start : at.start + at.length], at.url) for at in said.marks]
    assert marked == [
        ("hiring.example", None),
        ("bank.example", None),
        ("no readable address", None),
        ("mail.example", None),
    ]


def test_what_is_kept_of_a_file_is_its_name_and_its_size_and_nothing_in_it() -> None:
    sheet = Document(
        lines=("Your job applications as they stand now: 3.",),
        filename="job_applications.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        content=b"Acme Robotics and everything else that is in the file" * 100,
    )
    said = written_message(sheet)
    assert said == (
        "Your job applications as they stand now: 3.\n[file] job_applications.xlsx, 5 KB"
    )
    assert "Acme" not in repr(sheet)
    with pytest.raises(ValidationError):
        Document(lines=("x",), filename="../etc/passwd", media_type="text/plain", content=b"x")
    with pytest.raises(ValidationError):
        Document(lines=("x",), filename="a.xlsx", media_type="text/plain", content=b"")


def test_no_template_is_told_who_wrote() -> None:
    line = MailLine(name="Alex", site="mail.example", kind="personal")
    named = brief(urgent_from=(line,), waiting_from=(line,))
    assert template_parameters(named) == template_parameters(brief())


def test_a_written_message_of_a_quiet_day_says_nothing_about_what_needs_him() -> None:
    written = written_message(brief())
    assert "For you:" not in written
    assert "Sorted 12." in written


def test_the_channels_a_space_can_use_are_named() -> None:
    assert {channel.value for channel in Channel} == {"telegram", "whatsapp"}
    assert Outcome.OUTCOME_UNKNOWN.value == "outcome_unknown"


def test_a_fact_reads_as_its_claim_and_the_sites_that_state_it() -> None:
    fact = Fact(
        topic="motoring",
        claim="The first speeding fine in Britain was given in 1896.",
        sites=("a.example", "b.example", "c.example"),
    )
    assert written_message(fact) == (
        "Motoring\n\nThe first speeding fine in Britain was given in 1896.\n\n"
        "Stated by: a.example, b.example, c.example"
    )


def test_a_fact_in_depth_reads_as_a_text_and_says_what_was_checked() -> None:
    fact = Fact(
        topic="motoring",
        claim="The first speeding fine in Britain was given in 1896.",
        details=("Walter Arnold was driving a Benz.", "A policeman chased him on a bicycle."),
        sites=("a.example", "b.example", "c.example"),
        sites_left_out=2,
    )
    assert written_message(fact) == (
        "Motoring\n\nThe first speeding fine in Britain was given in 1896.\n\n"
        "Walter Arnold was driving a Benz. A policeman chased him on a bicycle.\n\n"
        "Each sentence is stated by three or more of: a.example, b.example, c.example"
        " and 2 more"
    )


def test_the_longest_fact_fits_in_a_message_whole() -> None:
    site = f"{'s' * 90}.example"
    fact = Fact(topic="t" * 60, claim="c" * 320, details=("d" * 320,) * 6, sites=(site,) * 10)
    assert written_message(fact).endswith(site)


def news(lines: int = 1, summary: str = "After nine years.", **more: int) -> News:
    line = NewsLine(headline="A bridge opens", summary=summary, outlets=("Alpha", "Beta"))
    alone = NewsLine(headline="A comet passes", outlets=tuple(f"Outlet {n}" for n in range(7)))
    return News(
        day=date(2026, 12, 23),
        sections=(
            NewsSection(name="world", lines=(line,) * lines),
            NewsSection(name="science", lines=(alone,)),
        ),
        **more,
    )


def test_the_news_reads_by_section_with_who_reports_each_story() -> None:
    assert written_message(news(feeds=22, feeds_silent=3)) == (
        "News of 2026-12-23.\n\n"
        "WORLD\n- A bridge opens\n  After nine years.\n  (Alpha, Beta)\n\n"
        "SCIENCE\n- A comet passes\n"
        "  (Outlet 0, Outlet 1, Outlet 2, Outlet 3, Outlet 4 and 2 more)\n\n"
        "Each headline is the outlet's own. In brackets: who reports the story.\n"
        "3 of 22 feeds gave nothing: af news feeds"
    )
    assert "feeds gave nothing" not in written_message(news(feeds=22))


def linked(headline: str = "A bridge opens", **more: Any) -> NewsLine:
    return NewsLine(
        headline=headline,
        outlets=("Alpha", "Beta", "Gamma"),
        link="https://alpha.example/bridge",
        links=(
            NewsLink(outlet="Alpha", url="https://alpha.example/bridge"),
            NewsLink(outlet="Gamma", url="https://gamma.example/puente"),
        ),
        **more,
    )


def of_lines(*lines: NewsLine) -> News:
    return News(day=date(2026, 12, 23), sections=(NewsSection(name="world", lines=lines),))


def test_the_headline_and_each_outlet_lead_to_where_the_story_is() -> None:
    said = written(of_lines(linked(summary="After nine years.")))
    assert [(said.text[at.start : at.start + at.length], at.url) for at in said.marks] == [
        ("A bridge opens", "https://alpha.example/bridge"),
        ("Alpha", "https://alpha.example/bridge"),
        # Beta gave no address that could be used, and is named all the same.
        ("Gamma", "https://gamma.example/puente"),
    ]
    # The addresses are beside the words and not in them.
    assert "https" not in said.text
    assert "(Alpha, Beta, Gamma)" in said.text
    assert said.text.endswith("Tap a headline or an outlet to read it there.")
    assert said.text == written_message(of_lines(linked(summary="After nine years.")))


def test_a_message_that_is_cut_keeps_no_link_past_its_end() -> None:
    sections = of_lines(*[linked("h" * 200)] * 4).sections * 10
    said = written(News(day=date(2026, 12, 23), sections=sections))
    assert len(said.text) == MAX_MESSAGE_CHARS
    assert said.marks
    assert all(at.start + at.length <= MAX_MESSAGE_CHARS for at in said.marks)


@pytest.mark.parametrize(
    "url", ["http://alpha.example/", "https://alpha.example/a b", "tg://resolve?domain=x", ""]
)
def test_an_address_that_is_not_a_plain_one_is_no_link(url: str) -> None:
    with pytest.raises(ValidationError):
        NewsLink(outlet="Alpha", url=url)


def test_news_too_long_for_a_message_loses_the_lines_under_the_headlines_first() -> None:
    long = written_message(news(lines=4, summary="s" * 240))
    assert "sss" in long
    crowd = News(day=date(2026, 12, 23), sections=news(lines=4, summary="s" * 240).sections * 5)
    short = written_message(crowd)
    assert len(short) <= MAX_MESSAGE_CHARS
    assert "sss" not in short
    assert short.count("- A bridge opens") == 20


def test_a_fact_with_fewer_than_three_sites_is_no_fact() -> None:
    with pytest.raises(ValidationError):
        Fact(topic="motoring", claim="A claim.", sites=("a.example", "b.example"))
