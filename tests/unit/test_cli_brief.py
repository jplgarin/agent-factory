import json
from typing import Any

import pytest

from tests.unit.test_cli_mail_send import TOKEN, Gateway, run


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


TEXT = (
    "Mail of 2026-12-21.\nSorted 12. Waiting for your reply 3. Urgent 1."
    "\n\nThe whole of it: af digest"
)


def said(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "outcome": "sent",
        "channel": "telegram",
        "covers": "2026-12-21",
        "text": TEXT,
        "detail": None,
        "already": False,
    }
    return one | changes


def test_showing_the_brief_carries_nothing() -> None:
    gateway = Gateway({"POST /brief?dry_run=true": (200, said(outcome="shadow"))})
    code, out, _ = run(gateway, "brief", "show")
    assert code == 0
    assert out[0] == "Mail of 2026-12-21."
    assert "Sorted 12. Waiting for your reply 3. Urgent 1." in out
    assert [r.url.raw_path.decode() for r in gateway.requests] == ["/brief?dry_run=true"]


def test_saying_it_now_goes_through_everything_a_schedule_does() -> None:
    gateway = Gateway({"POST /brief?dry_run=false": (200, said())})
    code, out, _ = run(gateway, "brief", "now")
    assert (code, out[-1]) == (0, "sent")
    assert [r.url.raw_path.decode() for r in gateway.requests] == ["/brief?dry_run=false"]


@pytest.mark.parametrize(
    ("outcome", "shown"),
    [
        ("not_configured", "the channel is switched off"),
        ("day_limit_reached", "as many messages went today as a day allows"),
        ("refused", "the provider refused it"),
        ("unreachable", "the provider could not be reached"),
        ("outcome_unknown", "whether it arrived is not known"),
    ],
)
def test_every_way_it_can_end_is_said_in_words(outcome: str, shown: str) -> None:
    out = run(Gateway({"POST /brief?dry_run=false": (200, said(outcome=outcome))}), "brief", "now")[
        1
    ]
    assert any(shown in line for line in out)


def test_shadow_mode_says_how_to_leave_it() -> None:
    out = run(
        Gateway({"POST /brief?dry_run=false": (200, said(outcome="shadow"))}), "brief", "now"
    )[1]
    assert any("shadow mode is on" in line for line in out)
    assert any("messaging.yaml" in line for line in out)


def test_a_day_already_said_is_not_said_twice() -> None:
    out = run(Gateway({"POST /brief?dry_run=false": (200, said(already=True))}), "brief", "now")[1]
    assert out[-1] == "sent (said earlier)"


def test_the_providers_reason_is_shown_under_the_outcome() -> None:
    out = run(
        Gateway(
            {
                "POST /brief?dry_run=false": (
                    200,
                    said(outcome="refused", detail="Forbidden: bot was blocked by the user"),
                )
            }
        ),
        "brief",
        "now",
    )[1]
    assert out[-1] == "    Forbidden: bot was blocked by the user"


def what_was_said(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "space": "personal",
        "configured": True,
        "shadow": True,
        "channel": "telegram",
        "sent_today": 0,
        "day_limit": 20,
        "lines": [],
    }
    return one | changes


def line(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "covers": "2026-12-21",
        "channel": "telegram",
        "kind": "brief",
        "outcome": "shadow",
        "detail": None,
        "attempts": 0,
        "created_at": "2026-12-21T08:00:00Z",
        "text": TEXT,
    }
    return one | changes


def test_a_space_without_a_channel_is_told_where_to_read_about_one() -> None:
    code, out, _ = run(
        Gateway({"GET /brief": (200, what_was_said(configured=False))}), "brief", "sent"
    )
    assert code == 0
    assert "no messaging.yaml" in out[0]
    assert "MESSAGING.md" in out[1]


def test_what_was_said_shows_the_channel_the_mode_and_the_days_count() -> None:
    out = run(
        Gateway({"GET /brief": (200, what_was_said(sent_today=3, shadow=False))}), "brief", "sent"
    )[1]
    assert out[0] == "telegram, sending. 3 of 20 messages sent in the last day."
    assert out[1] == "Nothing said yet."


def test_shadow_mode_is_read_here_with_the_message_as_it_was_built() -> None:
    out = run(Gateway({"GET /brief": (200, what_was_said(lines=[line()]))}), "brief", "sent")[1]
    assert out[0].startswith("telegram, shadow mode.")
    assert out[1] == "2026-12-21  brief  recorded, not sent (shadow mode is on)"
    assert "    Mail of 2026-12-21." in out


def test_a_message_tried_more_than_once_says_how_many_times() -> None:
    out = run(
        Gateway({"GET /brief": (200, what_was_said(lines=[line(outcome="sent", attempts=2)]))}),
        "brief",
        "sent",
    )[1]
    assert out[1] == "2026-12-21  brief  sent, 2 tries"


def test_nothing_of_a_message_reaches_the_terminal_as_a_command() -> None:
    forged = line(text="Mail\x1b[2J of today", detail="refused\x07")
    out = run(Gateway({"GET /brief": (200, what_was_said(lines=[forged]))}), "brief", "sent")[1]
    assert all(c.isprintable() for text in out for c in text)


def test_asking_for_the_answer_as_json_gives_it_whole() -> None:
    gateway = Gateway({"GET /brief": (200, what_was_said(lines=[line()]))})
    code, out, _ = run(gateway, "--json", "brief", "sent")
    assert (code, json.loads("".join(out))["channel"]) == (0, "telegram")


def test_a_worker_that_does_not_answer_about_the_brief_is_an_error() -> None:
    gateway = Gateway(
        {"POST /brief?dry_run=false": (503, {"detail": "the space's worker did not answer"})}
    )
    code, out, err = run(gateway, "brief", "now")
    assert (code, out) == (1, [])
    assert "did not answer" in err[0]
