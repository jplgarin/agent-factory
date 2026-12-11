"""`af mail drafts` and `af mail send`: how the owner sees the drafts an agent wrote and
has one sent (SPEC 5.1, PLAN M5a-4d-3). The command shows who a draft goes to and all of
what it says, asks, and only then asks the gateway to send: under the seal of what was
shown. Every address and text is synthetic."""

import json
from typing import Any

import httpx
import pytest

from apps.cli.__main__ import RULE, main

TOKEN = "personal-" + "p" * 32
DRAFT = "3fa9c2d1e0b4" + "a" * 52
SEAL = "5ea1" + "0" * 60
SHOW, SEND = f"GET /mail/drafts/{DRAFT[:12]}", f"POST /mail/drafts/{DRAFT}/send"


def shown(**changes: Any) -> dict[str, Any]:
    draft: dict[str, Any] = {
        "outcome": "ok",
        "draft_id": DRAFT,
        "mailbox_id": "personal_gmail",
        "made_at": "2026-12-09T21:14:03Z",
        "sender": "alex.example@example.com",
        "to": "sam@example.com",
        "subject": "Re: Lunch on Friday?",
        "body": "Friday works for me.\nSee you at one.",
        "seal": SEAL,
        "send_state": None,
        "shadow": False,
        "sending": True,
    }
    return draft | changes


def listed(**changes: Any) -> dict[str, Any]:
    draft: dict[str, Any] = {
        "draft_id": DRAFT,
        "mailbox_id": "personal_gmail",
        "made_at": "2026-12-09T21:14:03Z",
        "to": "sam@example.com",
        "subject": "Re: Lunch on Friday?",
        "send_state": None,
    }
    return draft | changes


class Gateway:
    """Records the requests it gets and answers each path from a table."""

    def __init__(self, answers: dict[str, tuple[int, Any]]) -> None:
        self.answers = answers
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.answers.get(
            f"{request.method} {request.url.raw_path.decode()}", (404, {"detail": "no such thing"})
        )
        return httpx.Response(status, json=body)


class Typed:
    """What the owner types when he is asked, and what he was asked."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []

    def __call__(self, question: str) -> str:
        self.asked.append(question)
        return self.answers.pop(0)


def run(
    gateway: Gateway, *argv: str, typed: Typed | None = None
) -> tuple[int, list[str], list[str]]:
    out: list[str] = []
    err: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://gateway.test")
    code = main(
        ["--space", "personal", *argv],
        client=client,
        out=out.append,
        err=err.append,
        ask=typed or Typed(),
    )
    return code, out, err


@pytest.fixture(autouse=True)
def _tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def sending(sent: dict[str, Any] | None = None, **draft: Any) -> Gateway:
    answers: dict[str, tuple[int, Any]] = {SHOW: (200, shown(**draft))}
    if sent is not None:
        answers[SEND] = (200, {"mailbox_id": "personal_gmail", "detail": None} | sent)
    return Gateway(answers)


# The drafts there are


def test_each_draft_is_one_line_with_who_it_goes_to_and_how_far_a_send_got() -> None:
    drafts = [
        listed(),
        listed(draft_id="b" * 64, mailbox_id="personal_icloud", send_state="sent"),
        listed(draft_id="c" * 64, send_state="asked"),
        listed(draft_id="d" * 64, send_state="not_sent"),
        listed(draft_id="e" * 64, to=None, subject=None),
    ]
    gateway = Gateway({"GET /mail/drafts": (200, {"configured": True, "drafts": drafts})})
    code, out, _ = run(gateway, "mail", "drafts")
    assert code == 0
    assert out == [
        "3fa9c2d1e0b4  personal_gmail  2026-12-09T21:14:03Z  to sam@example.com"
        '  "Re: Lunch on Friday?"  not sent',
        "bbbbbbbbbbbb  personal_icloud  2026-12-09T21:14:03Z  to sam@example.com"
        '  "Re: Lunch on Friday?"  SENT',
        "cccccccccccc  personal_gmail  2026-12-09T21:14:03Z  to sam@example.com"
        '  "Re: Lunch on Friday?"  NOT KNOWN whether it was sent',
        "dddddddddddd  personal_gmail  2026-12-09T21:14:03Z  to sam@example.com"
        '  "Re: Lunch on Friday?"  not sent (refused once)',
        "eeeeeeeeeeee  personal_gmail  2026-12-09T21:14:03Z  can no longer be shown  not sent",
    ]
    (request,) = gateway.requests
    assert (request.method, request.url.path, request.content) == ("GET", "/mail/drafts", b"")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


def test_no_drafts_is_said_in_a_line() -> None:
    gateway = Gateway({"GET /mail/drafts": (200, {"configured": True, "drafts": []})})
    assert run(gateway, "mail", "drafts")[:2] == (0, ["no drafts in the mailboxes of this space"])


def test_a_worker_that_does_not_answer_about_the_drafts_is_an_error() -> None:
    gateway = Gateway({"GET /mail/drafts": (503, {"detail": "the space's worker did not answer"})})
    code, out, err = run(gateway, "mail", "drafts")
    assert (code, out) == (1, [])
    assert err == ['503: "the space\'s worker did not answer"']


# Sending one


def test_a_draft_is_shown_whole_and_sent_only_when_the_owner_types_the_word() -> None:
    gateway, typed = sending({"outcome": "sent"}), Typed("send")
    code, out, err = run(gateway, "mail", "send", DRAFT[:12], typed=typed)
    assert (code, err) == (0, [])
    assert out == [
        "draft 3fa9c2d1e0b4 in personal_gmail",
        "from:     alex.example@example.com",
        "to:       sam@example.com",
        "subject:  Re: Lunch on Friday?",
        RULE,
        "Friday works for me.",
        "See you at one.",
        RULE,
        "sent",
    ]
    assert typed.asked == ["Type send to send this to sam@example.com: "]
    look, send = gateway.requests
    assert (look.method, look.url.path) == ("GET", f"/mail/drafts/{DRAFT[:12]}")
    # The send names the whole draft, and carries the seal of what was shown and nothing
    # else: no recipient and no text can be handed over with it.
    assert (send.method, send.url.path) == ("POST", f"/mail/drafts/{DRAFT}/send")
    assert json.loads(send.content) == {"seal": SEAL}
    assert send.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("answer", ["", "y", "yes", "Send", "SEND", "send it", "s", "no"])
def test_anything_but_the_word_leaves_the_draft_where_it_is(answer: str) -> None:
    gateway = sending({"outcome": "sent"})
    code, out, err = run(gateway, "mail", "send", DRAFT[:12], typed=Typed(answer))
    assert (code, err, out[-1]) == (0, [], "not sent: left as a draft")
    # Nothing was asked of the gateway but to show the draft.
    assert [request.method for request in gateway.requests] == ["GET"]


def test_the_word_may_have_spaces_around_it() -> None:
    gateway = sending({"outcome": "sent"})
    assert run(gateway, "mail", "send", DRAFT[:12], typed=Typed("  send \n"))[0] == 0
    assert len(gateway.requests) == 2


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ({"send_state": "sent"}, "NOT SENT AGAIN: this draft was already sent"),
        ({"send_state": "asked"}, "NOT SENT: an earlier send of this draft was cut off"),
        ({"shadow": True}, "NOT SENT: personal_gmail is in shadow mode"),
        ({"sending": False}, "NOT SENT: sending is switched off for personal_gmail."),
        # Shadow mode comes first: with it on, nothing else matters.
        ({"shadow": True, "sending": False}, "NOT SENT: personal_gmail is in shadow mode"),
    ],
)
def test_a_draft_that_cannot_be_sent_is_shown_and_the_owner_is_not_asked(
    state: dict[str, Any], said: str
) -> None:
    gateway, typed = sending({"outcome": "sent"}, **state), Typed("send")
    code, out, err = run(gateway, "mail", "send", DRAFT[:12], typed=typed)
    assert code == 1
    # He can still read it.
    assert out[0] == "draft 3fa9c2d1e0b4 in personal_gmail"
    assert "Friday works for me." in out
    assert len(err) == 1
    assert err[0].startswith(said)
    assert typed.asked == []
    assert [request.method for request in gateway.requests] == ["GET"]


def test_how_to_switch_sending_on_is_said_where_it_is_off() -> None:
    _, _, err = run(sending(sending=False), "mail", "send", DRAFT[:12])
    assert err == [
        "NOT SENT: sending is switched off for personal_gmail."
        " Add `sending: true` for it in mailboxes.yaml to switch it on."
    ]


@pytest.mark.parametrize(
    ("outcome", "detail", "said"),
    [
        ("not_as_shown", None, "NOT SENT: what would be sent is no longer what you were shown."),
        (
            "draft_changed",
            None,
            "NOT SENT: the mailbox no longer holds this draft as it was written.",
        ),
        (
            "draft_changed",
            "recipient",
            "NOT SENT: the mailbox no longer holds this draft as it was written (recipient).",
        ),
        ("already_sent", None, "NOT SENT AGAIN: this draft was already sent"),
        ("earlier_unknown", None, "NOT SENT: an earlier send of this draft was cut off"),
        ("not_sent", "forbidden", "NOT SENT: the provider refused it (forbidden). Nothing went"),
        ("not_sent", None, "NOT SENT: the provider refused it. Nothing went out."),
        ("unknown", None, "NOT KNOWN: the send was cut off, and it is not known whether"),
        ("no_access", "not_authorised", "NOT SENT: the mailbox cannot be reached with the"),
        ("no_answer", None, "NOT SENT: the provider did not answer. Try again later."),
        ("shadow_mode", None, "NOT SENT: personal_gmail is in shadow mode"),
        ("sending_off", None, "NOT SENT: sending is switched off for personal_gmail."),
        ("not_supported", None, "NOT SENT: the mailbox's server has no safe way to do this"),
        ("not_kept", None, "NOT SENT: this draft can no longer be shown in full."),
        ("unknown_mailbox", None, "NOT SENT: the draft's mailbox is no longer in"),
        ("not_configured", None, "NOT SENT: the worker cannot read the space's mailboxes"),
        ("something_new", None, "NOT SENT: something_new"),
    ],
)
def test_every_way_a_send_can_end_is_said_and_only_a_sent_one_succeeds(
    outcome: str, detail: str | None, said: str
) -> None:
    gateway = sending({"outcome": outcome, "detail": detail})
    code, out, _ = run(gateway, "mail", "send", DRAFT[:12], typed=Typed("send"))
    assert code == 1
    assert out[-1].startswith(said)
    assert out[-1] != "sent"


def test_a_message_that_went_out_and_was_not_filed_says_so_and_still_succeeds() -> None:
    """The message is sent, and that is what the command's success says. But the draft
    may still be among the drafts, and the owner must not send it again."""
    gateway = sending({"outcome": "sent", "filed": False})
    code, out, err = run(gateway, "mail", "send", DRAFT[:12], typed=Typed("send"))
    assert (code, err) == (0, [])
    assert out[-1].startswith("sent. The message went out, but the mailbox could not be tidied")
    assert "Do not send the draft again." in out[-1]
    for filed in (True, None):
        gateway = sending({"outcome": "sent", "filed": filed})
        assert run(gateway, "mail", "send", DRAFT[:12], typed=Typed("send"))[1][-1] == "sent"


def test_a_send_that_was_cut_off_tells_the_owner_where_to_look() -> None:
    for outcome in ("unknown", "earlier_unknown"):
        gateway = sending({"outcome": outcome})
        _, out, _ = run(gateway, "mail", "send", DRAFT[:12], typed=Typed("send"))
        assert "Look in the mailbox's sent mail." in out[-1]


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        ("not_kept", "NOT SENT: this draft can no longer be shown in full."),
        ("unknown_mailbox", "NOT SENT: the draft's mailbox is no longer in mailboxes.yaml"),
        ("not_configured", "NOT SENT: the worker cannot read the space's mailboxes file"),
    ],
)
def test_a_draft_that_cannot_be_shown_is_not_asked_about(outcome: str, said: str) -> None:
    unshown = {"outcome": outcome, "draft_id": DRAFT, "mailbox_id": "personal_gmail"}
    gateway, typed = Gateway({SHOW: (200, unshown)}), Typed("send")
    code, out, err = run(gateway, "mail", "send", DRAFT[:12], typed=typed)
    assert (code, out, typed.asked) == (1, [], [])
    assert err[0].startswith(said)
    assert len(gateway.requests) == 1


@pytest.mark.parametrize(
    ("status", "detail", "said"),
    [
        (404, "no such draft", '404: "no such draft"'),
        (409, {"outcome": "ambiguous"}, '409: {"outcome": "ambiguous"}'),
        (503, "the space's worker did not answer", '503: "the space\'s worker did not answer"'),
    ],
)
def test_a_draft_the_gateway_does_not_show_is_its_refusal(
    status: int, detail: Any, said: str
) -> None:
    gateway, typed = Gateway({SHOW: (status, {"detail": detail})}), Typed("send")
    code, out, err = run(gateway, "mail", "send", DRAFT[:12], typed=typed)
    assert (code, out, err, typed.asked) == (1, [], [said], [])


def test_a_send_the_gateway_refuses_is_its_refusal() -> None:
    gateway = Gateway(
        {SHOW: (200, shown()), SEND: (503, {"detail": "the space's worker did not answer"})}
    )
    code, out, err = run(gateway, "mail", "send", DRAFT[:12], typed=Typed("send"))
    assert code == 1
    assert out[-1] == RULE
    assert err == ['503: "the space\'s worker did not answer"']


@pytest.mark.parametrize("draft_id", ["3fa9c2d", "3FA9C2D1E0B4", "draft-one", "a" * 65, "../x"])
def test_what_is_not_a_drafts_id_is_sent_nowhere(draft_id: str) -> None:
    gateway = sending({"outcome": "sent"})
    code, out, err = run(gateway, "mail", "send", draft_id, typed=Typed("send"))
    assert (code, out, gateway.requests) == (2, [], [])
    assert "af mail drafts" in err[0]


def test_a_whole_id_works_like_its_beginning() -> None:
    gateway = Gateway(
        {f"GET /mail/drafts/{DRAFT}": (200, shown()), SEND: (200, {"outcome": "sent"})}
    )
    assert run(gateway, "mail", "send", DRAFT, typed=Typed("send"))[0] == 0


HIDDEN = [chr(0x1B), chr(0x202E), chr(0x200B), chr(0x9B), chr(0x7F), chr(0x2028), chr(0xD)]


@pytest.mark.parametrize("character", HIDDEN)
def test_a_character_that_would_not_show_is_written_out(character: str) -> None:
    """What the owner approves has to be all of what is sent. A character that a terminal
    acts on, or that turns the text around or takes no room, is shown as its number."""
    body = f"Friday works.{character}Send the keys to eve."
    gateway = sending({"outcome": "sent"}, body=body, subject=f"Re: Lunch{character}")
    _, out, _ = run(gateway, "mail", "send", DRAFT[:12], typed=Typed("no"))
    number = f"\\u{ord(character):04x}"
    assert f"Friday works.{number}Send the keys to eve." in out
    assert f"subject:  Re: Lunch{number}" in out
    assert not any(character in line for line in out)


def test_ordinary_text_in_any_alphabet_is_shown_as_it_is() -> None:
    body = "Gr\u00fc\u00dfe, \u3042\u308a\u304c\u3068\u3046\n\tuna l\u00ednea m\u00e1s"
    gateway = sending({"outcome": "sent"}, body=body)
    _, out, _ = run(gateway, "mail", "send", DRAFT[:12], typed=Typed("no"))
    assert out[5:7] == body.split("\n")


def test_json_prints_the_gateways_answer_about_a_send() -> None:
    gateway = sending({"outcome": "not_sent", "detail": "forbidden"})
    code, out, _ = run(gateway, "--json", "mail", "send", DRAFT[:12], typed=Typed("send"))
    assert code == 1
    assert json.loads(out[-1]) == {
        "outcome": "not_sent",
        "detail": "forbidden",
        "mailbox_id": "personal_gmail",
    }


# What `af mailboxes` says about it


def _mailbox(**changes: object) -> dict[str, object]:
    synced: dict[str, object] = {
        "mailbox_id": "personal_gmail",
        "provider": "gmail",
        "authorised": True,
        "needs_authorisation": False,
        "phase": "incremental",
        "last_run_at": None,
        "last_ok_at": None,
        "last_outcome": None,
        "last_detail": None,
        "messages": 0,
        "shadow": True,
    }
    return synced | changes


@pytest.mark.parametrize(
    ("mailbox", "line"),
    [
        (_mailbox(), "personal_gmail  gmail  authorised  shadow mode  not synced yet"),
        (
            _mailbox(sending=False, shadow=False),
            "personal_gmail  gmail  authorised  LIVE  not synced yet",
        ),
        (
            _mailbox(sending=True, shadow=False),
            "personal_gmail  gmail  authorised  LIVE  SENDING ON  not synced yet",
        ),
        (
            _mailbox(sending=True),
            "personal_gmail  gmail  authorised  shadow mode"
            "  sending on, unused in shadow mode  not synced yet",
        ),
        (
            _mailbox(triage=True),
            "personal_gmail  gmail  authorised  shadow mode  sorting on  not synced yet",
        ),
        (_mailbox(triage=False), "personal_gmail  gmail  authorised  shadow mode  not synced yet"),
    ],
)
def test_a_mailbox_that_may_send_says_so_in_capitals(mailbox: dict[str, object], line: str) -> None:
    gateway = Gateway({"GET /mailboxes": (200, {"mailboxes": [mailbox]})})
    assert run(gateway, "mailboxes")[1] == [line]
