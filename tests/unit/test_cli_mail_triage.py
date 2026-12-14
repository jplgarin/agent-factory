"""`af mail triage`: what the email agent said about the latest mail, for the owner to
read in a terminal. Sender, subject and summary come out of mail other people wrote."""

from typing import Any

import pytest

from tests.unit.test_cli_mail_send import Gateway, run

TOKEN = "personal-token"


@pytest.fixture(autouse=True)
def _tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def line(**changes: Any) -> dict[str, Any]:
    sorted_: dict[str, Any] = {
        "mailbox_id": "personal_gmail",
        "state": "sorted",
        "reason": None,
        "verdict": {
            "category": "personal",
            "priority": 3,
            "needs_reply": True,
            "summary": "Sam asks whether Friday works for lunch.",
            "confidence": 0.9,
        },
        "asked_at": "2026-12-10T09:02:00Z",
        "sender": "Sam Sender <sam@example.com>",
        "subject": "Lunch on Friday?",
        "received_at": "2026-12-10T09:00:00Z",
    }
    return sorted_ | changes


def listing(*lines: dict[str, Any], limit: int = 30) -> Gateway:
    return Gateway({f"GET /mail/triage?limit={limit}": (200, {"lines": list(lines)})})


def test_each_message_is_shown_with_what_the_agent_said() -> None:
    gateway = listing(line())
    code, out, _ = run(gateway, "mail", "triage")
    assert code == 0
    assert out == [
        "personal_gmail  2026-12-10T09:00:00Z  Sam Sender <sam@example.com>",
        '    "Lunch on Friday?"',
        "    personal  priority 3  wants a reply",
        "    Sam asks whether Friday works for lunch.",
    ]
    (request,) = gateway.requests
    assert (request.method, request.url.path, request.url.query) == (
        "GET",
        "/mail/triage",
        b"limit=30",
    )
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


def test_how_many_are_listed_can_be_said() -> None:
    gateway = listing(line(), limit=5)
    assert run(gateway, "mail", "triage", "--limit", "5")[0] == 0


@pytest.mark.parametrize(
    ("reason", "said"),
    [
        ("low_confidence", "the agent was not sure"),
        ("foreign_category", "the agent named a category this space does not have"),
        ("sender_not_confirmed", "the mail provider could not confirm who sent it"),
        ("something_new", "something_new"),
    ],
)
def test_a_message_left_for_the_owner_says_so_and_why(reason: str, said: str) -> None:
    quiet = line()["verdict"] | {"needs_reply": False}
    out = run(listing(line(state="review", reason=reason, verdict=quiet)), "mail", "triage")[1]
    assert out[2] == f"    FOR YOU TO LOOK AT ({said}): personal  priority 3  no reply needed"


def test_a_message_without_a_verdict_says_where_it_stands() -> None:
    lines = (
        line(state="asked", verdict=None),
        line(state="failed", verdict=None, reason="llm_authentication"),
        line(
            state="failed", verdict=None, reason=None, sender=None, subject=None, received_at=None
        ),
    )
    out = run(listing(*lines), "mail", "triage")[1]
    assert out[2] == "    being sorted now"
    assert out[5] == "    NOT SORTED (llm_authentication)"
    # A message the copy no longer holds is listed by when it was asked about.
    assert out[6:] == [
        "personal_gmail  2026-12-10T09:02:00Z  (no longer in the copy)",
        '    ""',
        "    NOT SORTED (failed)",
    ]


def test_nothing_in_a_message_reaches_the_terminal_as_a_command_or_a_new_line() -> None:
    forged = line(
        sender="Bank\x1b[2J <b@example.com>",
        subject="Hi\npersonal_gmail  2026  You <you@example.com>",
        verdict=line()["verdict"] | {"summary": "Fine.\n    important  priority 5\x07"},
    )
    out = run(listing(forged), "mail", "triage")[1]
    assert len(out) == 4
    assert all(c.isprintable() for text in out for c in text)
    assert out[0] == "personal_gmail  2026-12-10T09:00:00Z  Bank\\u001b[2J <b@example.com>"
    assert out[3] == "    Fine.     important  priority 5\\u0007"


def test_a_subject_is_shown_with_its_accents_and_without_what_does_not_show() -> None:
    hidden = chr(0x200B) + chr(0x202E)
    accented = line(
        subject=f'Oferta "flash": 30 % en K\N{LATIN SMALL LETTER E WITH ACUTE}rastase{hidden}'
    )
    out = run(listing(accented), "mail", "triage")[1]
    # The accent as it is, the quotes told apart from the ones around the subject, and
    # the two characters a terminal would hide or turn the line with, written out.
    e_acute = "\N{LATIN SMALL LETTER E WITH ACUTE}"
    shown = f'Oferta \\"flash\\": 30 % en K{e_acute}rastase\\\\u200b\\\\u202e'
    assert out[1] == f'    "{shown}"'
    assert all(c.isprintable() for c in out[1])


def test_nothing_sorted_yet_says_how_sorting_is_switched_on() -> None:
    code, out, _ = run(listing(), "mail", "triage")
    assert code == 0
    assert out == [
        "nothing sorted yet. A mailbox is sorted once it has `triage: true` in"
        " mailboxes.yaml, a few minutes after new mail arrives."
    ]


def test_a_worker_that_does_not_answer_about_the_triage_is_an_error() -> None:
    gateway = Gateway(
        {"GET /mail/triage?limit=30": (503, {"detail": "the space's worker did not answer"})}
    )
    code, out, err = run(gateway, "mail", "triage")
    assert (code, out) == (1, [])
    assert "did not answer" in err[0]


@pytest.mark.parametrize(
    ("acted", "said"),
    [
        (
            {"actions": ["apply_labels", "archive"], "applied": False},
            "shadow mode, nothing changed. Would be: labelled AF/personal, taken out of the inbox",
        ),
        (
            {"actions": ["apply_labels", "mark_read"], "applied": True},
            "done: labelled AF/personal, marked as read",
        ),
        (
            {"actions": [], "applied": False, "act_note": "gone"},
            "shadow mode, nothing changed. Would be: nothing"
            " (then the message was gone from the mailbox)",
        ),
        (
            {"actions": ["apply_labels"], "applied": True, "act_note": "kept_in_sight"},
            "done: labelled AF/personal"
            " (it reads like a security notice: left unread in the inbox)",
        ),
        ({"actions": ["something_new"], "applied": True}, "done: ?"),
    ],
)
def test_what_the_rules_did_with_a_message_is_said_under_it(
    acted: dict[str, Any], said: str
) -> None:
    out = run(listing(line(**acted)), "mail", "triage")[1]
    assert out[4:] == [f"    {said}"]


def test_a_message_the_rules_have_not_reached_says_nothing_about_them() -> None:
    assert len(run(listing(line(actions=[], applied=None)), "mail", "triage")[1]) == 4


DRAFT = "3fa9c2d1e0b4" + "a" * 52


@pytest.mark.parametrize(
    ("drafting", "said"),
    [
        ({"draft_state": "asked"}, ["    a reply is being drafted now"]),
        (
            {"draft_state": "failed", "draft_reason": "unusable_answer"},
            ["    no reply was drafted (unusable_answer)"],
        ),
        ({"draft_state": "failed"}, ["    no reply was drafted (failed)"]),
        (
            {
                "draft_state": "drafted",
                "draft_id": DRAFT,
                "draft_text": "Hi Sam,\n\n[Yes / No]",
                "draft_in_mailbox": False,
            },
            [
                "    shadow mode: a reply was drafted and recorded, not put into the mailbox",
                "      | Hi Sam,",
                "      | ",
                "      | [Yes / No]",
            ],
        ),
        (
            {
                "draft_state": "drafted",
                "draft_id": DRAFT,
                "draft_text": "Fine.",
                "draft_in_mailbox": True,
            },
            [
                "    a reply is in the mailbox's drafts. To read and send it:"
                " af mail send 3fa9c2d1e0b4",
                "      | Fine.",
            ],
        ),
        (
            {"draft_state": "drafted", "draft_id": DRAFT, "draft_in_mailbox": False},
            [
                "    shadow mode: a reply was drafted and recorded, not put into the mailbox",
                "      (its text is no longer kept)",
            ],
        ),
    ],
)
def test_the_reply_drafted_to_a_message_is_shown_under_it(
    drafting: dict[str, Any], said: list[str]
) -> None:
    out = run(listing(line(**drafting)), "mail", "triage")[1]
    assert out[4:] == said


def test_a_drafted_reply_cannot_write_to_the_terminal_either() -> None:
    forged = line(
        draft_state="drafted",
        draft_id=DRAFT,
        draft_in_mailbox=False,
        draft_text="Fine.\x1b[2J\r\npersonal_gmail  a forged line",
    )
    out = run(listing(forged), "mail", "triage")[1]
    assert out[5:] == ["      | Fine.\\u001b[2J\\u000d", "      | personal_gmail  a forged line"]
    assert all(c.isprintable() for text in out for c in text)
