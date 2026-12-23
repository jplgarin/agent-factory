from typing import Any

import pytest

from tests.unit.test_cli_mail_send import TOKEN, Gateway, run

LIST = "GET /news?limit=1"
FEEDS = "GET /news/feeds"


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def feed(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "outlet": "Alpha",
        "section": "world",
        "url": "https://alpha.example/rss",
        "problem": None,
        "fresh": 4,
        "newest": "2026-12-23T07:30:00Z",
    }
    return one | changes


def story(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "section": "world",
        "headline": "A bridge opens",
        "summary": "After nine years.",
        "outlets": ["Alpha", "Beta"],
        "newest": "2026-12-23T07:30:00Z",
        "items": [
            {
                "outlet": "Beta",
                "section": "world",
                "title": "Bridge opens at last\x1b[2J",
                "summary": "",
                "url": "https://beta.example/1",
                "published": "2026-12-23T07:30:00Z",
            }
        ],
    }
    return one | changes


def brief(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "day": "2026-12-23",
        "slot": 0,
        "outcome": "told",
        "reason": None,
        "stories": [story()],
        "feeds": [feed(), feed(outlet="Gamma", problem="http_404", fresh=0, newest=None)],
        "grouped": True,
        "created_at": "2026-12-23T08:15:00Z",
    }
    return one | changes


def answer(*lines: dict[str, Any], **changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "space": "personal",
        "configured": True,
        "shadow": True,
        "at": ["08:15"],
        "lines": list(lines),
    }
    return one | changes


def test_the_news_is_shown_story_by_story_with_who_reports_each() -> None:
    code, out, _ = run(Gateway({LIST: (200, answer(brief()))}), "news")
    assert code == 0
    assert out[0].startswith("Every day at 08:15, London time. Shadow mode")
    at = out.index("  [world] A bridge opens")
    assert out[at + 1 : at + 3] == ["    After nine years.", "    (Alpha, Beta)"]
    assert "  1 of 2 feeds gave nothing:" in out
    assert "      there is no feed at that address any more (404)" in out
    assert not any("Bridge opens at last" in line for line in out)


def test_the_items_of_a_story_are_shown_when_asked_and_cannot_move_the_terminal() -> None:
    out = run(Gateway({LIST: (200, answer(brief()))}), "news", "--items")[1]
    assert any(line.startswith("      Beta: Bridge opens at last") for line in out)
    assert "        https://beta.example/1" in out
    assert not any("\x1b" in line for line in out)


def test_a_brief_nobody_grouped_and_one_with_nothing_say_so() -> None:
    alone = brief(grouped=False)
    nothing = brief(outcome="nothing", reason="no_news", stories=[], feeds=[])
    cut = brief(outcome=None, stories=[], feeds=[])
    out = run(Gateway({LIST: (200, answer(alone, nothing, cut))}), "news")[1]
    assert any(line.startswith("  Not grouped:") for line in out)
    assert "  nothing told: the feeds held nothing new that was not told before" in out
    assert any("not finished" in line for line in out)


def test_switched_off_it_says_where_to_switch_it_on() -> None:
    out = run(Gateway({LIST: (200, answer(configured=False, at=[]))}), "news")[1]
    assert "switched off" in out[0]
    assert out[-1] == "None yet."


def test_the_feeds_are_shown_one_by_one_with_why_one_gives_nothing() -> None:
    read = {
        "space": "personal",
        "configured": True,
        "feeds": [
            feed(),
            feed(outlet="Old", problem="stale", fresh=0, newest="2024-08-22T10:00:00Z"),
            feed(outlet="Odd", problem="http_500", fresh=0, newest=None),
            feed(outlet="Bare", problem="undated", fresh=0, newest=None, listed=20),
        ],
    }
    code, out, _ = run(Gateway({FEEDS: (200, read)}), "news", "feeds")
    assert code == 0
    assert out[0] == "1 of 4 feeds answer with news."
    assert "    none of the items it lists has a date this reader knows, 20 listed" in out
    assert "  Alpha  world  4 new, newest 2026-12-23 07:30" in out
    assert "  Old  world  NOTHING" in out
    assert any("older than a day and a half, newest 2024-08-22 10:00" in line for line in out)
    assert "    http_500" in out
    assert out.count("    https://alpha.example/rss") == 3
    none = run(Gateway({FEEDS: (200, {"space": "personal", "configured": False})}), "news", "feeds")
    assert none[1][0].startswith("No feeds")


def test_asking_for_it_now_starts_it_and_says_where_to_look() -> None:
    gateway = Gateway({"POST /news": (202, {"started": True})})
    code, out, _ = run(gateway, "news", "now")
    assert (code, out[-1]) == (0, "Then: af news")
    assert [r.method for r in gateway.requests] == ["POST"]


def test_how_many_are_shown_is_the_owners_to_say() -> None:
    gateway = Gateway({"GET /news?limit=3": (200, answer())})
    assert run(gateway, "news", "--limit", "3")[0] == 0
