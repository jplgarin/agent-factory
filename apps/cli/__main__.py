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
"""

import argparse
import json
import os
import platform
import sys
import uuid
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx

from apps.cli.loopback import LoopbackListener
from core.domain.space import Space

DEFAULT_URL = "http://127.0.0.1:8000"
TIMEOUT_S = 30.0
# The gateway waits for the space's worker, which talks to Google.
AUTH_TIMEOUT_S = 60.0
# The gateway waits for the space's worker, which logs in to a mail server.
CHECK_TIMEOUT_S = 90.0
ICLOUD = "icloud"
Printer = Callable[[str], None]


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

    mailbox = commands.add_parser("mailbox", help="authorise a mailbox, or check its password")
    actions = mailbox.add_subparsers(dest="action", required=True)
    auth = actions.add_parser("auth", help="authorise a Google mailbox in the browser")
    auth.add_argument("mailbox_id", help="for example personal_gmail")
    auth.add_argument("--no-browser", action="store_true", help="only print the address")
    auth.add_argument("--wait", type=float, default=300.0, help="seconds to wait for your consent")
    check = actions.add_parser("check", help="log in to an iCloud mailbox once")
    check.add_argument("mailbox_id", help="for example personal_icloud")
    commands.add_parser("mailboxes", help="how each mailbox of the space is doing")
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
    if args.command in ("pause", "resume"):
        if args.agent:
            return "POST", f"/agents/{_agent_id(args.agent, space)}/{args.command}", None
        return "POST", f"/{args.command}", None
    if args.command == "mailboxes":
        return "GET", "/mailboxes", None
    if args.command == "mailbox":
        return "POST", f"/mailboxes/{args.mailbox_id}/check", None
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
    if mailbox["last_run_at"] is None:
        return "  ".join([*parts, "not synced yet"])
    parts.append(f"{mailbox['messages']} messages")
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


def _lines(args: argparse.Namespace, answer: Any) -> list[str]:
    """The gateway's answer, for a person to read."""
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
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.space is None:
            raise CliError("say which space: --space personal or --space synaption")
        headers = {"Authorization": f"Bearer {_token(args.space)}"}
        with client or httpx.Client(base_url=args.url, timeout=TIMEOUT_S) as http:
            if args.command == "mailbox" and args.action == "auth":
                response = _authorise(args, http, headers, out, open_browser, inside_wsl)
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
    if args.command == "mailbox" and args.action == "check":
        # The gateway answered, and the answer may be that the server said no.
        usable = isinstance(answer, dict) and (answer.get("outcome"), answer.get("sent"))
        return 0 if usable in (("ok", "marked"), ("ok", "named")) else 1
    return 0


def run() -> None:
    sys.exit(main())


if __name__ == "__main__":
    run()
