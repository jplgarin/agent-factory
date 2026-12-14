"""`af jobs`: the owner's job applications and how each one stands, for him to read in a
terminal. Company, role, link and next step are a model's words about mail."""

from typing import Any

import pytest

from tests.unit.test_cli_mail_send import Gateway, run

TOKEN = "personal-token"


@pytest.fixture(autouse=True)
def _tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def job(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "company": "Acme Robotics",
        "role": "Machine Learning Engineer",
        "status": "interview",
        "applied_at": "2026-12-01T09:00:00Z",
        "last_at": "2026-12-09T10:30:00Z",
        "responded": True,
        "response": "interview_invite",
        "link": "https://jobs.acme.example/a/1",
        "next_step": "Pick a time for the call",
        "needs_review": False,
        "messages": 3,
    }
    return one | changes


def jobs(*lines: dict[str, Any], enabled: bool = True, waiting: int = 0) -> Gateway:
    answer = {"enabled": enabled, "waiting": waiting, "lines": list(lines)}
    return Gateway({"GET /jobs": (200, answer)})


def test_each_application_is_shown_with_how_it_stands() -> None:
    quiet = job(
        company="Globex",
        role="",
        status="no_response",
        responded=False,
        link="",
        next_step="",
        needs_review=True,
        messages=1,
    )
    gateway = jobs(job(), quiet, waiting=4)
    code, out, _ = run(gateway, "jobs")
    assert code == 0
    assert out == [
        "Acme Robotics  |  Machine Learning Engineer  |  INTERVIEW",
        "    applied 2026-12-01, last news 2026-12-09, 3 message(s)",
        "    next: Pick a time for the call",
        "    https://jobs.acme.example/a/1",
        "Globex  |  (no role named)  |  no response  CHECK THIS ONE",
        "    applied 2026-12-01, last news 2026-12-09, 1 message(s)",
        "2 application(s), 1 answered.",
        "4 message(s) still to be read.",
    ]
    (request,) = gateway.requests
    assert (request.method, request.url.path) == ("GET", "/jobs")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("status", "said"),
    [
        ("applied", "applied"),
        ("acknowledged", "application confirmed"),
        ("assessment", "ASSESSMENT"),
        ("offer", "OFFER"),
        ("rejected", "rejected"),
        ("something_new", "something_new"),
    ],
)
def test_every_status_has_its_words(status: str, said: str) -> None:
    out = run(jobs(job(status=status, company="")), "jobs")[1]
    assert out[0] == f"(no company named)  |  Machine Learning Engineer  |  {said}"


def test_a_tracker_that_is_off_says_how_it_is_switched_on() -> None:
    out = run(jobs(enabled=False), "jobs")[1]
    assert out == [
        "The job tracker is off. It is switched on with `enabled: true` in"
        " job_tracker.yaml, next to mailboxes.yaml.",
        "0 application(s), 0 answered.",
    ]


def test_nothing_a_model_wrote_reaches_the_terminal_as_a_command_or_a_new_line() -> None:
    forged = job(
        company="Acme\x1b[2J\nGlobex  |  CEO  |  OFFER",
        role="Engineer\x07",
        next_step="Call\nOFFER",
        link="https://x.example/\x1b]0;title\x07",
    )
    out = run(jobs(forged), "jobs")[1]
    assert len(out) == 5
    assert all(c.isprintable() for text in out for c in text)
    assert out[0].startswith("Acme\\u001b[2J Globex  |  CEO  |  OFFER  |  Engineer\\u0007  |  ")


def test_a_worker_that_does_not_answer_about_the_jobs_is_an_error() -> None:
    gateway = Gateway({"GET /jobs": (503, {"detail": "the space's worker did not answer"})})
    code, out, err = run(gateway, "jobs")
    assert (code, out) == (1, [])
    assert "did not answer" in err[0]


@pytest.mark.parametrize(
    ("outcome", "code", "says"),
    [
        ("written", 0, "Written: job_applications.xlsx"),
        ("unchanged", 0, "Nothing new"),
        ("off", 1, "the job tracker is off"),
        ("no_folder", 1, "AF_REPORTS_DIR_HOST"),
        ("in_use", 1, "Close it in Excel"),
        ("unreadable", 1, "left as it is"),
        ("failed", 1, "Not written: failed."),
        ("something_new", 1, "Not written: something_new."),
    ],
)
def test_the_owner_is_told_how_writing_the_report_went(outcome: str, code: int, says: str) -> None:
    gateway = Gateway({"POST /jobs/export": (200, {"outcome": outcome, "applications": 2})})
    got, out, _ = run(gateway, "jobs", "export")
    assert got == code
    assert len(out) == 1
    assert says in out[0]
    (request,) = gateway.requests
    assert (request.method, request.url.path, request.content) == ("POST", "/jobs/export", b"")


def test_a_worker_that_does_not_answer_about_the_report_is_an_error() -> None:
    gateway = Gateway({"POST /jobs/export": (503, {"detail": "the space's worker did not answer"})})
    code, out, err = run(gateway, "jobs", "export")
    assert (code, out) == (1, [])
    assert "did not answer" in err[0]


def test_the_owner_is_told_whether_the_audit_log_is_intact() -> None:
    intact = {
        "valid": True,
        "entries": 412,
        "first_invalid_seq": None,
        "reason": None,
        "head_seq": 412,
        "head_hash": "ab" * 32,
    }
    gateway = Gateway({"GET /audit/verify": (200, intact)})
    code, out, _ = run(gateway, "audit", "verify")
    assert (code, out) == (
        0,
        [
            "The audit log is intact: 412 entries, each follows the last.",
            f"it ends at entry 412, hash {'ab' * 32}",
        ],
    )
    broken = intact | {
        "valid": False,
        "entries": 17,
        "first_invalid_seq": 18,
        "reason": "hash does not match the event's contents",
    }
    code, out, _ = run(Gateway({"GET /audit/verify": (200, broken)}), "audit", "verify")
    # Not intact is an error for whatever runs the command, and it says where.
    assert code == 1
    assert out[0] == (
        "THE AUDIT LOG IS NOT INTACT at entry 18: hash does not match the event's contents"
    )
    assert out[1].startswith("17 entries before it are in order.")


def test_the_status_of_a_space_is_a_few_lines_of_numbers() -> None:
    busy = {
        "since": "2026-12-13T12:00:00Z",
        "ended": {"failed": 3, "done": 131, "escalated": 1},
        "reasons": [{"reason": "workflow_lost", "runs": 3}, {"reason": "paused", "runs": 1}],
        "under_way": 2,
        "oldest_under_way": "2026-12-14T09:30:00Z",
        "pending_approvals": 1,
        "llm_calls": 140,
        "tool_calls": 12,
        "cost_usd": "0.418300",
    }
    gateway = Gateway({"GET /status?hours=24": (200, busy)})
    code, out, _ = run(gateway, "status")
    assert (code, out) == (
        0,
        [
            "personal, the last 24 hours",
            "runs ended: 131 done, 3 failed, 1 escalated",
            "  not done because: workflow_lost 3, paused 1",
            "under way: 2, the oldest since 2026-12-14T09:30:00Z",
            "waiting for you: 1 (af --space personal approvals list)",
            "model calls: 140, tool calls: 12, cost: 0.42 USD",
        ],
    )
    quiet = busy | {
        "ended": {},
        "reasons": [],
        "under_way": 0,
        "oldest_under_way": None,
        "pending_approvals": 0,
        "llm_calls": 0,
        "tool_calls": 0,
        "cost_usd": "0",
    }
    code, out, _ = run(Gateway({"GET /status?hours=72": (200, quiet)}), "status", "--hours", "72")
    assert (code, out) == (
        0,
        [
            "personal, the last 72 hours",
            "runs ended: none",
            "under way: 0",
            "waiting for you: nothing",
            "model calls: 0, tool calls: 0, cost: 0.00 USD",
        ],
    )
