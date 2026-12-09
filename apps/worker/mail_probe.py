"""A check the owner runs inside a space's worker container: read the newest messages of a
mailbox through the mail tools, and say in numbers how it went.

    docker compose exec worker-personal python -m apps.worker.mail_probe personal_gmail

It calls the tools the way a run does, through the worker's own MCP server and with the
access the worker holds. No agent is involved, so no policy is asked: this is the owner,
inside the container that holds the access anyway.

It prints nothing out of a message. No sender, no subject, no text, no file name: only how
many messages were found and, for each, where its text came from and how long it is. What a
tool says when it cannot do its work is a fixed sentence, and is printed as it is.

With `--change` it tries the three tools that change a message instead, on one message
that the owner sent to the mailbox for this purpose:

    docker compose exec worker-personal python -m apps.worker.mail_probe personal_gmail --change

It takes the newest message of the inbox whose subject is exactly `agent-factory check`,
gives it the label `AF/check`, marks it as read and archives it. No other message is
touched, and there is no way to name another one. While the mailbox is in shadow mode the
tools only record, and the check says so.
"""

import argparse
import asyncio
import json
import sys
import uuid
from contextlib import AsyncExitStack
from typing import Any

import httpx

from apps.shared.logging import configure_logging
from apps.shared.settings import WorkerSettings
from apps.worker.assembly import (
    GOOGLE_TIMEOUT_S,
    build_engine,
    build_mail_parts,
    build_tool_servers,
    open_tools,
)
from core.domain.space import Space
from core.domain.tool import ToolDefinition
from core.runtime.ports import ToolExecutor, ToolOutput
from core.runtime.state import CallTool
from integrations.mail.tools import (
    APPLY_LABELS_TOOL,
    ARCHIVE_TOOL,
    GET_MESSAGE_TOOL,
    LIST_LABELS_TOOL,
    MARK_READ_TOOL,
    MAX_SEARCH_RESULTS,
    MAX_TEXT_CHARS,
    SEARCH_TOOL,
)

DEFAULT_COUNT = 10
# What the owner writes as the subject of the message to try the changes on, and the label
# it is given. Neither can be chosen: the check changes this one kind of message, this way.
CHECK_SUBJECT = "agent-factory check"
CHECK_LABEL = "AF/check"
NOTHING_TO_TRY = (
    f'no message with the subject "{CHECK_SUBJECT}" in the inbox of the mailbox\'s copy',
    "send one to this mailbox, wait for the next sync and run this again",
)
IN_SHADOW_MODE = (
    "nothing was changed: the mailbox is in shadow mode",
    "to try it for real, set `shadow: false` for this mailbox in mailboxes.yaml,"
    " run this again and set it back",
)
CHANGED = f"look at the mailbox: the message is read, out of the inbox and under {CHECK_LABEL}"


class _Caller:
    """Calls tools one after the other, each as the next step of one made-up run."""

    def __init__(self, tools: ToolExecutor, space: Space) -> None:
        self._tools = tools
        self._space = space
        self._run_id = uuid.uuid4()
        self._step = 0

    async def call(self, tool: ToolDefinition, **arguments: Any) -> ToolOutput:
        self._step += 1
        return await self._tools.execute(
            CallTool(
                space=self._space,
                run_id=self._run_id,
                step_no=self._step,
                call_id=f"probe-{self._step}",
                tool=tool.name,
                arguments=arguments,
                idempotency_key=f"{self._run_id}:{self._step}:{tool.name}",
                timeout_s=tool.timeout_s,
            )
        )


def _line(number: int, read: dict[str, Any]) -> str:
    parts = [
        f"{number:>3}",
        f"text from {read['text_from']:<5}",
        f"{len(read['text']):>6} characters{' (cut)' if read['text_cut'] else ''}",
        f"{len(read['attachments']) + int(read.get('attachments_more', 0))} files",
    ]
    if "note" in read:
        parts.append("only its beginning was read")
    return "  ".join(parts)


async def probe(
    tools: ToolExecutor, space: Space, mailbox_id: str, count: int
) -> tuple[list[str], bool]:
    """Search the mailbox's copy, read what was found and list the labels. Returns what to
    print, and whether every call did its work."""
    caller = _Caller(tools, space)
    found = await caller.call(SEARCH_TOOL, mailbox_id=mailbox_id, limit=count)
    if found.is_error:
        return [f"mail.search: {found.text}"], False
    listing = json.loads(found.text)
    messages = listing["messages"]
    more = ", and the copy holds more" if listing["more"] else ""
    lines = [f"mail.search: {len(messages)} messages, the newest first{more}"]
    unread = 0
    for number, message in enumerate(messages, start=1):
        read = await caller.call(
            GET_MESSAGE_TOOL,
            mailbox_id=mailbox_id,
            message_id=message["id"],
            max_chars=MAX_TEXT_CHARS,
        )
        if read.is_error:
            unread += 1
            lines.append(f"{number:>3}  NOT READ: {read.text}")
        else:
            lines.append(_line(number, json.loads(read.text)))
    lines.append(f"mail.get_message: {len(messages) - unread} of {len(messages)} read")
    labels = await caller.call(LIST_LABELS_TOOL, mailbox_id=mailbox_id)
    if labels.is_error:
        lines.append(f"mail.list_labels: {labels.text}")
    else:
        lines.append(f"mail.list_labels: {len(json.loads(labels.text)['labels'])} labels")
    return lines, unread == 0 and not labels.is_error


async def change(tools: ToolExecutor, space: Space, mailbox_id: str) -> tuple[list[str], bool]:
    """Label, mark as read and archive the one message the owner sent for this. Returns
    what to print, and whether every call did its work."""
    caller = _Caller(tools, space)
    found = await caller.call(
        SEARCH_TOOL,
        mailbox_id=mailbox_id,
        text=CHECK_SUBJECT,
        folder="inbox",
        limit=MAX_SEARCH_RESULTS,
    )
    if found.is_error:
        return [f"mail.search: {found.text}"], False
    # The whole subject and nothing else, so that a reply to it or a message that only
    # speaks of it is not taken. The newest comes first.
    sent_for_this = [
        message["id"]
        for message in json.loads(found.text)["messages"]
        if message["subject"].strip().casefold() == CHECK_SUBJECT
    ]
    if not sent_for_this:
        return list(NOTHING_TO_TRY), False
    target = sent_for_this[0]
    lines: list[str] = []
    refused, applied = 0, 0
    # In this order: where a mailbox has folders, a message is archived into the folder
    # of its label, and is out of reach once it has left the inbox.
    for tool, more in (
        (APPLY_LABELS_TOOL, {"labels": [CHECK_LABEL]}),
        (MARK_READ_TOOL, {}),
        (ARCHIVE_TOOL, {}),
    ):
        answer = await caller.call(tool, mailbox_id=mailbox_id, message_id=target, **more)
        if answer.is_error:
            refused += 1
            lines.append(f"{tool.name}: {answer.text}")
            continue
        said = json.loads(answer.text)
        applied += bool(said["applied"])
        where = f", filed under {said['filed_under']}" if "filed_under" in said else ""
        lines.append(f"{tool.name}: {'applied' if said['applied'] else 'recorded only'}{where}")
    if refused == 0:
        lines.extend([CHANGED] if applied else IN_SHADOW_MODE)
    return lines, refused == 0


async def run(
    settings: WorkerSettings, mailbox_id: str, count: int, *, changing: bool = False
) -> tuple[list[str], bool]:
    """Build the worker's mail tools from its settings, as the worker does, and probe."""
    engine = build_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=GOOGLE_TIMEOUT_S) as http, AsyncExitStack() as servers:
            parts = build_mail_parts(settings, engine, http)
            tools = await open_tools(
                servers, settings.space, build_tool_servers(settings, engine, parts)
            )
            if changing:
                return await change(tools, settings.space, mailbox_id)
            return await probe(tools, settings.space, mailbox_id, count)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apps.worker.mail_probe",
        description="Read the newest messages of a mailbox through the mail tools.",
    )
    parser.add_argument("mailbox_id")
    parser.add_argument(
        "--count",
        type=int,
        default=DEFAULT_COUNT,
        choices=range(1, MAX_SEARCH_RESULTS + 1),
        metavar=f"1-{MAX_SEARCH_RESULTS}",
        help="how many messages to read (default: %(default)s)",
    )
    parser.add_argument(
        "--change",
        action="store_true",
        help=(
            f'label, mark as read and archive the newest message with the subject "{CHECK_SUBJECT}"'
            " instead; in shadow mode this only records"
        ),
    )
    args = parser.parse_args(argv)
    settings = WorkerSettings()  # pyright: ignore[reportCallIssue]
    # Why a tool could not do its work is in what is printed. Only what nobody foresaw
    # is worth a log line here.
    configure_logging("ERROR", service="mail-probe", space=settings.space.value)
    lines, went_well = asyncio.run(run(settings, args.mailbox_id, args.count, changing=args.change))
    print("\n".join(lines))
    return 0 if went_well else 1


if __name__ == "__main__":  # pragma: no cover - the module run as a command
    sys.exit(main())
