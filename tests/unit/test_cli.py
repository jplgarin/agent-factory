"""`af`, the owner's command line: one request per command, with the token of a space."""

import json
import uuid
from typing import Any

import httpx
import pytest

from apps.cli.__main__ import main

TOKEN = "personal-" + "p" * 32
TASK, RUN, APPROVAL = (uuid.UUID(int=n) for n in (1, 2, 3))
APPROVAL_VIEW = {
    "approval_id": str(APPROVAL),
    "task_id": str(TASK),
    "run_id": str(RUN),
    "tool": "mail.send_draft",
    "payload": {
        "agent_id": "email.personal",
        "tool": "mail.send_draft",
        "arguments": {"to": ["a@example.com"]},
    },
    "status": "pending",
    "requested_at": "2026-12-02T10:00:00Z",
    "expires_at": "2026-12-03T10:00:00Z",
    "decided_by": None,
    "decided_at": None,
}
RUN_VIEW = {
    "run_id": str(RUN),
    "status": "done",
    "tainted": False,
    "started_at": "2026-12-02T10:00:00Z",
    "finished_at": "2026-12-02T10:00:09Z",
    "result": {"status": "done", "output": {"summary": "Done."}, "reason": None},
}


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


def run(
    gateway: Gateway, *argv: str, space: str | None = "personal"
) -> tuple[int, list[str], list[str]]:
    out: list[str] = []
    err: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://gateway.test")
    args = ([] if space is None else ["--space", space]) + list(argv)
    return main(args, client=client, out=out.append, err=err.append), out, err


@pytest.fixture(autouse=True)
def _tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)
    monkeypatch.delenv("AF_GATEWAY_TOKEN_SYNAPTION", raising=False)
    monkeypatch.delenv("AF_SPACE", raising=False)


def test_a_task_is_handed_to_the_agent_of_the_chosen_space() -> None:
    gateway = Gateway({"POST /tasks": (202, {"task_id": str(TASK), "status": "pending"})})
    code, out, _ = run(
        gateway, "tasks", "submit", "orchestrator_personal", "Summarise the week.",
        "--topic", "weekly", "--task-id", str(TASK),
    )  # fmt: skip
    assert (code, out) == (0, [f"task {TASK} accepted"])
    (request,) = gateway.requests
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {
        "agent_id": "orchestrator_personal.personal",
        "brief": {"objective": "Summarise the week.", "context": "", "topic": "weekly"},
        "task_id": str(TASK),
    }


def test_a_full_agent_id_is_sent_as_given() -> None:
    gateway = Gateway({"POST /tasks": (202, {"task_id": str(TASK), "status": "pending"})})
    run(gateway, "tasks", "submit", "email.personal", "Triage.")
    assert json.loads(gateway.requests[0].content)["agent_id"] == "email.personal"


def test_a_task_is_shown_with_its_run_and_answer() -> None:
    view = {
        "task_id": str(TASK),
        "status": "succeeded",
        "agent_id": "email.personal",
        "run": RUN_VIEW,
    }
    code, out, _ = run(Gateway({f"GET /tasks/{TASK}": (200, view)}), "tasks", "show", str(TASK))
    assert code == 0
    assert out == [
        f"task {TASK}  succeeded  email.personal",
        f"run  {RUN}  done",
        'output: {"summary": "Done."}',
    ]
    waiting = view | {"status": "pending", "run": None}
    _, out, _ = run(Gateway({f"GET /tasks/{TASK}": (200, waiting)}), "tasks", "show", str(TASK))
    assert out == [f"task {TASK}  pending  email.personal"]


def test_pending_approvals_show_what_would_be_done() -> None:
    gateway = Gateway(
        {"GET /approvals": (200, [APPROVAL_VIEW]), "GET /approvals?all=true": (200, [])}
    )
    code, out, _ = run(gateway, "approvals", "list")
    assert code == 0
    assert out == [
        f"{APPROVAL}  pending  mail.send_draft  by email.personal  expires 2026-12-03T10:00:00Z",
        '    arguments: {"to": ["a@example.com"]}',
    ]
    _, out, _ = run(gateway, "approvals", "list", "--all")
    assert out == ["nothing is waiting for you"]


@pytest.mark.parametrize(
    ("word", "approved", "status"), [("approve", True, "approved"), ("reject", False, "rejected")]
)
def test_a_decision_is_one_request(word: str, approved: bool, status: str) -> None:
    answer = {"approval": APPROVAL_VIEW | {"status": status}, "delivered": True}
    gateway = Gateway({f"POST /approvals/{APPROVAL}": (200, answer)})
    code, out, _ = run(gateway, "approvals", word, str(APPROVAL))
    assert (code, out) == (0, [status])
    assert json.loads(gateway.requests[0].content) == {"approved": approved}


def test_a_decision_that_reached_no_run_says_so() -> None:
    answer = {"approval": APPROVAL_VIEW | {"status": "approved"}, "delivered": False}
    gateway = Gateway({f"POST /approvals/{APPROVAL}": (200, answer)})
    _, out, _ = run(gateway, "approvals", "approve", str(APPROVAL))
    assert out == ["approved  (the run was no longer waiting)"]


def test_a_timeline_lists_every_event_in_order() -> None:
    timeline = {
        "task_id": str(TASK),
        "agent_id": "email.personal",
        "run": RUN_VIEW,
        "events": [
            {
                "seq": 7,
                "occurred_at": "2026-12-02T10:00:00Z",
                "event_type": "task_created",
                "actor": "owner",
                "payload": {"depth": 0},
            },
            {
                "seq": 8,
                "occurred_at": "2026-12-02T10:00:01Z",
                "event_type": "result",
                "actor": "email.personal",
                "payload": {"status": "done"},
            },
        ],
        "steps": [],
    }
    code, out, _ = run(
        Gateway({f"GET /runs/{RUN}/timeline": (200, timeline)}), "runs", "timeline", str(RUN)
    )
    assert code == 0
    assert out[0] == f"run {RUN}  done  email.personal"
    assert out[1].split()[:3] == ["7", "2026-12-02T10:00:00Z", "task_created"]
    assert out[2].endswith('{"status": "done"}')


def test_pausing_one_agent_or_the_whole_space() -> None:
    paused = {"space": "personal", "space_paused": False, "agents": ["email.personal"]}
    everything = {"space": "personal", "space_paused": True, "agents": []}
    nothing = {"space": "personal", "space_paused": False, "agents": []}
    gateway = Gateway(
        {
            "POST /agents/email.personal/pause": (200, paused),
            "POST /pause": (200, everything),
            "POST /resume": (200, nothing),
            "GET /pauses": (200, paused),
        }
    )
    assert run(gateway, "pause", "email")[1] == ["paused in personal: email.personal"]
    assert run(gateway, "pause")[1] == ["paused in personal: every agent"]
    assert run(gateway, "resume")[1] == ["paused in personal: nothing"]
    assert run(gateway, "pauses")[1] == ["paused in personal: email.personal"]
    assert [r.url.path for r in gateway.requests] == [
        "/agents/email.personal/pause",
        "/pause",
        "/resume",
        "/pauses",
    ]


def test_json_prints_the_gateways_answer_as_it_is() -> None:
    answer = {"space": "personal", "space_paused": False, "agents": []}
    code, out, _ = run(Gateway({"GET /pauses": (200, answer)}), "--json", "pauses")
    assert code == 0
    assert json.loads("\n".join(out)) == answer


def test_a_refusal_by_the_gateway_is_shown_and_fails() -> None:
    gateway = Gateway(
        {f"POST /approvals/{APPROVAL}": (409, {"detail": "approval already rejected"})}
    )
    code, out, err = run(gateway, "approvals", "approve", str(APPROVAL))
    assert (code, out, err) == (1, [], ['409: "approval already rejected"'])
    code, _, err = run(Gateway({}), "tasks", "show", str(TASK))
    assert (code, err) == (1, ['404: "no such thing"'])


def test_a_space_and_its_token_are_required() -> None:
    code, _, err = run(Gateway({}), "pauses", space=None)
    assert (code, err) == (2, ["say which space: --space personal or --space synaption"])
    code, _, err = run(Gateway({}), "pauses", space="synaption")
    assert code == 2
    assert err == ["set AF_GATEWAY_TOKEN_SYNAPTION to the gateway token of the synaption space"]


def test_the_space_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_SPACE", "personal")
    gateway = Gateway(
        {"GET /pauses": (200, {"space": "personal", "space_paused": False, "agents": []})}
    )
    assert run(gateway, "pauses", space=None)[0] == 0


def test_each_space_uses_its_own_token_and_its_own_agents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With both tokens at hand, the space asked for decides which one is sent and which
    space a short agent name belongs to."""
    other = "synaption-" + "s" * 32
    monkeypatch.setenv("AF_GATEWAY_TOKEN_SYNAPTION", other)
    answer = {"space": "synaption", "space_paused": False, "agents": ["email.synaption"]}
    gateway = Gateway(
        {
            "POST /agents/email.synaption/pause": (200, answer),
            "POST /tasks": (202, {"task_id": str(TASK), "status": "pending"}),
        }
    )
    code, out, _ = run(gateway, "pause", "email", space="synaption")
    assert (code, out) == (0, ["paused in synaption: email.synaption"])
    code, _, _ = run(gateway, "tasks", "submit", "email", "Triage.", space="synaption")
    assert code == 0
    assert [r.headers["authorization"] for r in gateway.requests] == [f"Bearer {other}"] * 2
    assert json.loads(gateway.requests[1].content)["agent_id"] == "email.synaption"
    # And the other way round, in the same shell.
    code, _, _ = run(gateway, "tasks", "submit", "email", "Triage.", space="personal")
    assert code == 0
    assert gateway.requests[2].headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(gateway.requests[2].content)["agent_id"] == "email.personal"


def test_a_gateway_that_cannot_be_reached_is_reported_without_a_traceback() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    err: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(down), base_url="http://gateway.test")
    code = main(
        ["--space", "personal", "pauses"], client=client, out=lambda _: None, err=err.append
    )
    assert (code, err) == (1, ["the gateway could not be reached: ConnectError"])


def test_an_answer_that_is_not_json_is_an_error() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    err: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(broken), base_url="http://gateway.test")
    code = main(
        ["--space", "personal", "pauses"], client=client, out=lambda _: None, err=err.append
    )
    assert (code, err) == (1, ["502: Bad Gateway"])


# Mailboxes


def _mailbox(**changes: object) -> dict[str, object]:
    synced: dict[str, object] = {
        "mailbox_id": "personal_gmail",
        "provider": "gmail",
        "authorised": True,
        "needs_authorisation": False,
        "phase": "incremental",
        "last_run_at": "2026-12-07T12:05:00Z",
        "last_ok_at": "2026-12-07T12:05:00Z",
        "last_outcome": "ok",
        "last_detail": None,
        "messages": 412,
        "shadow": True,
    }
    return synced | changes


NEVER_RUN = {"phase": None, "last_run_at": None, "last_ok_at": None, "last_outcome": None}


@pytest.mark.parametrize(
    ("mailbox", "line"),
    [
        (
            _mailbox(),
            "personal_gmail  gmail  authorised  shadow mode  412 messages"
            "  last run 2026-12-07T12:05:00Z: ok",
        ),
        (
            _mailbox(phase="full", last_outcome="more", messages=100),
            "personal_gmail  gmail  authorised  shadow mode  100 messages  full sync under way"
            "  last run 2026-12-07T12:05:00Z: more",
        ),
        (
            _mailbox(
                last_run_at="2026-12-07T12:10:00Z",
                last_outcome="unavailable",
                last_detail="accessNotConfigured",
            ),
            "personal_gmail  gmail  authorised  shadow mode  412 messages"
            "  last run 2026-12-07T12:10:00Z: unavailable (accessNotConfigured)"
            "  last good run 2026-12-07T12:05:00Z",
        ),
        (
            _mailbox(phase="full", last_ok_at=None, last_outcome="rate_limited", messages=0),
            "personal_gmail  gmail  authorised  shadow mode  0 messages  full sync under way"
            "  last run 2026-12-07T12:05:00Z: rate_limited  last good run never",
        ),
        (
            _mailbox(
                needs_authorisation=True,
                last_run_at="2026-12-07T12:10:00Z",
                last_outcome="credential_refused",
            ),
            "personal_gmail  gmail  NEEDS AUTHORISING AGAIN (af mailbox auth personal_gmail)"
            "  shadow mode  412 messages  last run 2026-12-07T12:10:00Z: credential_refused"
            "  last good run 2026-12-07T12:05:00Z",
        ),
        (
            _mailbox(messages=0, **NEVER_RUN),
            "personal_gmail  gmail  authorised  shadow mode  not synced yet",
        ),
        (
            # How far back the mailbox is copied from, where the gateway says.
            _mailbox(window_days=240),
            "personal_gmail  gmail  authorised  shadow mode  412 messages of 240 days"
            "  last run 2026-12-07T12:05:00Z: ok",
        ),
        (
            # For how many of the messages the provider's word on the sender was read.
            # None read while mail comes in means its header is not being recognised.
            _mailbox(sender_checks={"passed": 300, "silent": 40}),
            "personal_gmail  gmail  authorised  shadow mode  412 messages"
            "  sender checked by the provider for 340  last run 2026-12-07T12:05:00Z: ok",
        ),
        (
            _mailbox(sender_checks={"passed": 300, "failed": 2}),
            "personal_gmail  gmail  authorised  shadow mode  412 messages"
            "  sender checked by the provider for 302 (2 NOT CONFIRMED)"
            "  last run 2026-12-07T12:05:00Z: ok",
        ),
        (
            _mailbox(sender_checks={}),
            "personal_gmail  gmail  authorised  shadow mode  412 messages"
            "  sender checked by the provider for 0  last run 2026-12-07T12:05:00Z: ok",
        ),
        (
            # The owner switched shadow mode off: the tools change this mailbox. In
            # capitals, so that it is seen.
            _mailbox(shadow=False),
            "personal_gmail  gmail  authorised  LIVE  412 messages"
            "  last run 2026-12-07T12:05:00Z: ok",
        ),
        (
            # A gateway older than this command does not say which mode it is, and the
            # line does not guess.
            {key: value for key, value in _mailbox().items() if key != "shadow"},
            "personal_gmail  gmail  authorised  412 messages  last run 2026-12-07T12:05:00Z: ok",
        ),
        (
            # The schedule has run for it and found it not authorised: that is all there
            # is to say.
            _mailbox(authorised=False, last_ok_at=None, last_outcome="not_authorised", messages=0),
            "personal_gmail  gmail  not authorised",
        ),
        (
            _mailbox(
                mailbox_id="personal_icloud",
                provider="icloud",
                authorised=False,
                messages=0,
                **NEVER_RUN,
            ),
            # An iCloud mailbox is not authorised in a browser: its worker is given a
            # password, or not.
            "personal_icloud  icloud  no password given",
        ),
        (
            _mailbox(mailbox_id="personal_icloud", provider="icloud", messages=0, **NEVER_RUN),
            "personal_icloud  icloud  password given  shadow mode  not synced yet",
        ),
        (
            _mailbox(mailbox_id="personal_icloud", provider="icloud", messages=57),
            "personal_icloud  icloud  password given  shadow mode  57 messages"
            "  last run 2026-12-07T12:05:00Z: ok",
        ),
        (
            _mailbox(
                mailbox_id="personal_icloud",
                provider="icloud",
                needs_authorisation=True,
                last_run_at="2026-12-07T12:10:00Z",
                last_outcome="credential_refused",
                last_detail="AUTHENTICATIONFAILED",
            ),
            "personal_icloud  icloud  PASSWORD REFUSED (af mailbox check personal_icloud)"
            "  shadow mode  412 messages  last run 2026-12-07T12:10:00Z:"
            " credential_refused (AUTHENTICATIONFAILED)  last good run 2026-12-07T12:05:00Z",
        ),
    ],
)
def test_each_mailbox_is_one_line_that_says_how_it_is_doing(
    mailbox: dict[str, object], line: str
) -> None:
    gateway = Gateway({"GET /mailboxes": (200, {"mailboxes": [mailbox]})})
    code, out, _ = run(gateway, "mailboxes")
    assert (code, out) == (0, [line])
    (request,) = gateway.requests
    assert (request.method, request.url.path, request.content) == ("GET", "/mailboxes", b"")


def test_mailboxes_are_listed_in_the_order_of_the_configuration_or_said_to_be_none() -> None:
    both = {"mailboxes": [_mailbox(), _mailbox(mailbox_id="second_gmail")]}
    _, out, _ = run(Gateway({"GET /mailboxes": (200, both)}), "mailboxes")
    assert [line.split()[0] for line in out] == ["personal_gmail", "second_gmail"]
    _, out, _ = run(Gateway({"GET /mailboxes": (200, {"mailboxes": []})}), "mailboxes")
    assert out == ["this space has no mailboxes"]


def test_a_worker_that_does_not_answer_about_the_mailboxes_is_an_error() -> None:
    answer = {"detail": {"outcome": "not_configured"}}
    code, out, err = run(Gateway({"GET /mailboxes": (503, answer)}), "mailboxes")
    assert (code, out, err) == (1, [], ['503: {"outcome": "not_configured"}'])


# Checking the password of an iCloud mailbox

CHECK = "POST /mailboxes/personal_icloud/check"


def _checked(**changes: object) -> dict[str, object]:
    accepted: dict[str, object] = {
        "outcome": "ok",
        "detail": None,
        "capabilities": ["IMAP4REV1", "UIDPLUS"],
        "sent": "marked",
        "folders": [],
        "follows_changes": True,
    }
    return accepted | changes


def test_a_check_is_one_request_and_says_what_the_server_answered() -> None:
    gateway = Gateway({CHECK: (200, _checked())})
    code, out, err = run(gateway, "mailbox", "check", "personal_icloud")
    assert (code, err) == (0, [])
    assert out == [
        "personal_icloud: the mail server accepts the password",
        "sent mail: the folder marked by the server",
        "Its sync starts with the next run, within five minutes.",
        "changes: the server keeps a record of them, and the sync follows it",
        "the server says it can: IMAP4REV1 UIDPLUS",
    ]
    (request,) = gateway.requests
    assert (request.method, request.url.path, request.content) == (
        "POST",
        "/mailboxes/personal_icloud/check",
        b"",
    )
    # No browser, and no listener waiting on this machine: that is for Google.
    # A server without a record of changes, or an answer from before the gateway said.
    for follows in (False, None):
        named = _checked(sent="named", capabilities=[], follows_changes=follows)
        _, out, _ = run(Gateway({CHECK: (200, named)}), "mailbox", "check", "personal_icloud")
        assert out[1] == "sent mail: the folder named in mailboxes.yaml"
        assert out[-2] == "changes: no record of them, so the last 30 days are looked at each time"
        assert out[-1] == "the server says it can: ?"


def test_a_refused_password_says_what_to_do_and_fails() -> None:
    refused = _checked(outcome="credential_refused", detail="AUTHENTICATIONFAILED", sent=None)
    code, out, err = run(Gateway({CHECK: (200, refused)}), "mailbox", "check", "personal_icloud")
    assert (code, err) == (1, [])
    assert out[0] == (
        "personal_icloud: the mail server REFUSES the name or the password (AUTHENTICATIONFAILED)"
    )
    told = " ".join(out)
    # The variable of the space that was asked, and the two things that can be wrong.
    assert "AF_ICLOUD_APP_PASSWORD_PERSONAL" in told
    assert "make up" in told
    assert "`login:`" in told


def test_a_check_in_the_other_space_names_that_spaces_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_SYNAPTION", "synaption-" + "s" * 32)
    path = "POST /mailboxes/work_icloud/check"
    answer = _checked(outcome="not_configured", sent=None)
    code, out, _ = run(
        Gateway({path: (200, answer)}), "mailbox", "check", "work_icloud", space="synaption"
    )
    assert code == 1
    assert out[0] == "work_icloud: the worker has no password to try"
    assert "AF_ICLOUD_APP_PASSWORD_SYNAPTION" in out[1]
    several = _checked(outcome="not_configured", detail="one password several mailboxes", sent=None)
    _, out, _ = run(
        Gateway({path: (200, several)}), "mailbox", "check", "work_icloud", space="synaption"
    )
    assert out[0] == (
        "work_icloud: the worker has no password to try (one password several mailboxes)"
    )


@pytest.mark.parametrize(
    ("answer", "first"),
    [
        (
            _checked(outcome="unavailable", detail="no connection", sent=None),
            "personal_icloud: the mail server gave no usable answer: unavailable (no connection)",
        ),
        (
            _checked(outcome="timed_out", sent=None),
            "personal_icloud: the mail server gave no usable answer: timed_out",
        ),
    ],
)
def test_a_server_that_was_not_reached_did_not_judge_the_password(
    answer: dict[str, object], first: str
) -> None:
    code, out, _ = run(Gateway({CHECK: (200, answer)}), "mailbox", "check", "personal_icloud")
    assert (code, out) == (1, [first, "The password was not judged. Try again later."])


def test_a_google_mailbox_is_sent_to_the_browser_instead() -> None:
    path = "POST /mailboxes/personal_gmail/check"
    answer = _checked(outcome="not_supported", sent=None)
    code, out, _ = run(Gateway({path: (200, answer)}), "mailbox", "check", "personal_gmail")
    assert code == 1
    assert out == [
        "personal_gmail: not an iCloud mailbox. A Google mailbox is authorised in the browser:"
        " af mailbox auth personal_gmail"
    ]


def test_a_mailbox_without_a_folder_of_sent_mail_lists_the_folders_and_fails() -> None:
    answer = _checked(sent="missing", folders=["INBOX", "Sent Messages", 'Odd "name"'])
    code, out, _ = run(Gateway({CHECK: (200, answer)}), "mailbox", "check", "personal_icloud")
    assert code == 1
    assert out[:3] == [
        "personal_icloud: the mail server accepts the password",
        "sent mail: NO FOLDER FOUND. Nothing is synced until one is named.",
        "Add `sent_folder: <name>` for this mailbox in mailboxes.yaml, with one of:",
    ]
    assert out[3] == '  "INBOX", "Sent Messages", "Odd \\"name\\""'
    assert "within five minutes" not in " ".join(out)


def test_a_check_says_where_drafts_go_and_what_to_do_when_nowhere() -> None:
    for how, line in (
        ("marked", "drafts: the folder marked by the server"),
        ("named", "drafts: the folder named in mailboxes.yaml"),
    ):
        answer = _checked(drafts=how)
        code, out, _ = run(Gateway({CHECK: (200, answer)}), "mailbox", "check", "personal_icloud")
        assert code == 0
        assert out[3] == line
    missing = _checked(drafts="missing", folders=["INBOX", "Sent Messages", 'Odd "name"'])
    code, out, _ = run(Gateway({CHECK: (200, missing)}), "mailbox", "check", "personal_icloud")
    # Mail is read and filed all the same, so the check does not fail for it.
    assert code == 0
    assert out[1:3] == [
        "sent mail: the folder marked by the server",
        "Its sync starts with the next run, within five minutes.",
    ]
    assert out[3:8] == [
        "drafts: NO FOLDER FOUND. A reply cannot be put into this mailbox as a draft.",
        "Add `drafts_folder: <name>` for this mailbox in mailboxes.yaml, with one of:",
        '  "INBOX", "Sent Messages", "Odd \\"name\\""',
        "If none of these is for drafts, save a draft in the mailbox's own mail program",
        "first, and check again.",
    ]
    # An answer from before the gateway said anything about drafts: nothing about them.
    code, out, _ = run(Gateway({CHECK: (200, _checked())}), "mailbox", "check", "personal_icloud")
    assert not [line for line in out if line.startswith("drafts")]


def test_a_check_of_a_mailbox_nobody_configured_is_the_gateways_refusal() -> None:
    answer = {"detail": {"outcome": "unknown_mailbox", "mailbox_id": "personal_icloud"}}
    code, out, err = run(Gateway({CHECK: (404, answer)}), "mailbox", "check", "personal_icloud")
    assert (code, out) == (1, [])
    assert err == ['404: {"outcome": "unknown_mailbox", "mailbox_id": "personal_icloud"}']


def test_a_check_as_json_is_the_gateways_answer_and_still_fails_when_refused() -> None:
    refused = _checked(outcome="credential_refused", sent=None)
    code, out, _ = run(
        Gateway({CHECK: (200, refused)}), "--json", "mailbox", "check", "personal_icloud"
    )
    assert code == 1
    assert json.loads("\n".join(out)) == refused
