"""`af`: the owner's command line for the gateway (SPEC 4.6).

It is a thin client. Everything it does is one request to the gateway with the bearer token
of a space, so it can do nothing the gateway would not let that token do.

    export AF_GATEWAY_URL=https://<machine>.<tailnet>.ts.net
    export AF_GATEWAY_TOKEN_PERSONAL=...
    af --space personal approvals list
    af --space personal approvals approve <approval id>
"""

import argparse
import json
import os
import sys
import uuid
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from core.domain.space import Space

DEFAULT_URL = "http://127.0.0.1:8000"
TIMEOUT_S = 30.0
Printer = Callable[[str], None]


class CliError(Exception):
    pass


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
    return "GET", "/pauses", None


def _approval_lines(approval: dict[str, Any]) -> list[str]:
    payload = approval["payload"]
    return [
        f"{approval['approval_id']}  {approval['status']}  {approval['tool']}"
        f"  by {payload.get('agent_id', '?')}  expires {approval['expires_at']}",
        f"    arguments: {json.dumps(payload.get('arguments', {}), sort_keys=True)}",
    ]


def _lines(args: argparse.Namespace, answer: Any) -> list[str]:
    """The gateway's answer, for a person to read."""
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


def main(
    argv: Sequence[str] | None = None,
    *,
    client: httpx.Client | None = None,
    out: Printer = print,
    err: Printer = lambda line: print(line, file=sys.stderr),
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.space is None:
            raise CliError("say which space: --space personal or --space synaption")
        method, path, body = _request(args)
        headers = {"Authorization": f"Bearer {_token(args.space)}"}
        with client or httpx.Client(base_url=args.url, timeout=TIMEOUT_S) as http:
            response = http.request(method, path, json=body, headers=headers)
    except CliError as error:
        err(str(error))
        return 2
    except httpx.HTTPError as error:
        err(f"the gateway could not be reached: {type(error).__name__}")
        return 1
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if response.status_code >= 400:
        detail = answer.get("detail") if isinstance(answer, dict) else None
        err(f"{response.status_code}: {json.dumps(detail) if detail else response.reason_phrase}")
        return 1
    for line in (
        [json.dumps(answer, indent=2, sort_keys=True)] if args.json else _lines(args, answer)
    ):
        out(line)
    return 0


def run() -> None:
    sys.exit(main())


if __name__ == "__main__":
    run()
