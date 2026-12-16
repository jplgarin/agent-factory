"""`af jobs`: the owner's job applications and how each one stands, for him to read in a
terminal. Company, role, link and next step are a model's words about mail."""

import json
from typing import Any

import pytest

from tests.unit.test_cli_mail_send import Gateway, Typed, run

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
        "id": "a1b2c3d4-0000-4000-8000-000000000001",
        "set_by_owner": False,
        "news_since": False,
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
        # The id at the start is how he names this application to `af jobs set`.
        "a1b2c3d4  Acme Robotics  |  Machine Learning Engineer  |  INTERVIEW",
        "    applied 2026-12-01, last news 2026-12-09, 3 message(s)",
        "    next: Pick a time for the call",
        "    https://jobs.acme.example/a/1",
        "a1b2c3d4  Globex  |  (no role named)  |  no response  CHECK THIS ONE",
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
    assert out[0] == f"a1b2c3d4  (no company named)  |  Machine Learning Engineer  |  {said}"


def test_a_status_the_owner_set_is_marked_as_his_and_not_the_mails() -> None:
    his = job(status="rejected", set_by_owner=True)
    out = run(jobs(his), "jobs")[1]
    assert (
        out[0] == "a1b2c3d4  Acme Robotics  |  Machine Learning Engineer  |  rejected (you said so)"
    )
    assert "mail about it arrived" not in " ".join(out)
    # Mail that came after he said so is not overruled quietly.
    later = job(status="rejected", set_by_owner=True, news_since=True, needs_review=True)
    out = run(jobs(later), "jobs")[1]
    assert out[0].endswith("rejected (you said so)  CHECK THIS ONE")
    assert out[2] == "    mail about it arrived after you set that status"


@pytest.mark.parametrize(
    ("answer", "code", "says"),
    [
        (
            {"outcome": "ok", "company": "Acme Robotics", "role": "Engineer", "found": 1},
            0,
            "Acme Robotics | Engineer: rejected, because you said so. Mail cannot change it"
            " back, and `af jobs set a1b2c3d4 auto` undoes this.",
        ),
        ({"outcome": "not_found", "found": 0}, 0, "No application of yours begins with a1b2c3d4."),
        ({"outcome": "ambiguous", "found": 3}, 0, "3 of your applications begin with a1b2c3d4."),
        ({"outcome": "off", "found": 0}, 0, "Not set: off."),
    ],
)
def test_the_owner_is_told_what_came_of_setting_a_status(
    answer: dict[str, Any], code: int, says: str
) -> None:
    gateway = Gateway({"POST /jobs/status": (200, {"company": "", "role": ""} | answer)})
    got, out, _ = run(gateway, "jobs", "set", "a1b2c3d4", "rejected")
    assert (got, out[0].startswith(says)) == (code, True)
    (request,) = gateway.requests
    assert (request.method, request.url.path) == ("POST", "/jobs/status")
    assert json.loads(request.content) == {"id_prefix": "a1b2c3d4", "status": "rejected"}


def test_going_back_to_what_the_mail_says_sends_no_status() -> None:
    gateway = Gateway(
        {"POST /jobs/status": (200, {"outcome": "ok", "company": "Acme", "role": ""})}
    )
    out = run(gateway, "jobs", "set", "a1b2c3d4", "auto")[1]
    assert out == ["Acme | (no role named): back to what its mail says."]
    assert json.loads(gateway.requests[0].content) == {"id_prefix": "a1b2c3d4", "status": None}


@pytest.mark.parametrize("given", ["a1b2", "zzzzzzzz", "a1b2c3d", "a1b2c3d4!"])
def test_too_little_of_an_id_is_refused_before_anything_is_asked(
    given: str, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway = Gateway({})
    with pytest.raises(SystemExit) as refused:
        run(gateway, "jobs", "set", given, "rejected")
    assert refused.value.code == 2
    assert "at least the first 8 characters" in capsys.readouterr().err
    assert gateway.requests == []


def test_a_status_that_is_not_one_is_refused_before_anything_is_asked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gateway = Gateway({})
    with pytest.raises(SystemExit):
        run(gateway, "jobs", "set", "a1b2c3d4", "hired")
    assert "invalid choice" in capsys.readouterr().err
    assert gateway.requests == []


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
    assert out[0].startswith(
        "a1b2c3d4  Acme\\u001b[2J Globex  |  CEO  |  OFFER  |  Engineer\\u0007  |  "
    )


# Joining the applications that are read as one job


def group(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "company": "Acme Robotics",
        "role": "Machine Learning Engineer",
        "kept": "a1b2c3d4-0000-4000-8000-000000000001",
        "joined": 1,
        "messages": 2,
        "left_alone": False,
    }
    return one | changes


def merging(*groups: dict[str, Any], applied: tuple[dict[str, Any], ...] | None = None) -> Gateway:
    answers: dict[str, tuple[int, Any]] = {
        "POST /jobs/merge?apply=false": (200, {"outcome": "ok", "applied": False, "groups": groups})
    }
    if applied is not None:
        answers["POST /jobs/merge?apply=true"] = (
            200,
            {"outcome": "ok", "applied": True, "groups": applied},
        )
    return Gateway(answers)


def test_nothing_is_joined_until_the_owner_types_the_word() -> None:
    gateway = merging(group(), applied=(group(),))
    typed = Typed("join")
    code, out, _ = run(gateway, "jobs", "merge", typed=typed)
    assert code == 0
    # What would be joined, read first, and then the same reading joined.
    assert out[:2] == [
        "a1b2c3d4  Acme Robotics  |  Machine Learning Engineer",
        "    would join 1 other(s) into this one, 2 message(s) would move",
    ]
    assert out[-1] == "Joined 1 group(s)."
    assert typed.asked == ["Type join to join these 1 group(s): "]
    assert [f"{r.method} {r.url.raw_path.decode()}" for r in gateway.requests] == [
        "POST /jobs/merge?apply=false",
        "POST /jobs/merge?apply=true",
    ]


@pytest.mark.parametrize("answer", ["", "yes", "JOIN", " j "])
def test_anything_else_typed_leaves_the_applications_as_they_are(answer: str) -> None:
    gateway = merging(group(), applied=(group(),))
    code, out, _ = run(gateway, "jobs", "merge", typed=Typed(answer))
    assert (code, out[-1]) == (0, "not joined: left as they are")
    assert [r.url.raw_path.decode() for r in gateway.requests] == ["/jobs/merge?apply=false"]


def test_with_nothing_to_join_the_owner_is_not_asked() -> None:
    gateway = merging()
    typed = Typed()
    code, out, _ = run(gateway, "jobs", "merge", typed=typed)
    assert (code, typed.asked) == (0, [])
    assert out == ["Nothing to join: no two of your applications are read as the same job."]


def test_a_group_the_owner_already_spoke_about_twice_is_left_alone() -> None:
    his = group(joined=2, left_alone=True)
    gateway = merging(his)
    typed = Typed()
    code, out, _ = run(gateway, "jobs", "merge", typed=typed)
    # Which of the three he meant is his to say, so nothing is joined and nothing asked.
    assert (code, typed.asked) == (0, [])
    assert out[1].startswith("    LEFT ALONE: you set a status on more than one of these 3.")
    assert out[-1] == "Would join 0 group(s). 1 left alone."
    assert [r.url.raw_path.decode() for r in gateway.requests] == ["/jobs/merge?apply=false"]


def test_a_group_left_alone_does_not_stop_the_others_being_joined() -> None:
    his = group(kept="bbbbbbbb-0000-4000-8000-000000000002", left_alone=True)
    gateway = merging(group(), his, applied=(group(), his))
    typed = Typed("join")
    code, out, _ = run(gateway, "jobs", "merge", typed=typed)
    assert (code, typed.asked) == (0, ["Type join to join these 1 group(s): "])
    assert out[-1] == "Joined 1 group(s). 1 left alone."


def test_a_tracker_that_is_off_joins_nothing_and_says_how_it_is_switched_on() -> None:
    gateway = Gateway({"POST /jobs/merge?apply=false": (200, {"outcome": "off", "groups": []})})
    typed = Typed()
    code, out, _ = run(gateway, "jobs", "merge", typed=typed)
    assert (code, typed.asked) == (1, [])
    assert out == [
        "The job tracker is off, so nothing was looked at. It is switched on with"
        " `enabled: true` in job_tracker.yaml, next to mailboxes.yaml."
    ]


def test_nothing_a_model_wrote_about_a_company_reaches_the_terminal_as_a_command() -> None:
    forged = group(company="Acme\x1b[2J\nGlobex", role="Engineer\x07")
    out = run(merging(forged), "jobs", "merge", typed=Typed(""))[1]
    assert all(c.isprintable() for text in out for c in text)
    assert out[0] == "a1b2c3d4  Acme\\u001b[2J Globex  |  Engineer\\u0007"


def test_a_worker_that_does_not_answer_about_a_join_is_an_error() -> None:
    gateway = Gateway(
        {"POST /jobs/merge?apply=false": (503, {"detail": "the space's worker did not answer"})}
    )
    code, out, err = run(gateway, "jobs", "merge", typed=Typed())
    assert (code, out) == (1, [])
    assert "did not answer" in err[0]


def test_asking_for_the_answer_as_json_joins_nothing() -> None:
    # --json is for a machine, which cannot be asked, so it only reads what would be
    # joined. Nothing is joined without the word typed.
    gateway = merging(group())
    typed = Typed()
    code, out, _ = run(gateway, "--json", "jobs", "merge", typed=typed)
    assert (code, typed.asked) == (0, [])
    assert json.loads("".join(out))["applied"] is False
    assert [r.url.raw_path.decode() for r in gateway.requests] == ["/jobs/merge?apply=false"]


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
