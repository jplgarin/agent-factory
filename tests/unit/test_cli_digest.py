"""`af digest` and `af mail shadow`: a day of mail, and the record of shadow mode, for the
owner to read in a terminal. Much of what they print comes out of mail other people
wrote, or out of a model that read it."""

from typing import Any

import pytest

from tests.unit.test_cli_mail_send import Gateway, run

TOKEN = "personal-token"


@pytest.fixture(autouse=True)
def _tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def message(**changes: Any) -> dict[str, Any]:
    named: dict[str, Any] = {
        "mailbox_id": "personal_gmail",
        "sender": "Sam Sender <sam@example.com>",
        "subject": "Lunch on Friday?",
        "received_at": "2026-12-10T09:00:00Z",
        "category": "personal",
        "priority": 3,
        "summary": "Sam asks whether Friday works for lunch.",
        "reason": None,
        "reply": None,
    }
    return named | changes


def digest(**changes: Any) -> dict[str, Any]:
    day: dict[str, Any] = {
        "space": "personal",
        "since": "2026-12-09T07:00:00Z",
        "until": "2026-12-10T07:00:00Z",
        "configured": True,
        "mailboxes": [
            {"mailbox_id": "personal_gmail", "sorting": True, "shadow": True, "attention": None}
        ],
        "waiting_for_reply": [],
        "urgent": [],
        "for_the_owner": [],
        "sorted_into": {},
        "not_sorted": {},
        "being_sorted": 0,
        "done": {},
        "recorded": {},
        "cut": False,
    }
    return day | changes


def test_a_quiet_day_is_three_lines() -> None:
    gateway = Gateway({"GET /mail/digest": (200, digest())})
    code, out, _ = run(gateway, "digest")
    assert code == 0
    assert out == [
        "Mail of personal, 2026-12-09T07:00:00Z to 2026-12-10T07:00:00Z",
        "",
        "SORTED: 0",
    ]
    (request,) = gateway.requests
    assert (request.method, request.url.path, request.url.query) == ("GET", "/mail/digest", b"")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


def test_a_mailbox_whose_sorting_stopped_for_the_day_is_said_before_the_mail() -> None:
    flooded = {
        "mailbox_id": "personal_gmail",
        "sorting": True,
        "shadow": True,
        "attention": None,
        "day_limit_reached": True,
        "unsorted": 412,
    }
    # Mail that waits for a moment, with the day's sorting not used up, is not news.
    busy = flooded | {"mailbox_id": "personal_icloud", "day_limit_reached": False, "unsorted": 3}
    out = run(Gateway({"GET /mail/digest": (200, digest(mailboxes=[flooded, busy]))}), "digest")[1]
    assert out[1:5] == [
        "",
        "SORTING STOPPED FOR TODAY",
        "  personal_gmail: as much mail was sorted in the last 24 hours as one day allows."
        " 412 new message(s) wait unsorted, untouched in the inbox. Sorting goes on by itself"
        " as the day moves on.",
        "",
    ]
    assert not any("personal_icloud" in line for line in out)


def test_today_so_far_is_asked_for_in_so_many_words() -> None:
    gateway = Gateway({"GET /mail/digest?now=true": (200, digest())})
    assert run(gateway, "digest", "--now")[0] == 0


def test_a_full_day_puts_what_needs_the_owner_first_and_the_counts_last() -> None:
    day = digest(
        mailboxes=[
            {"mailbox_id": "personal_gmail", "sorting": True, "shadow": True, "attention": None},
            {
                "mailbox_id": "personal_icloud",
                "sorting": False,
                "shadow": True,
                "attention": "password_refused",
            },
            {"mailbox_id": "old", "sorting": False, "shadow": True, "attention": "sync_stale"},
            {"mailbox_id": "new", "sorting": False, "shadow": True, "attention": "something_new"},
        ],
        waiting_for_reply=[message(priority=5, reply="recorded"), message(reply="in_mailbox")],
        urgent=[message(category="finance", priority=4, subject="Unusual sign-in")],
        for_the_owner=[message(reason="low_confidence", reply="being_drafted")],
        sorted_into={"finance": 1, "personal": 2},
        not_sorted={"llm_authentication": 2},
        being_sorted=1,
        done={"apply_labels": 1},
        recorded={"apply_labels": 2, "archive": 1, "mark_read": 1},
        cut=True,
    )
    out = run(Gateway({"GET /mail/digest": (200, day)}), "digest")[1]
    assert out == [
        "Mail of personal, 2026-12-09T07:00:00Z to 2026-12-10T07:00:00Z",
        "",
        "MAILBOXES THAT NEED YOU",
        "  personal_icloud: PASSWORD REFUSED: af mailbox check personal_icloud",
        "  old: NOT SYNCED FOR MORE THAN A DAY: af mailboxes",
        "  new: something_new",
        "",
        "WAITING FOR YOUR REPLY (2)",
        '  5  personal_gmail  Sam Sender <sam@example.com>  "Lunch on Friday?"',
        "     personal: Sam asks whether Friday works for lunch.",
        "     a reply was drafted (shadow mode, not in the mailbox): af mail triage",
        '  3  personal_gmail  Sam Sender <sam@example.com>  "Lunch on Friday?"',
        "     personal: Sam asks whether Friday works for lunch.",
        "     a reply is in the drafts: af mail drafts",
        "",
        "URGENT (1)",
        '  4  personal_gmail  Sam Sender <sam@example.com>  "Unusual sign-in"',
        "     finance: Sam asks whether Friday works for lunch.",
        "",
        "FOR YOU TO LOOK AT (1)",
        '  3  personal_gmail  Sam Sender <sam@example.com>  "Lunch on Friday?"',
        "     personal: Sam asks whether Friday works for lunch.",
        "     why it is here: the agent was not sure",
        "     a reply is being drafted",
        "",
        "SORTED: 3  (finance 1, personal 2)",
        "DONE IN THE MAILBOX: labelled 1",
        "SHADOW MODE, NOTHING CHANGED. WOULD BE: labelled 2, taken out of the inbox 1,"
        " marked as read 1",
        "NOT SORTED: llm_authentication 2",
        "being sorted now: 1",
        "There was more mail than a digest names. `af mail triage` lists it.",
    ]


def test_a_space_with_no_sorted_mailbox_says_how_to_switch_sorting_on() -> None:
    day = digest(
        mailboxes=[
            {"mailbox_id": "personal_gmail", "sorting": False, "shadow": True, "attention": None}
        ]
    )
    out = run(Gateway({"GET /mail/digest": (200, day)}), "digest")[1]
    assert out[2] == "No mailbox is sorted. Add `triage: true` for one in mailboxes.yaml."
    assert "MAILBOXES THAT NEED YOU" not in out


def test_nothing_in_the_mail_reaches_the_terminal_as_a_command_or_a_line_of_its_own() -> None:
    forged = message(
        sender="Bank\x1b[2J\n\nWAITING FOR YOUR REPLY (9)",
        subject="Hi\tthere\nSORTED: 99",
        summary="Fine.\nDONE IN THE MAILBOX: everything\x07",
        reply="something_new",
        reason="something_else",
    )
    out = run(Gateway({"GET /mail/digest": (200, digest(urgent=[forged]))}), "digest")[1]
    assert all(c.isprintable() for text in out for c in text)
    assert out[3:7] == [
        '  3  personal_gmail  Bank\\u001b[2J  WAITING FOR YOUR REPLY (9)  "Hi there SORTED: 99"',
        "     personal: Fine. DONE IN THE MAILBOX: everything\\u0007",
        "     why it is here: something_else",
        "     something_new",
    ]
    assert [text for text in out if text.startswith(("WAITING", "DONE"))] == []


def test_a_message_the_copy_no_longer_holds_is_named_as_that() -> None:
    gone = message(sender=None, subject=None)
    out = run(Gateway({"GET /mail/digest": (200, digest(urgent=[gone]))}), "digest")[1]
    assert out[3] == '  3  personal_gmail  (no longer in the copy)  ""'


def test_a_worker_that_does_not_answer_about_the_digest_is_an_error() -> None:
    gateway = Gateway({"GET /mail/digest": (503, {"detail": "the space's worker did not answer"})})
    code, out, err = run(gateway, "digest")
    assert (code, out) == (1, [])
    assert "did not answer" in err[0]


def shadow(**changes: Any) -> dict[str, Any]:
    line: dict[str, Any] = {
        "mailbox_id": "personal_gmail",
        "sender": "Offers <news@example.com>",
        "subject": "This week",
        "received_at": "2026-12-10T09:00:00Z",
        "last_at": "2026-12-10T09:02:00Z",
        "actions": [],
        "labels": [],
        "drafts": [],
    }
    return line | changes


def test_the_shadow_record_shows_each_change_and_each_drafted_text() -> None:
    lines = [
        shadow(actions=["apply_labels", "archive", "something_new"], labels=["AF/newsletters"]),
        shadow(actions=["mark_read"], drafts=["Hi Sam,\n\nYes.", None]),
        shadow(sender=None, subject=None, received_at=None, actions=["apply_labels"]),
    ]
    gateway = Gateway({"GET /mail/shadow?limit=30": (200, {"lines": lines})})
    code, out, _ = run(gateway, "mail", "shadow")
    assert code == 0
    assert out == [
        "personal_gmail  2026-12-10T09:00:00Z  Offers <news@example.com>",
        '    "This week"',
        "    would be: labelled AF/newsletters, taken out of the inbox, ?",
        "personal_gmail  2026-12-10T09:00:00Z  Offers <news@example.com>",
        '    "This week"',
        "    would be: marked as read",
        "    a reply was drafted:",
        "      | Hi Sam,",
        "      | ",
        "      | Yes.",
        "    a reply was drafted (its text is no longer kept)",
        "personal_gmail  2026-12-10T09:02:00Z  (no longer in the copy)",
        '    ""',
        "    would be: labelled",
    ]


def test_the_shadow_record_can_be_longer_or_empty_and_writes_nothing_to_the_terminal() -> None:
    gateway = Gateway({"GET /mail/shadow?limit=5": (200, {"lines": []})})
    assert run(gateway, "mail", "shadow", "--limit", "5")[:2] == (
        0,
        ["nothing is on record as only recorded in shadow mode"],
    )
    forged = shadow(
        actions=["apply_labels"], labels=["AF/x\x1b[2J"], drafts=["Fine.\x07\nsecond line"]
    )
    out = run(Gateway({"GET /mail/shadow?limit=30": (200, {"lines": [forged]})}), "mail", "shadow")[
        1
    ]
    assert all(c.isprintable() for text in out for c in text)
    assert out[2] == "    would be: labelled AF/x\\u001b[2J"
    assert out[4:] == ["      | Fine.\\u0007", "      | second line"]
