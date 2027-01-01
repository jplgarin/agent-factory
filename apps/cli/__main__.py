"""`af`: the owner's command line for the gateway (SPEC 4.6).

It is a thin client. Everything it does is one request to the gateway with the bearer token
of a space, so it can do nothing the gateway would not let that token do.

    export AF_GATEWAY_URL=https://<machine>.<tailnet>.ts.net
    export AF_GATEWAY_TOKEN_PERSONAL=...
    af --space personal approvals list
    af --space personal approvals approve <approval id>

Authorising a mailbox is the one command that does more than one request: it opens Google's
consent page in your browser and waits on this machine for the answer (ADR 0007).

    af --space personal mailbox auth personal_gmail
    af --space personal mailboxes

An iCloud mailbox has an app-specific password, which the worker is given in `.env`. This
command has the worker log in with it once and says what the mail server answered:

    af --space personal mailbox check personal_icloud

An agent writes drafts into a mailbox and can send nothing. These two commands show you the
drafts and send the one you say, after showing you who it goes to and all of what it says:

    af --space personal mail drafts
    af --space personal mail send <draft id>

For a mailbox with `triage: true` the email agent sorts each new message. This shows what
it said about the latest ones:

    af --space personal mail triage

Your job applications, how each one stands, and the two commands that change that. `set`
has your word beat what the mail says; `merge` shows the applications that are read as the
same job today and joins them once you type the word, because a join moves mail from one
application to another and no command puts it back:

    af --space personal jobs
    af --space personal jobs set <id> rejected
    af --space personal jobs merge

Your brain is what you told your agents to keep in mind, a line at a time and in your own
words. A line is kept only if it passes the rules, and `forget` shows you the line and
takes it back once you type the word:

    af --space personal brain
    af --space personal brain add preference "Firmo siempre como Alex" --area mail_writing
    af --space personal brain forget 3
"""

import argparse
import json
import os
import platform
import re
import sys
import uuid
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

import httpx

from apps.cli.loopback import LoopbackListener
from core.brain.models import (
    MAX_ACTIVE_PER_AREA,
    MAX_TEXT_CHARS,
    MAX_WHY_CHARS,
    READ_BY_AGENTS,
    TOLD_ABOUT_HIM,
    Area,
    Kind,
)
from core.domain.space import Space
from core.markets.models import Reading
from core.markets.telling import FRED_NOTICE, NAMED, PAGES, PUBLISHERS, line_of, origin_of
from core.messaging.render import market_line
from core.spend.models import DEFAULT_DAYS, DEFAULT_MONTHS, MAX_DAYS, MAX_MONTHS
from core.spend.money import places_needed, written_amount

DEFAULT_URL = "http://127.0.0.1:8000"
TIMEOUT_S = 30.0
# The gateway waits for the space's worker, which talks to Google.
AUTH_TIMEOUT_S = 60.0
# The gateway waits for the space's worker, which logs in to a mail server.
CHECK_TIMEOUT_S = 90.0
# The gateway waits for the space's worker, which asks the mailbox to send.
SEND_TIMEOUT_S = 100.0
ICLOUD = "icloud"
# A draft's ID, or the first characters of one.
DRAFT_ID_START = re.compile(r"[0-9a-f]{8,64}")
# How much of a draft's ID is shown. It is enough to name the draft.
SHOWN_ID_CHARS = 12
# What you type to have a draft sent.
SEND_WORD = "send"
# What you type to have the applications read as one job joined. A join moves the mail of
# one application onto another and no command undoes it, so it is asked for in words.
MERGE_WORD = "join"
# What you type to have an entry of your brain taken back.
FORGET_WORD = "forget"
RULE = "-" * 60
Printer = Callable[[str], None]
Asker = Callable[[str], str]


class CliError(Exception):
    """The command cannot be sent as it is. Nothing has been sent."""


class FailedError(Exception):
    """The command was begun and did not go through."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="af", description="Talk to the Agent Factory gateway.")
    parser.add_argument(
        "--space", choices=[s.value for s in Space], default=os.environ.get("AF_SPACE")
    )
    parser.add_argument("--url", default=os.environ.get("AF_GATEWAY_URL", DEFAULT_URL))
    parser.add_argument("--json", action="store_true", help="print the gateway's answer as JSON")
    commands = parser.add_subparsers(dest="command", required=True)

    tasks = commands.add_parser("tasks", help="hand a task to an agent, or look at one")
    task = tasks.add_subparsers(dest="action", required=True)
    submit = task.add_parser("submit")
    submit.add_argument("agent", help="for example orchestrator_personal")
    submit.add_argument("objective")
    submit.add_argument("--context", default="")
    submit.add_argument("--topic")
    submit.add_argument("--task-id", type=uuid.UUID, help="repeat a request that got no answer")
    task.add_parser("show").add_argument("task_id", type=uuid.UUID)

    approvals = commands.add_parser("approvals", help="see and decide what waits for you")
    approval = approvals.add_subparsers(dest="action", required=True)
    approval.add_parser("list").add_argument("--all", action="store_true")
    approval.add_parser("approve").add_argument("approval_id", type=uuid.UUID)
    approval.add_parser("reject").add_argument("approval_id", type=uuid.UUID)

    runs = commands.add_parser("runs", help="what a run did, step by step")
    runs.add_subparsers(dest="action", required=True).add_parser("timeline").add_argument(
        "run_id", type=uuid.UUID
    )

    for name, text in (
        ("pause", "stop an agent, or every agent of the space"),
        ("resume", "undo a pause"),
    ):
        commands.add_parser(name, help=text).add_argument("agent", nargs="?")
    commands.add_parser("pauses", help="what is paused now")
    state = commands.add_parser(
        "status", help="how the space has been doing: runs, failures, what waits, what it cost"
    )
    state.add_argument("--hours", type=int, default=24, help="how far back to look (default 24)")
    audit = commands.add_parser("audit", help="check the audit log")
    audit.add_subparsers(dest="action", required=True).add_parser(
        "verify", help="recompute the whole log and say whether it is intact"
    )

    mailbox = commands.add_parser("mailbox", help="authorise a mailbox, or check its password")
    actions = mailbox.add_subparsers(dest="action", required=True)
    auth = actions.add_parser("auth", help="authorise a Google mailbox in the browser")
    auth.add_argument("mailbox_id", help="for example personal_gmail")
    auth.add_argument("--no-browser", action="store_true", help="only print the address")
    auth.add_argument("--wait", type=float, default=300.0, help="seconds to wait for your consent")
    check = actions.add_parser("check", help="log in to an iCloud mailbox once")
    check.add_argument("mailbox_id", help="for example personal_icloud")
    commands.add_parser("mailboxes", help="how each mailbox of the space is doing")
    jobs = commands.add_parser("jobs", help="your job applications and how each one stands")
    job = jobs.add_subparsers(dest="action")
    job.add_parser("export", help="write the Excel report into your reports folder now")
    status_set = job.add_parser(
        "set", help="say how one application stands, whatever its mail says"
    )
    status_set.add_argument(
        "id", type=_application_id, help="the id at the start of the application's line"
    )
    status_set.add_argument(
        "status",
        choices=[*_JOB_STATUS, "auto"],
        help="auto: go back to what the mail says",
    )
    job.add_parser(
        "merge", help="read which applications are the same job and, if you say so, join them"
    )
    brain = commands.add_parser(
        "brain", help="what you told your agents to keep in mind, in your own words"
    )
    brains = brain.add_subparsers(dest="action")
    add = brains.add_parser("add", help="keep one line, if it passes the rules")
    add.add_argument(
        "kind",
        choices=[kind.value for kind in Kind],
        help="about: something true of you. preference: how you want a thing done",
    )
    add.add_argument("text", help=f"one line in quotes, up to {MAX_TEXT_CHARS} characters")
    add.add_argument(
        "--area",
        action="append",
        required=True,
        choices=[area.value for area in Area],
        help="the work it is for. Give it once for each area",
    )
    add.add_argument("--why", help=f"why, kept beside the line. Up to {MAX_WHY_CHARS} characters")
    forget = brains.add_parser("forget", help="read one entry and, if you say so, take it back")
    forget.add_argument("number", type=int, help="its number in `af brain`")
    digest = commands.add_parser(
        "digest", help="a day of your mail: what needs you, what was filed"
    )
    digest.add_argument(
        "--now", action="store_true", help="today so far, and not the last whole day"
    )

    brief = commands.add_parser(
        "brief", help="the short message Synora sends you in the morning, and what it has sent"
    )
    briefs = brief.add_subparsers(dest="action", required=True)
    briefs.add_parser("show", help="build today's brief and show it, sending nothing")
    briefs.add_parser("sent", help="what the channel has done, the latest first")
    briefs.add_parser("now", help="say the brief now, as the morning schedule would")

    facts = commands.add_parser(
        "facts", help="the facts told to you through the day, who states each, and what was dropped"
    )
    facts.add_argument("--limit", type=int, default=10, help="how many, newest first")
    facts.add_argument("--quotes", action="store_true", help="show what each site was found to say")
    facts.add_subparsers(dest="action").add_parser(
        "now", help="make one more now: it asks two models and pays for a search"
    )

    news = commands.add_parser(
        "news", help="the news told to you from your outlets, and who reports each story"
    )
    news.add_argument("--limit", type=int, default=1, help="how many briefs, newest first")
    news.add_argument("--items", action="store_true", help="show every item grouped into a story")
    news_actions = news.add_subparsers(dest="action")
    news_actions.add_parser("now", help="tell the news now, besides the day's own")
    news_actions.add_parser("feeds", help="how each feed of your news.yaml answers now")

    markets = commands.add_parser(
        "markets", help="how the markets closed, where each figure is from and how it was checked"
    )
    markets.add_argument("--limit", type=int, default=1, help="how many times, newest first")
    markets.add_subparsers(dest="action").add_parser(
        "now", help="tell it now, besides the day's own: twice a day at most"
    )

    spend = commands.add_parser("spend", help="what your agents cost, by the day and by the month")
    spend.add_argument(
        "--days", type=int, default=DEFAULT_DAYS, help=f"days to show, up to {MAX_DAYS}"
    )
    spend.add_argument(
        "--months", type=int, default=DEFAULT_MONTHS, help=f"months to show, up to {MAX_MONTHS}"
    )

    mail = commands.add_parser(
        "mail", help="see how your mail was sorted and the drafts in your mailboxes, and send one"
    )
    mails = mail.add_subparsers(dest="action", required=True)
    mails.add_parser("drafts", help="the drafts your mailboxes were given")
    shadow = mails.add_parser("shadow", help="what was recorded in shadow mode and not done")
    shadow.add_argument("--limit", type=int, default=30, help="how many messages, newest first")
    triage = mails.add_parser("triage", help="what the email agent said about your latest mail")
    triage.add_argument("--limit", type=int, default=30, help="how many messages, newest first")
    send = mails.add_parser("send", help="read one draft and, if you say so, send it")
    send.add_argument("draft_id", help="from `af mail drafts`: a draft's ID or its beginning")
    return parser


def _agent_id(name: str, space: str) -> str:
    """`orchestrator_personal` is short for `orchestrator_personal.personal`."""
    return name if "." in name else f"{name}.{space}"


def _token(space: str) -> str:
    variable = f"AF_GATEWAY_TOKEN_{space.upper()}"
    token = os.environ.get(variable, "")
    if not token:
        raise CliError(f"set {variable} to the gateway token of the {space} space")
    return token


def _request(args: argparse.Namespace) -> tuple[str, str, dict[str, Any] | None]:
    """The method, path and body of the one request a command makes."""
    space = args.space
    if args.command == "tasks" and args.action == "submit":
        brief: dict[str, Any] = {"objective": args.objective, "context": args.context}
        if args.topic:
            brief["topic"] = args.topic
        body: dict[str, Any] = {"agent_id": _agent_id(args.agent, space), "brief": brief}
        if args.task_id:
            body["task_id"] = str(args.task_id)
        return "POST", "/tasks", body
    if args.command == "tasks":
        return "GET", f"/tasks/{args.task_id}", None
    if args.command == "approvals" and args.action == "list":
        return "GET", "/approvals?all=true" if args.all else "/approvals", None
    if args.command == "approvals":
        approved = args.action == "approve"
        return "POST", f"/approvals/{args.approval_id}", {"approved": approved}
    if args.command == "runs":
        return "GET", f"/runs/{args.run_id}/timeline", None
    if args.command == "audit":
        return "GET", "/audit/verify", None
    if args.command in ("pause", "resume"):
        if args.agent:
            return "POST", f"/agents/{_agent_id(args.agent, space)}/{args.command}", None
        return "POST", f"/{args.command}", None
    if args.command == "status":
        return "GET", f"/status?hours={args.hours}", None
    if args.command == "mailboxes":
        return "GET", "/mailboxes", None
    if args.command == "mailbox":
        return "POST", f"/mailboxes/{args.mailbox_id}/check", None
    if args.command == "jobs" and args.action == "export":
        return "POST", "/jobs/export", None
    if args.command == "jobs" and args.action == "set":
        wanted = None if args.status == "auto" else args.status
        return "POST", "/jobs/status", {"id_prefix": args.id, "status": wanted}
    if args.command == "jobs" and args.action == "merge":
        # Only what would be joined. The join itself is asked for in words, and --json
        # is for a machine, which cannot be asked.
        return "POST", "/jobs/merge?apply=false", None
    if args.command == "jobs":
        return "GET", "/jobs", None
    if args.command == "brain" and args.action == "add":
        body = {"kind": args.kind, "areas": args.area, "text": args.text}
        if args.why:
            body["why"] = args.why
        return "POST", "/brain", body
    if args.command == "brain":
        return "GET", "/brain", None
    if args.command == "digest":
        return "GET", "/mail/digest?now=true" if args.now else "/mail/digest", None
    if args.command == "brief" and args.action == "sent":
        return "GET", "/brief", None
    if args.command == "brief":
        # `show` builds it and carries nothing. `now` goes through everything that stands
        # between a schedule and a message, and the answer says what stopped it.
        return "POST", f"/brief?dry_run={'true' if args.action == 'show' else 'false'}", None
    if args.command == "facts" and args.action == "now":
        return "POST", "/facts", None
    if args.command == "facts":
        return "GET", f"/facts?limit={args.limit}", None
    if args.command == "news" and args.action == "now":
        return "POST", "/news", None
    if args.command == "news" and args.action == "feeds":
        return "GET", "/news/feeds", None
    if args.command == "news":
        return "GET", f"/news?limit={args.limit}", None
    if args.command == "markets" and args.action == "now":
        return "POST", "/markets", None
    if args.command == "markets":
        return "GET", f"/markets?limit={args.limit}", None
    if args.command == "spend":
        return "GET", f"/spend?days={args.days}&months={args.months}", None
    if args.command == "mail" and args.action == "shadow":
        return "GET", f"/mail/shadow?limit={args.limit}", None
    if args.command == "mail" and args.action == "triage":
        return "GET", f"/mail/triage?limit={args.limit}", None
    if args.command == "mail":
        return "GET", "/mail/drafts", None
    return "GET", "/pauses", None


def _approval_lines(approval: dict[str, Any]) -> list[str]:
    payload = approval["payload"]
    return [
        f"{approval['approval_id']}  {approval['status']}  {approval['tool']}"
        f"  by {payload.get('agent_id', '?')}  expires {approval['expires_at']}",
        f"    arguments: {json.dumps(payload.get('arguments', {}), sort_keys=True)}",
    ]


def _mailbox_line(mailbox: dict[str, Any]) -> str:
    """One mailbox: whether it is authorised, how much of it is kept and how its last sync
    went."""
    parts = [f"{mailbox['mailbox_id']}  {mailbox['provider']}"]
    # An iCloud mailbox is not authorised in a browser: the worker is given its password.
    icloud = mailbox["provider"] == ICLOUD
    if mailbox["needs_authorisation"] and icloud:
        parts.append(f"PASSWORD REFUSED (af mailbox check {mailbox['mailbox_id']})")
    elif mailbox["needs_authorisation"]:
        parts.append(f"NEEDS AUTHORISING AGAIN (af mailbox auth {mailbox['mailbox_id']})")
    elif not mailbox["authorised"]:
        return f"{parts[0]}  {'no password given' if icloud else 'not authorised'}"
    else:
        parts.append("password given" if icloud else "authorised")
    # Said in capitals where the tools may change the mailbox: that is the owner's doing,
    # and it should be seen. A gateway older than this command does not say which it is.
    shadow = mailbox.get("shadow")
    if shadow is not None:
        parts.append("shadow mode" if shadow else "LIVE")
    if mailbox.get("sending"):
        # Nothing is sent from a mailbox in shadow mode, whatever this says.
        parts.append("SENDING ON" if shadow is False else "sending on, unused in shadow mode")
    if mailbox.get("triage"):
        parts.append("sorting on")
    if mailbox["last_run_at"] is None:
        return "  ".join([*parts, "not synced yet"])
    days = mailbox.get("window_days")
    parts.append(f"{mailbox['messages']} messages" + (f" of {days} days" if days else ""))
    # A gateway older than this command does not say.
    checks = mailbox.get("sender_checks")
    if checks is not None:
        failed = checks.get("failed", 0)
        parts.append(
            f"sender checked by the provider for {sum(checks.values())}"
            + (f" ({failed} NOT CONFIRMED)" if failed else "")
        )
    if mailbox["phase"] == "full":
        parts.append("full sync under way")
    outcome = mailbox["last_outcome"] or "?"
    if mailbox["last_detail"]:
        outcome += f" ({mailbox['last_detail']})"
    parts.append(f"last run {mailbox['last_run_at']}: {outcome}")
    if mailbox["last_ok_at"] != mailbox["last_run_at"]:
        parts.append(f"last good run {mailbox['last_ok_at'] or 'never'}")
    return "  ".join(parts)


def _password_variable(space: str) -> str:
    return f"AF_ICLOUD_APP_PASSWORD_{space.upper()}"


def _check_lines(args: argparse.Namespace, answer: dict[str, Any]) -> list[str]:
    """What one login to a mailbox's server showed, and what to do about it."""
    name, outcome = args.mailbox_id, answer["outcome"]
    detail = f" ({answer['detail']})" if answer.get("detail") else ""
    variable = _password_variable(args.space)
    if outcome == "credential_refused":
        return [
            f"{name}: the mail server REFUSES the name or the password{detail}",
            "Nothing is tried again until a check goes through.",
            f"Put the app-specific password into .env as {variable}, run `make up`,",
            "and check again. If the password is right, the name may be what is refused:",
            "set `login:` for this mailbox in mailboxes.yaml to its full address.",
        ]
    if outcome == "not_configured":
        return [
            f"{name}: the worker has no password to try{detail}",
            f"Put the app-specific password into .env as {variable} and run `make up`.",
            "A space is given one iCloud password, so it can hold one iCloud mailbox.",
        ]
    if outcome == "not_supported":
        return [
            f"{name}: not an iCloud mailbox. A Google mailbox is authorised in the browser:"
            f" af mailbox auth {name}"
        ]
    if outcome != "ok":
        return [
            f"{name}: the mail server gave no usable answer: {outcome}{detail}",
            "The password was not judged. Try again later.",
        ]
    lines = [f"{name}: the mail server accepts the password"]
    if answer["sent"] == "missing":
        lines += [
            "sent mail: NO FOLDER FOUND. Nothing is synced until one is named.",
            "Add `sent_folder: <name>` for this mailbox in mailboxes.yaml, with one of:",
            "  " + ", ".join(json.dumps(folder) for folder in answer["folders"]),
        ]
    else:
        found = "marked by the server" if answer["sent"] == "marked" else "named in mailboxes.yaml"
        lines += [
            f"sent mail: the folder {found}",
            "Its sync starts with the next run, within five minutes.",
        ]
    if answer.get("drafts") == "missing":
        lines += [
            "drafts: NO FOLDER FOUND. A reply cannot be put into this mailbox as a draft.",
            "Add `drafts_folder: <name>` for this mailbox in mailboxes.yaml, with one of:",
            "  " + ", ".join(json.dumps(folder) for folder in answer["folders"]),
            "If none of these is for drafts, save a draft in the mailbox's own mail program",
            "first, and check again.",
        ]
    elif answer.get("drafts") is not None:
        found = (
            "marked by the server" if answer["drafts"] == "marked" else "named in mailboxes.yaml"
        )
        lines.append(f"drafts: the folder {found}")
    if answer.get("follows_changes"):
        lines.append("changes: the server keeps a record of them, and the sync follows it")
    else:
        lines.append("changes: no record of them, so the last 30 days are looked at each time")
    lines.append(f"the server says it can: {' '.join(answer['capabilities']) or '?'}")
    return lines


def _quoted(text: str) -> str:
    """A text between quotes, with its accents as they are. It has been through
    `_visible`, so what does not show is already written out as its number."""
    return json.dumps(text, ensure_ascii=False)


def _visible(text: str) -> str:
    """A text with nothing in it that a terminal would act on or leave unseen. What you
    approve has to be all of what is sent, so a character that does not show is written
    out as its number."""
    return "".join(c if c.isprintable() or c in "\n\t" else f"\\u{ord(c):04x}" for c in text)


_SEND_STATES = {
    None: "not sent",
    "sent": "SENT",
    "not_sent": "not sent (refused once)",
    "asked": "NOT KNOWN whether it was sent",
}


def _draft_line(draft: dict[str, Any]) -> str:
    parts = [draft["draft_id"][:SHOWN_ID_CHARS], draft["mailbox_id"], draft["made_at"]]
    if draft.get("to") is None:
        parts.append("can no longer be shown")
    else:
        parts += [f"to {_visible(draft['to'])}", _quoted(_visible(draft["subject"] or ""))]
    parts.append(_SEND_STATES.get(draft.get("send_state"), "?"))
    return "  ".join(parts)


_TRIAGE_REASONS = {
    "low_confidence": "the agent was not sure",
    "foreign_category": "the agent named a category this space does not have",
    "sender_not_confirmed": "the mail provider could not confirm who sent it",
}


# How much of an application's id names it, as the gateway asks for it.
_ID_CHARS = 8


def _application_id(given: str) -> str:
    """The id of an application as the owner types it: the start of the id `af jobs`
    prints, long enough to be his and not another's."""
    if not re.fullmatch(r"[0-9a-fA-F-]+", given) or len(given) < _ID_CHARS:
        raise argparse.ArgumentTypeError(
            f"an application is named by at least the first {_ID_CHARS} characters of the"
            " id that `af jobs` prints at the start of its line"
        )
    return given


_JOB_STATUS = {
    "applied": "applied",
    "acknowledged": "application confirmed",
    "assessment": "ASSESSMENT",
    "interview": "INTERVIEW",
    "offer": "OFFER",
    "rejected": "rejected",
    "no_response": "no response",
}


_JOB_REPORT = {
    "written": "Written: job_applications.xlsx, in your reports folder.",
    "unchanged": "Nothing new: job_applications.xlsx in your reports folder is up to date.",
    "off": (
        "Not written: the job tracker is off. It is switched on with `enabled: true` in"
        " job_tracker.yaml, next to mailboxes.yaml."
    ),
    "no_folder": (
        "Not written: the worker has no folder it can write into. Set"
        " AF_REPORTS_DIR_HOST in .env to a folder of yours, then `make up`."
    ),
    "in_use": "Not written: job_applications.xlsx is open. Close it in Excel and ask again.",
    "unreadable": (
        "Not written: the job_applications.xlsx in your reports folder is not a report"
        " this system can read, and it was left as it is. Move it away and ask again."
    ),
}


def _job_status_lines(args: argparse.Namespace, answer: dict[str, Any]) -> list[str]:
    """What came of saying how one application stands."""
    outcome = answer["outcome"]
    if outcome == "not_found":
        return [f"No application of yours begins with {args.id}. `af jobs` lists them."]
    if outcome == "ambiguous":
        return [
            f"{answer['found']} of your applications begin with {args.id}. Type more of the id."
        ]
    if outcome != "ok":
        return [f"Not set: {outcome}."]
    company = _one_line(answer["company"]) or "(no company named)"
    role = _one_line(answer["role"]) or "(no role named)"
    if args.status == "auto":
        return [f"{company} | {role}: back to what its mail says."]
    said = _JOB_STATUS.get(args.status) or args.status
    return [
        f"{company} | {role}: {said}, because you said so. Mail cannot change it back,"
        " and `af jobs set {0} auto` undoes this.".format(args.id)
    ]


def _merge_lines(answer: dict[str, Any]) -> list[str]:
    """What is read as one job, or what was joined. Company and role are a model's words
    about mail somebody else wrote."""
    if answer["outcome"] == "off":
        return [
            "The job tracker is off, so nothing was looked at. It is switched on with"
            " `enabled: true` in job_tracker.yaml, next to mailboxes.yaml."
        ]
    if answer["outcome"] != "ok":
        return [f"Not joined: {answer['outcome']}."]
    groups = answer["groups"]
    if not groups:
        return ["Nothing to join: no two of your applications are read as the same job."]
    lines: list[str] = []
    for group in groups:
        company = _one_line(group["company"]) or "(no company named)"
        role = _one_line(group["role"]) or "(no role named)"
        short = str(group["kept"])[:_ID_CHARS]
        lines.append(f"{short}  {company}  |  {role}")
        if group["left_alone"]:
            lines.append(
                f"    LEFT ALONE: you set a status on more than one of these"
                f" {group['joined'] + 1}. Say which one stands with `af jobs set`,"
                " put the others back to auto, and ask again."
            )
        elif answer["applied"]:
            lines.append(
                f"    joined {group['joined']} other(s) into this one,"
                f" {group['messages']} message(s) moved"
            )
        else:
            lines.append(
                f"    would join {group['joined']} other(s) into this one,"
                f" {group['messages']} message(s) would move"
            )
    doing = "Joined" if answer["applied"] else "Would join"
    left = sum(1 for group in groups if group["left_alone"])
    done = len(groups) - left
    lines.append(f"{doing} {done} group(s)." + (f" {left} left alone." if left else ""))
    return lines


def _jobs_lines(answer: dict[str, Any]) -> list[str]:
    """The applications on record, for a person to read. Company, role, link and next
    step are a model's words about mail somebody else wrote."""
    lines: list[str] = []
    if not answer["enabled"]:
        lines.append(
            "The job tracker is off. It is switched on with `enabled: true` in"
            " job_tracker.yaml, next to mailboxes.yaml."
        )
    for job in answer["lines"]:
        status = _JOB_STATUS.get(job["status"]) or str(job["status"])
        if job.get("set_by_owner"):
            status += " (you said so)"
        check = "  CHECK THIS ONE" if job["needs_review"] else ""
        company = _one_line(job["company"]) or "(no company named)"
        role = _one_line(job["role"]) or "(no role named)"
        # The id is how he names this application to `af jobs set`. A gateway older
        # than this command sends none.
        short = str(job.get("id", ""))[:_ID_CHARS]
        lines.append(
            f"{short}  {company}  |  {role}  |  {status}{check}"
            if short
            else f"{company}  |  {role}  |  {status}{check}"
        )
        lines.append(
            f"    applied {job['applied_at'][:10]}, last news {job['last_at'][:10]},"
            f" {job['messages']} message(s)"
        )
        if job.get("news_since"):
            lines.append("    mail about it arrived after you set that status")
        if job["next_step"]:
            lines.append(f"    next: {_one_line(job['next_step'])}")
        if job["link"]:
            lines.append(f"    {_one_line(job['link'])}")
    answered = sum(1 for job in answer["lines"] if job["responded"])
    lines.append(f"{len(answer['lines'])} application(s), {answered} answered.")
    if answer["waiting"]:
        lines.append(f"{answer['waiting']} message(s) still to be read.")
    return lines


_ATTENTION = {
    "needs_authorising": "NEEDS AUTHORISING AGAIN: af mailbox auth {id}",
    "password_refused": "PASSWORD REFUSED: af mailbox check {id}",
    "not_authorised": "not authorised yet: af mailbox auth {id}",
    "no_password": "no password given to the worker",
    "never_synced": "never synced",
    "sync_stale": "NOT SYNCED FOR MORE THAN A DAY: af mailboxes",
}
_REPLIES = {
    "being_drafted": "a reply is being drafted",
    "recorded": "a reply was drafted (shadow mode, not in the mailbox): af mail triage",
    "in_mailbox": "a reply is in the drafts: af mail drafts",
    "not_drafted": "no reply could be drafted",
}
_CHANGES = {
    "apply_labels": "labelled",
    "mark_read": "marked as read",
    "archive": "taken out of the inbox",
}


def _one_line(text: str | None) -> str:
    return _visible(text or "").replace("\n", " ").replace("\t", " ")


# What each ending of an attempt means, in words the owner can act on.
_OUTCOMES = {
    "sent": "sent",
    "shadow": "recorded, not sent (shadow mode is on)",
    "not_configured": "nothing was sent: the channel is switched off in messaging.yaml",
    "day_limit_reached": "nothing was sent: as many messages went today as a day allows",
    "refused": "the provider refused it",
    "unreachable": "the provider could not be reached",
    "outcome_unknown": "a call never came back, so whether it arrived is not known."
    " It was not sent again",
}


def _brief_lines(answer: dict[str, Any]) -> list[str]:
    """What was said, or would have been. The text is counts, the system's own words and,
    if the owner's file asks for it, who wrote what needs him."""
    lines = [_one_line(part) for part in answer.get("text", "").split("\n")]
    outcome = _OUTCOMES.get(answer["outcome"], answer["outcome"])
    lines += [RULE, outcome if not answer.get("already") else f"{outcome} (said earlier)"]
    if answer.get("detail"):
        lines.append(f"    {_one_line(answer['detail'])}")
    if answer["outcome"] == "shadow" and not answer.get("already"):
        lines.append("Turn shadow off in messaging.yaml when what it says is what you want.")
    return lines


def _said_lines(answer: dict[str, Any]) -> list[str]:
    """What the channel of this space has done."""
    if not answer["configured"]:
        return [
            "No channel: this space has no messaging.yaml, or it is switched off.",
            "See docs/MESSAGING.md for what goes in it.",
        ]
    where = f"{answer['channel']}, {'shadow mode' if answer['shadow'] else 'sending'}"
    lines = [
        f"{where}. {answer['sent_today']} of {answer['day_limit']} messages sent in the last day."
    ]
    if not answer["lines"]:
        return [*lines, "Nothing said yet."]
    for said in answer["lines"]:
        outcome = _OUTCOMES.get(said["outcome"] or "", said["outcome"] or "not finished")
        tries = f", {said['attempts']} tries" if said["attempts"] > 1 else ""
        lines.append(f"{said['covers']}  {said['kind']}  {outcome}{tries}")
        if said.get("detail"):
            lines.append(f"    {_one_line(said['detail'])}")
        for part in said["text"].split("\n"):
            if part.strip():
                lines.append(f"    {_one_line(part)}")
    return lines


# Why a claim was not told, in words. A reason that is not here is printed as it is.
_WHY = {
    "not_plain": "not one plain sentence, or it held an address",
    "told_before": "told or dropped before",
    "too_few_sources": "fewer than three independent sources state it",
    "contradicted": "a source says otherwise",
    "not_checked": "the checker gave no answer",
    "no_solid_source": (
        "three state it, and none is an encyclopedia, a university, a museum, a public body"
        " or a major newspaper"
    ),
    "none_checked": "none of the claims could be checked",
    "no_proposal": "no claim was proposed",
    "day_limit": "as many were looked up today as a day allows",
    "agent_paused": "the search is paused",
    "search_cut_off": "the search was cut off",
    "search_not_searched": "the model answered without searching, twice",
    "search_nothing_read": "pages were found and none of them could be read",
    "search_fetch_rejected": "the provider refused to read pages: see that web fetch is on in its"
    " console",
    "llm_rejected": "the provider refused the search: see that web search is on in its console",
    "llm_spend_limit_reached": "the provider's spend limit is used up",
}


def _source_lines(source: dict[str, Any]) -> list[str]:
    lines = [f"    {_one_line(source['site'])}  {_one_line(source['url'])}"]
    return lines + [f'      "{_one_line(quote)}"' for quote in source["quotes"]]


def _told_lines(fact: dict[str, Any], *, quotes: bool) -> list[str]:
    """What was told, sentence by sentence, with who states each, and what was left out."""
    lines: list[str] = []
    for one in fact["statements"]:
        if one["why"] is None:
            lines.append(f"  {_one_line(one['text'])}")
            lines.append(f"    {_one_line(', '.join(one['stated_by']))}")
    for one in fact["statements"]:
        if one["why"] is not None:
            lines.append(f"  left out: {_one_line(one['text'])}")
            lines.append(f"    {_WHY.get(one['why'], one['why'])}")
            lines += _counted_lines(one)
    if quotes:
        for source in fact["sources"]:
            lines += _source_lines(source)
    return lines


def _counted_lines(one: dict[str, Any]) -> list[str]:
    stated, against = (one.get(name) or [] for name in ("stated_by", "against"))
    lines = [f"    state it: {_one_line(', '.join(stated)) or 'none was counted'}"]
    if against:
        lines.append(f"    say otherwise: {_one_line(', '.join(against))}")
    return lines


def _dropped_lines(one: dict[str, Any], *, quotes: bool) -> list[str]:
    """A claim that was not told, why, and what was found on the way."""
    lines = [f"  dropped: {_one_line(one['claim'])}", f"    {_WHY.get(one['why'], one['why'])}"]
    found = one.get("found") or []
    if found:
        lines.append(f"    found: {_one_line(', '.join(source['site'] for source in found))}")
        lines += _counted_lines(one)
    if quotes:
        for source in found:
            lines += _source_lines(source)
    return lines


def _fact_lines(answer: dict[str, Any], *, quotes: bool = False) -> list[str]:
    """The facts of this space, the latest first. The words of a page are printed under
    its address, with nothing in them a terminal would act on."""
    if not answer["configured"]:
        lines = [
            "Facts are switched off: this space has no facts.yaml, or it says so.",
            "See docs/FACTS.md for what goes in it.",
        ]
    else:
        mode = "shadow mode: made and checked, not sent" if answer["shadow"] else "sending"
        lines = [
            f"Every day at {', '.join(answer['at'])}, London time. {mode[0].upper()}{mode[1:]}."
        ]
    if not answer["lines"]:
        return [*lines, "None yet."]
    for fact in answer["lines"]:
        lines += [RULE, f"{fact['day']}  {_one_line(fact['topic'])}"]
        if fact["claim"]:
            lines += _told_lines(fact, quotes=quotes)
        elif fact["outcome"] is None:
            lines.append("  not finished: being made now, or it was cut off")
        else:
            lines.append(f"  nothing told: {_WHY.get(fact['reason'], fact['reason'])}")
        for one in fact["rejected"]:
            lines += _dropped_lines(one, quotes=quotes)
    return lines


# Why a feed gave nothing, in words. A reason that is not here is printed as it is.
_FEED_WHY = {
    "stale": "nothing new: its newest item is older than a day and a half",
    "empty": "it answers and lists nothing",
    "undated": "none of the items it lists has a date this reader knows",
    "labels": "its titles are names of sections and not headlines",
    "timed_out": "it did not answer in time",
    "unreachable": "it could not be reached",
    "moved_elsewhere": "it sends the reader to another site, which is not followed",
    "moved_too_often": "it sends the reader on too many times",
    "too_large": "it is larger than a feed is read",
    "not_xml": "what answers there is not a feed",
    "not_a_feed": "what answers there is not a feed",
    "entities": "it declares entities, which are not read",
    "encoding": "it is written in an encoding that is not read",
    "http_403": "the outlet refuses this reader (403)",
    "http_404": "there is no feed at that address any more (404)",
    "http_429": "the outlet says it is asked too often (429)",
}
_NEWS_WHY = {
    "no_news": "the feeds held nothing new that was not told before",
    "not_gathered": "the feeds could not be read",
}


def _feed_lines(feeds: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for feed in feeds:
        problem = feed["problem"]
        newest = f", newest {feed['newest'][:16].replace('T', ' ')}" if feed["newest"] else ""
        state = f"{feed['fresh']} new{newest}" if problem is None else "NOTHING"
        lines.append(f"  {_one_line(feed['outlet'])}  {_one_line(feed['section'])}  {state}")
        if problem is not None:
            listed = f", {feed['listed']} listed" if feed.get("listed") else ""
            lines.append(f"    {_FEED_WHY.get(problem, problem)}{newest}{listed}")
            lines.append(f"    {_one_line(feed['url'])}")
    return lines


def _feeds_read_lines(answer: dict[str, Any]) -> list[str]:
    """How each feed answers now. An address is the owner's own, from his file."""
    if not answer["configured"]:
        return [
            "No feeds: this space has no news.yaml, or it names no outlet.",
            "See docs/NEWS.md for what goes in it.",
        ]
    feeds = answer["feeds"]
    silent = sum(feed["problem"] is not None for feed in feeds)
    return [f"{len(feeds) - silent} of {len(feeds)} feeds answer with news.", *_feed_lines(feeds)]


def _story_lines(story: dict[str, Any], *, items: bool) -> list[str]:
    lines = [f"  [{_one_line(story['section'])}] {_one_line(story['headline'])}"]
    if story["summary"]:
        lines.append(f"    {_one_line(story['summary'])}")
    lines.append(f"    ({_one_line(', '.join(story['outlets']))})")
    if items:
        for item in story["items"]:
            lines.append(f"      {_one_line(item['outlet'])}: {_one_line(item['title'])}")
            if item["url"]:
                lines.append(f"        {_one_line(item['url'])}")
    return lines


def _news_lines(answer: dict[str, Any], *, items: bool = False) -> list[str]:
    """The news of this space, the latest first. A headline is an outlet's words, printed
    with nothing in it a terminal would act on."""
    if not answer["configured"]:
        lines = [
            "The news is switched off: this space has no news.yaml, or it says so.",
            "See docs/NEWS.md for what goes in it.",
        ]
    else:
        mode = "shadow mode: gathered and recorded, not sent" if answer["shadow"] else "sending"
        lines = [
            f"Every day at {', '.join(answer['at'])}, London time. {mode[0].upper()}{mode[1:]}."
        ]
    if not answer["lines"]:
        return [*lines, "None yet."]
    for brief in answer["lines"]:
        lines += [RULE, f"{brief['day']}"]
        if brief["outcome"] is None:
            lines.append("  not finished: being made now, or it was cut off")
            continue
        if brief["outcome"] == "nothing":
            lines.append(f"  nothing told: {_NEWS_WHY.get(brief['reason'], brief['reason'])}")
        for story in brief["stories"]:
            lines += _story_lines(story, items=items)
        if not brief["grouped"] and brief["stories"]:
            lines.append("  Not grouped: the grouper gave no answer, so every item stands alone.")
        silent = [feed for feed in brief["feeds"] if feed["problem"] is not None]
        if silent:
            lines.append(f"  {len(silent)} of {len(brief['feeds'])} feeds gave nothing:")
            lines += [f"  {line}" for line in _feed_lines(silent)]
    return lines


_MARKETS_WHY = {
    # Of a figure.
    "stale": "the last close there is of it is too old",
    "disagree": "it does not agree with what it is checked against",
    "unchecked": "what it is checked against could not be read, or is too far behind",
    "unconfirmed_jump": "it moved by more than a tenth and nothing official says so yet",
    "unconfirmed_repeat": "it is the close of the day before given again, and not checked yet",
    "too_few_days": "there are not two closes to compare",
    # Of a source.
    "no_key": "there is no key for it in .env",
    "not_readable": "what it answered is not what it gives",
    "empty": "it answered with no figure",
    "moved": "its file has changed and has to be looked at",
    "timed_out": "it took too long to answer",
    "unreachable": "it could not be reached",
    "moved_elsewhere": "it sends the reader to another site, which is not followed",
    "too_large": "its file is larger than what is read",
    "http_401": "it does not take the key (401)",
    "http_402": "the free plan has answered all it answers in a day (402)",
    "http_403": "it refuses this reader or its key (403)",
    "http_429": "it says it is asked too often (429)",
    # Of a morning.
    "not_read": "the sources could not be read",
    "no_figures": "no figure could be told",
    "markets_closed": "the markets were closed",
}


def _reading_lines(reading: Reading) -> list[str]:
    lines = [f"  Close of {reading.market_day.isoformat()}"]
    for figure in reading.figures:
        lines.append(f"  {market_line(line_of(figure), reading.market_day)}")
        lines.append(f"    {origin_of(figure)}")
        lines.append(f"    look it up: {PAGES[figure.instrument]}")
    if reading.left_out:
        lines.append("  Not told:")
        for one in reading.left_out:
            lines.append(f"    {NAMED[one.instrument].name}: {_MARKETS_WHY.get(one.why, one.why)}")
    silent = [state for state in reading.reads if state.problem is not None]
    if silent:
        lines.append(f"  {len(silent)} of {len(reading.reads)} documents could not be read:")
        for state in silent:
            why = _MARKETS_WHY.get(state.problem or "", state.problem)
            lines.append(f"    {PUBLISHERS[state.doc.source]}, {state.doc.value}: {why}")
    return lines


def _markets_lines(answer: dict[str, Any]) -> list[str]:
    """How the markets closed, the latest first, with what the owner needs to check a
    figure himself. Numbers, days and this system's own words."""
    if not answer["configured"]:
        lines = [
            "The markets are switched off: this space has no markets.yaml, or it says so.",
            "See docs/MARKETS.md for what goes in it.",
        ]
    else:
        mode = "Shadow mode: read and recorded, not sent" if answer["shadow"] else "Sending"
        lines = [f"From Tuesday to Saturday at {answer['at']}, London time. {mode}."]
    if not answer["lines"]:
        return [*lines, "None yet."]
    for brief in answer["lines"]:
        lines += [RULE, f"{brief['day']}"]
        if brief["outcome"] is None:
            lines.append("  not finished: being made now, or it was cut off")
            continue
        if brief["outcome"] == "nothing":
            why = _MARKETS_WHY.get(brief["reason"], brief["reason"])
            lines.append(f"  nothing told: {why}")
        if brief["reading"] is not None:
            lines += _reading_lines(Reading.model_validate(brief["reading"]))
    return [*lines, RULE, FRED_NOTICE]


# What an amount of money is printed in, wide enough for six decimal places.
_AMOUNT_WIDTH = 12
# The narrowest a label column gets, so a short answer looks like a long one.
_LABEL_WIDTH = 22
# A month as it is written to be read: the first seven characters of its first day.
_MONTH_CHARS = 7
_NOTHING_SPENT: dict[str, Any] = {"cost_usd": "0", "calls": 0}


def _agent_name(agent_id: str, space: str) -> str:
    """An agent without the space it belongs to, which the command already knows. An id
    is a name out of the owner's own configuration, and it is still printed like any
    other text that came over the wire: with nothing in it a terminal would act on."""
    suffix = f".{space}"
    return _one_line(agent_id[: -len(suffix)] if agent_id.endswith(suffix) else agent_id)


def _cost(amount: Mapping[str, Any]) -> Decimal:
    # By way of its text: the gateway sends an amount as a string so that no figure
    # passes through a float on the way.
    return Decimal(str(amount["cost_usd"]))


def _amount_line(label: str, amount: Mapping[str, Any], width: int, places: int) -> str:
    """One label and what it cost. The figure is never rounded, so a cheap model's real
    spending reads as a figure and not as nothing."""
    calls = amount["calls"]
    made = f"{calls} {'call' if calls == 1 else 'calls'}"
    money = written_amount(_cost(amount), places)
    return f"  {label:<{width}}{money:>{_AMOUNT_WIDTH}} USD  {made}"


def _spend_lines(answer: dict[str, Any]) -> list[str]:
    """What this space's agents cost: today, this month, by agent, and the periods
    asked for.

    Every amount of one answer is written to the same number of decimal places, the most
    any of them needs, and under one another, so that the bill is read by running an eye
    down one column."""
    space, today = _one_line(answer["space"]), answer["today"]
    this_month = today[:_MONTH_CHARS]
    of_today = next((day for day in answer["days"] if day["day"] == today), _NOTHING_SPENT)
    of_month = next(
        (month for month in answer["months"] if month["month"][:_MONTH_CHARS] == this_month),
        _NOTHING_SPENT,
    )
    sections: list[tuple[str | None, list[tuple[str, Mapping[str, Any]]]]] = [
        (None, [(f"today, {today}", of_today), (f"this month, {this_month}", of_month)]),
        ("By agent today:", [(_agent_name(a["agent"], space), a) for a in answer["agents_today"]]),
        (
            "By agent this month:",
            [(_agent_name(a["agent"], space), a) for a in answer["agents_this_month"]],
        ),
        ("Each day:", [(day["day"], day) for day in answer["days"]]),
        ("Each month:", [(month["month"][:_MONTH_CHARS], month) for month in answer["months"]]),
    ]
    every = [row for _, rows in sections for row in rows]
    width = max(_LABEL_WIDTH, *(len(label) + 2 for label, _ in every))
    places = places_needed(_cost(amount) for _, amount in every)
    lines = [f"{space}. A day begins and ends in {_one_line(answer['zone'])}."]
    for title, rows in sections:
        if rows and title:
            lines.append(title)
        lines += [_amount_line(label, amount, width, places) for label, amount in rows]
    if not answer["days"] and not answer["months"]:
        lines.append("Nothing spent in this space over the period asked for.")
    lines += [
        RULE,
        "What agents spent inside a run, as this system recorded it. `make llm-smoke` and"
        " the evaluations are run by hand, write no step, and are not counted here.",
        "A call the provider answered and this system never got to record is billed and"
        " is not here either: the provider's own console is the invoice.",
    ]
    return lines


def _digest_message(line: dict[str, Any]) -> list[str]:
    sender = _one_line(line.get("sender") or "(no longer in the copy)")
    lines = [
        f"  {line['priority']}  {line['mailbox_id']}  {sender}"
        f"  {_quoted(_one_line(line.get('subject')))}",
        f"     {line['category']}: {_one_line(line['summary'])}",
    ]
    if line.get("reason"):
        lines.append(f"     why it is here: {_TRIAGE_REASONS.get(line['reason'], line['reason'])}")
    if line.get("reply"):
        lines.append(f"     {_REPLIES.get(line['reply'], line['reply'])}")
    return lines


def _counts(counted: dict[str, int], words: dict[str, str] | None = None) -> str:
    return ", ".join(f"{(words or {}).get(name, name)} {n}" for name, n in counted.items())


def _digest_lines(digest: dict[str, Any]) -> list[str]:
    """A day of mail, for a person to read: what needs him first, the counts last."""
    lines = [f"Mail of {digest['space']}, {digest['since']} to {digest['until']}"]
    needing = [m for m in digest["mailboxes"] if m.get("attention")]
    if needing:
        lines += ["", "MAILBOXES THAT NEED YOU"]
        for m in needing:
            words = _ATTENTION.get(m["attention"]) or str(m["attention"])
            lines.append(f"  {m['mailbox_id']}: {words.format(id=m['mailbox_id'])}")
    full = [m for m in digest["mailboxes"] if m.get("day_limit_reached")]
    if full:
        # Said where it is seen first. Before, only the worker's log knew.
        lines += ["", "SORTING STOPPED FOR TODAY"]
        for m in full:
            lines.append(
                f"  {m['mailbox_id']}: as much mail was sorted in the last 24 hours as one day"
                f" allows. {m.get('unsorted', 0)} new message(s) wait unsorted, untouched in"
                " the inbox. Sorting goes on by itself as the day moves on."
            )
    if not any(m["sorting"] for m in digest["mailboxes"]):
        lines += ["", "No mailbox is sorted. Add `triage: true` for one in mailboxes.yaml."]
    for title, key in (
        ("WAITING FOR YOUR REPLY", "waiting_for_reply"),
        ("URGENT", "urgent"),
        ("FOR YOU TO LOOK AT", "for_the_owner"),
    ):
        if digest[key]:
            lines += ["", f"{title} ({len(digest[key])})"]
            lines += [text for line in digest[key] for text in _digest_message(line)]
    total = sum(digest["sorted_into"].values())
    lines += ["", f"SORTED: {total}" + (f"  ({_counts(digest['sorted_into'])})" if total else "")]
    if digest["done"]:
        lines.append(f"DONE IN THE MAILBOX: {_counts(digest['done'], _CHANGES)}")
    if digest["recorded"]:
        lines.append(
            f"SHADOW MODE, NOTHING CHANGED. WOULD BE: {_counts(digest['recorded'], _CHANGES)}"
        )
    if digest["not_sorted"]:
        lines.append(f"NOT SORTED: {_counts(digest['not_sorted'])}")
    if digest["being_sorted"]:
        lines.append(f"being sorted now: {digest['being_sorted']}")
    if digest["cut"]:
        lines.append("There was more mail than a digest names. `af mail triage` lists it.")
    return lines


def _shadow_lines(line: dict[str, Any]) -> list[str]:
    """One message and what was recorded for it in shadow mode."""
    sender = _one_line(line.get("sender") or "(no longer in the copy)")
    lines = [
        f"{line['mailbox_id']}  {line.get('received_at') or line['last_at']}  {sender}",
        f"    {_quoted(_one_line(line.get('subject')))}",
    ]
    if line["actions"]:
        labels = " ".join(_one_line(label) for label in line["labels"])
        words = [
            f"labelled {labels}".rstrip() if action == "apply_labels" else _CHANGES.get(action, "?")
            for action in line["actions"]
        ]
        lines.append(f"    would be: {', '.join(words)}")
    for text in line["drafts"]:
        if text is None:
            lines.append("    a reply was drafted (its text is no longer kept)")
            continue
        lines.append("    a reply was drafted:")
        lines += [f"      | {_visible(part)}" for part in text.split("\n")]
    return lines


def _reply_lines(line: dict[str, Any]) -> list[str]:
    """The reply that was drafted to a message, with its text, or why there is none.
    The text is a model's proposal, written after reading mail from somebody else."""
    state = line.get("draft_state")
    if state is None:
        return []
    if state == "asked":
        return ["    a reply is being drafted now"]
    if state != "drafted":
        return [f"    no reply was drafted ({line.get('draft_reason') or state})"]
    short = (line.get("draft_id") or "")[:SHOWN_ID_CHARS]
    where = (
        f"a reply is in the mailbox's drafts. To read and send it: af mail send {short}"
        if line.get("draft_in_mailbox")
        else "shadow mode: a reply was drafted and recorded, not put into the mailbox"
    )
    text = line.get("draft_text")
    if text is None:
        return [f"    {where}", "      (its text is no longer kept)"]
    return [f"    {where}", *(f"      | {_visible(part)}" for part in text.split("\n"))]


_RULE_WORDS = {"mark_read": "marked as read", "archive": "taken out of the inbox"}


def _rules_line(line: dict[str, Any], category: str) -> str:
    """What the space's rules did with a sorted message, or in shadow mode would have."""
    words = [
        f"labelled AF/{category}" if action == "apply_labels" else _RULE_WORDS.get(action, "?")
        for action in line.get("actions", [])
    ]
    did = ", ".join(words) or "nothing"
    if line.get("act_note") == "gone":
        did += " (then the message was gone from the mailbox)"
    if line.get("act_note") == "kept_in_sight":
        # Code's own decision, whatever the rules say for the category.
        did += " (it reads like a security notice: left unread in the inbox)"
    if line["applied"]:
        return f"done: {did}"
    return f"shadow mode, nothing changed. Would be: {did}"


def _triage_lines(line: dict[str, Any]) -> list[str]:
    """One message and what the agent said about it. Sender, subject and summary are
    text from the mail, shown with nothing in them a terminal would act on."""
    sender = _visible(line.get("sender") or "(no longer in the copy)").replace("\n", " ")
    subject = _visible(line.get("subject") or "").replace("\n", " ")
    head = f"{line['mailbox_id']}  {line.get('received_at') or line['asked_at']}  {sender}"
    verdict, state, reason = line.get("verdict"), line["state"], line.get("reason")
    if verdict is None:
        said = "being sorted now" if state == "asked" else f"NOT SORTED ({reason or state})"
        return [head, f"    {_quoted(subject)}", f"    {said}"]
    reply = "wants a reply" if verdict["needs_reply"] else "no reply needed"
    said = f"{verdict['category']}  priority {verdict['priority']}  {reply}"
    if state == "review":
        said = f"FOR YOU TO LOOK AT ({_TRIAGE_REASONS.get(reason or '', reason)}): {said}"
    summary = _visible(verdict["summary"]).replace("\n", " ")
    lines = [head, f"    {_quoted(subject)}", f"    {said}", f"    {summary}"]
    if line.get("applied") is not None:
        lines.append(f"    {_rules_line(line, verdict['category'])}")
    return lines + _reply_lines(line)


def _shown_lines(shown: dict[str, Any]) -> list[str]:
    """A draft as its recipient would get it."""
    return [
        f"draft {shown['draft_id'][:SHOWN_ID_CHARS]} in {shown['mailbox_id']}",
        f"from:     {_visible(shown['sender'])}",
        f"to:       {_visible(shown['to'])}",
        f"subject:  {_visible(shown['subject'])}",
        RULE,
        *_visible(shown["body"]).split("\n"),
        RULE,
    ]


_LOOK = "Look in the mailbox's sent mail."
_SEND_SENTENCES = {
    "sent": "sent",
    "not_configured": "NOT SENT: the worker cannot read the space's mailboxes file",
    "unknown_mailbox": "NOT SENT: the draft's mailbox is no longer in mailboxes.yaml",
    "not_kept": (
        "NOT SENT: this draft can no longer be shown in full. The message it answers has"
        " left the copy of the mailbox, or its text was deleted. Send it from your mail"
        " program."
    ),
    "shadow_mode": "NOT SENT: {mailbox} is in shadow mode, and nothing is sent from it",
    "sending_off": (
        "NOT SENT: sending is switched off for {mailbox}."
        " Add `sending: true` for it in mailboxes.yaml to switch it on."
    ),
    "not_supported": "NOT SENT: the mailbox's server has no safe way to do this",
    "not_as_shown": (
        "NOT SENT: what would be sent is no longer what you were shown. Look at it again."
    ),
    "draft_changed": (
        "NOT SENT: the mailbox no longer holds this draft as it was written{detail}."
        " It was changed, sent or thrown away there."
    ),
    "already_sent": "NOT SENT AGAIN: this draft was already sent",
    "earlier_unknown": (
        "NOT SENT: an earlier send of this draft was cut off, and it is not known whether"
        f" the message went out. {_LOOK} If it is not there, send the draft from your"
        " mail program."
    ),
    "not_sent": "NOT SENT: the provider refused it{detail}. Nothing went out.",
    "unknown": (
        "NOT KNOWN: the send was cut off, and it is not known whether the message went out."
        f" {_LOOK} This draft is not sent again from here."
    ),
    "no_access": (
        "NOT SENT: the mailbox cannot be reached with the access this system holds{detail}."
        " See `af mailboxes`."
    ),
    "no_answer": "NOT SENT: the provider did not answer{detail}. Try again later.",
    "not_ordered": (
        "NOT SENT: the worker found no order of yours for this draft. Ask again:"
        " an order stands for a few minutes and is used once."
    ),
}


_NOT_FILED = (
    "sent. The message went out, but the mailbox could not be tidied after it: the draft"
    " may still be among the drafts, and sent mail may lack the message. Do not send"
    " the draft again."
)


def _outcome_line(answer: dict[str, Any]) -> str:
    """How a send, or a look at a draft, ended."""
    outcome = answer.get("outcome")
    if outcome == "sent" and answer.get("filed") is False:
        return _NOT_FILED
    detail = f" ({answer['detail']})" if answer.get("detail") else ""
    sentence = _SEND_SENTENCES.get(str(outcome), f"NOT SENT: {outcome}")
    return sentence.format(mailbox=answer.get("mailbox_id") or "the mailbox", detail=detail)


def _status_lines(args: argparse.Namespace, answer: dict[str, Any]) -> list[str]:
    """Numbers and the code's own words for why a run ended. Nothing out of a message."""
    ended: dict[str, int] = answer["ended"]
    order = ("done", "failed", "escalated", "cancelled")
    names = [*(name for name in order if name in ended), *sorted(set(ended) - set(order))]
    lines = [
        f"{args.space}, the last {args.hours} hours",
        "runs ended: " + (", ".join(f"{ended[name]} {name}" for name in names) or "none"),
    ]
    if answer["reasons"]:
        why = ", ".join(f"{_visible(r['reason'])} {r['runs']}" for r in answer["reasons"])
        lines.append(f"  not done because: {why}")
    under_way = f"under way: {answer['under_way']}"
    if answer["oldest_under_way"]:
        under_way += f", the oldest since {answer['oldest_under_way']}"
    lines.append(under_way)
    waiting = answer["pending_approvals"]
    lines.append(
        f"waiting for you: {waiting} (af --space {args.space} approvals list)"
        if waiting
        else "waiting for you: nothing"
    )
    lines.append(
        f"model calls: {answer['llm_calls']}, tool calls: {answer['tool_calls']},"
        f" cost: {float(answer['cost_usd']):.2f} USD"
    )
    return lines


def _audit_lines(answer: dict[str, Any]) -> list[str]:
    ends = f"it ends at entry {answer['head_seq']}, hash {answer['head_hash']}"
    if answer["valid"]:
        return [
            f"The audit log is intact: {answer['entries']} entries, each follows the last.",
            ends,
        ]
    return [
        f"THE AUDIT LOG IS NOT INTACT at entry {answer['first_invalid_seq']}:"
        f" {_one_line(answer['reason'])}",
        f"{answer['entries']} entries before it are in order. The database says {ends}",
    ]


def _lines(args: argparse.Namespace, answer: Any) -> list[str]:
    """The gateway's answer, for a person to read."""
    if args.command == "mail" and args.action == "send":
        return [_outcome_line(answer)]
    if args.command == "jobs" and args.action == "export":
        return [_JOB_REPORT.get(answer["outcome"]) or f"Not written: {answer['outcome']}."]
    if args.command == "jobs" and args.action == "set":
        return _job_status_lines(args, answer)
    if args.command == "jobs" and args.action == "merge":
        return _merge_lines(answer)
    if args.command == "audit":
        return _audit_lines(answer)
    if args.command == "status":
        return _status_lines(args, answer)
    if args.command == "jobs":
        return _jobs_lines(answer)
    if args.command == "brain" and args.action == "add":
        return _kept_lines(args, answer)
    if args.command == "brain" and args.action == "forget":
        return _forgotten_lines(answer)
    if args.command == "brain":
        return _brain_lines(args, answer)
    if args.command == "digest":
        return _digest_lines(answer)
    if args.command == "brief" and args.action == "sent":
        return _said_lines(answer)
    if args.command == "brief":
        return _brief_lines(answer)
    if args.command == "facts" and args.action == "now":
        return [
            "Being made: proposed, looked up and checked. It takes a minute or two.",
            "Then: af facts",
        ]
    if args.command == "facts":
        return _fact_lines(answer, quotes=args.quotes)
    if args.command == "news" and args.action == "now":
        return [
            "Being made: the feeds are read and the stories chosen. It takes a minute or two.",
            "Then: af news",
        ]
    if args.command == "news" and args.action == "feeds":
        return _feeds_read_lines(answer)
    if args.command == "news":
        return _news_lines(answer, items=args.items)
    if args.command == "markets" and args.action == "now":
        return [
            "Being read: every source is asked and each figure checked. It takes a minute.",
            "Then: af markets",
        ]
    if args.command == "markets":
        return _markets_lines(answer)
    if args.command == "spend":
        return _spend_lines(answer)
    if args.command == "mail" and args.action == "shadow":
        return [text for line in answer["lines"] for text in _shadow_lines(line)] or [
            "nothing is on record as only recorded in shadow mode"
        ]
    if args.command == "mail" and args.action == "triage":
        lines = [text for line in answer["lines"] for text in _triage_lines(line)]
        return lines or [
            "nothing sorted yet. A mailbox is sorted once it has `triage: true` in"
            " mailboxes.yaml, a few minutes after new mail arrives."
        ]
    if args.command == "mail":
        return [_draft_line(draft) for draft in answer["drafts"]] or [
            "no drafts in the mailboxes of this space"
        ]
    if args.command == "mailbox" and args.action == "check":
        return _check_lines(args, answer)
    if args.command == "mailbox":
        return [f"{answer['mailbox_id']} is authorised"]
    if args.command == "mailboxes":
        return [_mailbox_line(mailbox) for mailbox in answer["mailboxes"]] or [
            "this space has no mailboxes"
        ]
    if args.command == "tasks" and args.action == "submit":
        return [f"task {answer['task_id']} accepted"]
    if args.command == "tasks":
        run = answer["run"]
        lines = [f"task {answer['task_id']}  {answer['status']}  {answer['agent_id']}"]
        if run is not None:
            lines.append(f"run  {run['run_id']}  {run['status']}")
            result = run["result"] or {}
            for key in ("reason", "output"):
                if result.get(key) is not None:
                    lines.append(f"{key}: {json.dumps(result[key], sort_keys=True)}")
        return lines
    if args.command == "approvals" and args.action == "list":
        return [line for approval in answer for line in _approval_lines(approval)] or [
            "nothing is waiting for you"
        ]
    if args.command == "approvals":
        delivered = "" if answer["delivered"] else "  (the run was no longer waiting)"
        return [f"{answer['approval']['status']}{delivered}"]
    if args.command == "runs":
        run = answer["run"]
        lines = [f"run {run['run_id']}  {run['status']}  {answer['agent_id']}"]
        lines += [
            f"{event['seq']:>6}  {event['occurred_at']}  {event['event_type']:<18}"
            f"  {json.dumps(event['payload'], sort_keys=True)}"
            for event in answer["events"]
        ]
        return lines
    paused = [*(["every agent"] if answer["space_paused"] else []), *answer["agents"]]
    return [f"paused in {answer['space']}: {', '.join(paused) if paused else 'nothing'}"]


def _refusal(response: httpx.Response) -> str:
    try:
        answer = response.json()
    except ValueError:
        answer = None
    detail = answer.get("detail") if isinstance(answer, dict) else None
    return f"{response.status_code}: {json.dumps(detail) if detail else response.reason_phrase}"


def _authorise(
    args: argparse.Namespace,
    http: httpx.Client,
    headers: dict[str, str],
    out: Printer,
    open_browser: Callable[[str], object],
    inside_wsl: Callable[[], bool],
) -> httpx.Response:
    """Authorise a Google mailbox: open the consent page, wait here for Google's answer and
    hand the code to the gateway. The token itself never passes through this machine."""
    listener = LoopbackListener()
    try:
        started = http.post(
            "/oauth/google/start",
            json={"mailbox_id": args.mailbox_id, "redirect_uri": listener.redirect_uri},
            headers=headers,
            timeout=AUTH_TIMEOUT_S,
        )
        if started.status_code >= 400:
            return started
        flow = started.json()
        out(f"Open this address in a browser on this machine to authorise {args.mailbox_id}:")
        out(flow["authorization_url"])
        if inside_wsl():
            out("This terminal runs inside Windows and cannot open a browser itself.")
            out("Paste the address into your browser in Windows. The answer comes back here.")
        elif not args.no_browser:
            open_browser(flow["authorization_url"])
        answer = listener.wait(args.wait)
    finally:
        listener.close()
    if answer is None:
        raise FailedError(f"no answer from the browser in {args.wait:.0f} seconds")
    if "error" in answer:
        raise FailedError(f"Google did not authorise it: {answer['error'][:80]}")
    if answer.get("state") != flow["state"] or "code" not in answer:
        # Not ours. The code in it is not sent anywhere.
        raise FailedError("the answer does not belong to this authorisation")
    return http.post(
        "/oauth/google/complete",
        json={"state": flow["state"], "code": answer["code"]},
        headers=headers,
        timeout=AUTH_TIMEOUT_S,
    )


def _send_draft(
    args: argparse.Namespace,
    http: httpx.Client,
    headers: dict[str, str],
    out: Printer,
    ask: Asker,
) -> httpx.Response | None:
    """Show one draft and send it if the owner says so. None if he left it.

    The send is asked for under the seal the draft was shown under. If the draft is not
    the same any more by the time the worker looks, nothing is sent."""
    if DRAFT_ID_START.fullmatch(args.draft_id) is None:
        raise CliError("a draft's ID is at least 8 characters of the ones `af mail drafts` shows")
    looked = http.get(f"/mail/drafts/{args.draft_id}", headers=headers, timeout=TIMEOUT_S)
    if looked.status_code >= 400:
        return looked
    shown = looked.json()
    if shown["outcome"] != "ok":
        raise FailedError(_outcome_line(shown))
    for line in _shown_lines(shown):
        out(line)
    # Said before the question, so that nobody is asked about a send that cannot happen.
    stopped = (
        "already_sent"
        if shown["send_state"] == "sent"
        else "earlier_unknown"
        if shown["send_state"] == "asked"
        else "shadow_mode"
        if shown["shadow"]
        else "sending_off"
        if not shown["sending"]
        else None
    )
    if stopped is not None:
        raise FailedError(_outcome_line(shown | {"outcome": stopped}))
    answer = ask(f"Type {SEND_WORD} to send this to {_visible(shown['to'])}: ")
    if answer.strip() != SEND_WORD:
        out("not sent: left as a draft")
        return None
    return http.post(
        f"/mail/drafts/{shown['draft_id']}/send",
        json={"seal": shown["seal"]},
        headers=headers,
        timeout=SEND_TIMEOUT_S,
    )


def _merge_applications(
    http: httpx.Client,
    headers: dict[str, str],
    out: Printer,
    ask: Asker,
) -> httpx.Response | None:
    """Show which applications are read as the same job and join them if the owner says
    so. None if he left them as they are.

    Asked in words and not with a flag: joining moves the mail of one application onto
    another, and no command puts it back."""
    looked = http.post("/jobs/merge?apply=false", headers=headers, timeout=TIMEOUT_S)
    if looked.status_code >= 400:
        return looked
    would = looked.json()
    if would["outcome"] != "ok":
        # Nothing was looked at, so there is nothing to ask about. The answer says why.
        return looked
    for line in _merge_lines(would):
        out(line)
    joinable = [group for group in would["groups"] if not group["left_alone"]]
    if not joinable:
        return None
    out(RULE)
    out("Joining moves the mail of the others onto the first one. No command undoes it.")
    answer = ask(f"Type {MERGE_WORD} to join these {len(joinable)} group(s): ")
    if answer.strip() != MERGE_WORD:
        out("not joined: left as they are")
        return None
    return http.post("/jobs/merge?apply=true", headers=headers, timeout=TIMEOUT_S)


_BRAIN_READ = {area.value for area in READ_BY_AGENTS}
_BRAIN_READ_TODAY = (
    "Read today by the agents of: "
    + ", ".join(area.value for area in Area if area in READ_BY_AGENTS)
    + ". What you keep for the other areas is not read yet."
)


def _brain_reach(areas: list[str]) -> str:
    """Whether a line for these areas reaches an agent today, said for the owner."""
    read = [area for area in areas if area in _BRAIN_READ]
    unread = [area for area in areas if area not in _BRAIN_READ]
    said = []
    if read:
        said.append(f"The agents of {', '.join(read)} are given it from their next run.")
    if unread:
        said.append(f"No agent reads {', '.join(unread)} yet.")
    return " ".join(said)


_BRAIN_PROBLEMS = {
    "empty": "it is empty",
    "too_long": f"it is longer than {MAX_TEXT_CHARS} characters",
    "several_lines": "it is more than one line",
    "hidden": "it holds a character that does not show",
    "link": "it holds a link. A line is your own words, with no address to follow",
    "key_or_number": (
        "it looks as if it holds a key, a card or an account number. Those are never kept here"
    ),
    "why_too_long": f"the reason is longer than {MAX_WHY_CHARS} characters",
    "no_area": "it names no area",
    "not_told_about_him": (
        "a line about you is kept only for "
        + ", ".join(area.value for area in Area if area in TOLD_ABOUT_HIM)
        + ". The agents of the other areas are told your name and nothing else of you"
    ),
}


def _brain_state_lines(args: argparse.Namespace, state: str) -> list[str]:
    """Why there is no brain to work with, and what puts that right."""
    if state == "off":
        return [
            "The brain is switched off for this space. It is switched on with"
            " `enabled: true` in brain.yaml, next to mailboxes.yaml."
        ]
    if state == "no_key":
        return [
            f"The worker has no key to seal with. Set AF_KEK_{args.space.upper()} in .env,"
            " then `make up`."
        ]
    return [
        "brain.yaml cannot be read. The worker's log names the field:"
        f" docker compose logs worker-{args.space}"
    ]


def _brain_entry_lines(entry: dict[str, Any]) -> list[str]:
    """One entry: your line, then what it is and what it is for."""
    text = entry.get("text")
    shown = "(it does not open with the keys this worker holds)" if text is None else text
    unread = "" if _BRAIN_READ.intersection(entry["areas"]) else "; no agent reads it yet"
    lines = [
        f"{entry['number']:>3}. {_visible(shown)}",
        f"     {entry['kind']}; for {', '.join(entry['areas'])};"
        f" kept {entry['kept_at'][:10]}{unread}",
    ]
    if entry.get("why"):
        lines.append(f"     why: {_visible(entry['why'])}")
    return lines


def _brain_lines(args: argparse.Namespace, answer: dict[str, Any]) -> list[str]:
    if answer["state"] != "on":
        return _brain_state_lines(args, answer["state"])
    entries = answer["entries"]
    if not entries:
        return [
            "Your brain is empty. Keep a line with, for example:",
            f'  af --space {args.space} brain add preference "..." --area mail_writing',
        ]
    count = "1 entry" if len(entries) == 1 else f"{len(entries)} entries"
    lines = [f"Your brain: {count}.", _BRAIN_READ_TODAY]
    for entry in entries:
        lines += _brain_entry_lines(entry)
    return lines


def _kept_lines(args: argparse.Namespace, answer: dict[str, Any]) -> list[str]:
    """What came of giving the brain one line."""
    outcome = answer["outcome"]
    if outcome == "kept":
        return [f"Kept as entry {answer['number']}. {_brain_reach(args.area)}"]
    if outcome == "refused":
        return ["Not kept:"] + [
            f"- {_BRAIN_PROBLEMS.get(problem) or problem}" for problem in answer["problems"]
        ]
    if outcome == "full":
        return [
            f"Not kept: {', '.join(answer['full'])} already holds {MAX_ACTIVE_PER_AREA}"
            " entries, which is as many as an area takes. Take one back first:"
            f" af --space {args.space} brain forget N"
        ]
    if outcome == "not_ordered":
        return ["Not kept: the worker found no order of yours for it. Ask again."]
    return ["Not kept.", *_brain_state_lines(args, outcome)]


def _forgotten_lines(answer: dict[str, Any]) -> list[str]:
    outcome = answer["outcome"]
    if outcome == "forgotten":
        return [
            "Taken back. It is in nothing from now on, and it is deleted for good 30 days from now."
        ]
    if outcome == "not_ordered":
        return ["Not taken back: the worker found no order of yours for it. Ask again."]
    return ["Not taken back: no entry stands under that number any more."]


def _forget_entry(
    args: argparse.Namespace,
    http: httpx.Client,
    headers: dict[str, str],
    out: Printer,
    ask: Asker,
) -> httpx.Response | None:
    """Show the entry that has this number and take it back if the owner says so. None
    if he left it.

    Asked in words and not with a flag: a number is easy to get wrong, and the one thing
    that tells which line it is, is the line."""
    if args.json:
        raise CliError("`brain forget` asks you in words, so it has no --json")
    looked = http.get("/brain", headers=headers, timeout=TIMEOUT_S)
    if looked.status_code >= 400:
        return looked
    brain = looked.json()
    if brain["state"] != "on":
        raise FailedError("\n".join(_brain_state_lines(args, brain["state"])))
    entry = next((one for one in brain["entries"] if one["number"] == args.number), None)
    if entry is None:
        raise FailedError(
            f"No entry has the number {args.number}. `af --space {args.space} brain` lists them."
        )
    for line in _brain_entry_lines(entry):
        out(line)
    out(RULE)
    out("Taken back, it is in nothing from then on and is deleted for good 30 days later.")
    answer = ask(f"Type {FORGET_WORD} to take it back: ")
    if answer.strip() != FORGET_WORD:
        out("not taken back: left as it is")
        return None
    return http.post(
        "/brain/forget", json={"entry_id": entry["id"]}, headers=headers, timeout=TIMEOUT_S
    )


def _inside_wsl(release: str | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """Whether this is Linux running inside Windows (WSL). It has no browser of its own:
    trying to open one only prints a failure. The address is copied into the browser of
    Windows instead, and the answer finds its way back here."""
    release = platform.uname().release if release is None else release
    environ = os.environ if environ is None else environ
    return "microsoft" in release.lower() or "WSL_DISTRO_NAME" in environ


def main(
    argv: Sequence[str] | None = None,
    *,
    client: httpx.Client | None = None,
    out: Printer = print,
    err: Printer = lambda line: print(line, file=sys.stderr),
    open_browser: Callable[[str], object] = webbrowser.open,
    inside_wsl: Callable[[], bool] = _inside_wsl,
    ask: Asker = input,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.space is None:
            raise CliError("say which space: --space personal or --space synaption")
        headers = {"Authorization": f"Bearer {_token(args.space)}"}
        with client or httpx.Client(base_url=args.url, timeout=TIMEOUT_S) as http:
            if args.command == "mailbox" and args.action == "auth":
                response = _authorise(args, http, headers, out, open_browser, inside_wsl)
            elif args.command == "mail" and args.action == "send":
                answered = _send_draft(args, http, headers, out, ask)
                if answered is None:
                    return 0
                response = answered
            elif args.command == "jobs" and args.action == "merge" and not args.json:
                answered = _merge_applications(http, headers, out, ask)
                if answered is None:
                    return 0
                response = answered
            elif args.command == "brain" and args.action == "forget":
                answered = _forget_entry(args, http, headers, out, ask)
                if answered is None:
                    return 0
                response = answered
            else:
                method, path, body = _request(args)
                wait = CHECK_TIMEOUT_S if args.command == "mailbox" else TIMEOUT_S
                response = http.request(method, path, json=body, headers=headers, timeout=wait)
    except CliError as error:
        err(str(error))
        return 2
    except FailedError as error:
        err(str(error))
        return 1
    except httpx.HTTPError as error:
        err(f"the gateway could not be reached: {type(error).__name__}")
        return 1
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if response.status_code >= 400:
        err(_refusal(response))
        return 1
    for line in (
        [json.dumps(answer, indent=2, sort_keys=True)] if args.json else _lines(args, answer)
    ):
        out(line)
    if args.command == "mail" and args.action == "send":
        # The gateway answered, and the answer may be that nothing was sent.
        return 0 if isinstance(answer, dict) and answer.get("outcome") == "sent" else 1
    if args.command == "audit":
        # The gateway answered, and the answer may be that the log is not intact.
        return 0 if isinstance(answer, dict) and answer.get("valid") is True else 1
    if args.command == "jobs" and args.action == "export":
        # The gateway answered, and the answer may be that no file was written.
        written = isinstance(answer, dict) and answer.get("outcome") in ("written", "unchanged")
        return 0 if written else 1
    if args.command == "jobs" and args.action == "merge":
        # The gateway answered, and the answer may be that the tracker is off.
        return 0 if isinstance(answer, dict) and answer.get("outcome") == "ok" else 1
    if args.command == "brain" and args.action in ("add", "forget"):
        # The gateway answered, and the answer may be that nothing was changed.
        changed = isinstance(answer, dict) and answer.get("outcome") in ("kept", "forgotten")
        return 0 if changed else 1
    if args.command == "mailbox" and args.action == "check":
        # The gateway answered, and the answer may be that the server said no.
        usable = isinstance(answer, dict) and (answer.get("outcome"), answer.get("sent"))
        return 0 if usable in (("ok", "marked"), ("ok", "named")) else 1
    return 0


def run() -> None:
    sys.exit(main())


if __name__ == "__main__":
    run()
