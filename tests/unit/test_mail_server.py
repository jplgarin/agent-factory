"""The mail tools as an MCP server inside the worker (ADR 0003, amendment of 2026-12-08):
what the server lists is what this repository defines, a call arrives as the tool's input
model, and a tool that fails still gives an answer. The work behind the tools is a
stand-in here. What they really do is tested with a database (tests/db/workflows)."""

import asyncio
from datetime import UTC, datetime
from typing import Any, cast

import pytest
import structlog
from mcp import Client, MCPError, types

from core.domain.space import Space
from core.domain.tool import LimitMatch, ToolArgumentsError, ToolRisk
from core.runtime.ports import ToolUnavailableError
from core.runtime.state import CallTool
from integrations.mail.server import (
    FAILED,
    NO_SUCH_TOOL,
    SERVER_NAME,
    Route,
    ToolAnswer,
    build_server,
    mail_routes,
    mail_server,
)
from integrations.mail.tools import (
    APPLY_LABELS_TOOL,
    ARCHIVE_TOOL,
    CREATE_DRAFT_TOOL,
    GET_MESSAGE_TOOL,
    LABEL_LIMIT,
    LIST_LABELS_TOOL,
    MAIL_TOOLS,
    MAILBOX_LIMIT,
    MARK_READ_TOOL,
    READ_TOOLS,
    SEARCH_TOOL,
    WRITE_TOOLS,
    ApplyLabelsInput,
    ArchiveInput,
    CreateDraftInput,
    GetMessageInput,
    ListLabelsInput,
    MarkReadInput,
    SearchInput,
)
from integrations.mcp_client.client import McpStartupError, McpToolExecutor, McpToolServer
from tests.unit.runtime_fakes import RUN_ID

PRIVATE = "a private subject line out of a mailbox"


class Work:
    """Stands in for what does the tools' work. Records what it was asked."""

    def __init__(self) -> None:
        self.asked: list[Any] = []
        self.started = asyncio.Event()
        self.gate: asyncio.Event | None = None
        self.fails = False

    async def search(self, wanted: SearchInput) -> ToolAnswer:
        self.asked.append(wanted)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fails:
            raise RuntimeError(PRIVATE)
        return ToolAnswer(f'{{"found":"{wanted.text}"}}')

    async def get_message(self, wanted: GetMessageInput) -> ToolAnswer:
        self.asked.append(wanted)
        return ToolAnswer("the mailbox is not connected", is_error=True)

    async def list_labels(self, wanted: ListLabelsInput) -> ToolAnswer:
        self.asked.append(wanted)
        return ToolAnswer("{}")

    async def mark_read(self, wanted: MarkReadInput) -> ToolAnswer:
        self.asked.append(wanted)
        return ToolAnswer('{"did":"mark_read"}')

    async def apply_labels(self, wanted: ApplyLabelsInput) -> ToolAnswer:
        self.asked.append(wanted)
        return ToolAnswer('{"did":"apply_labels"}')

    async def archive(self, wanted: ArchiveInput) -> ToolAnswer:
        self.asked.append(wanted)
        return ToolAnswer('{"did":"archive"}')

    async def create_draft(self, wanted: CreateDraftInput) -> ToolAnswer:
        self.asked.append(wanted)
        return ToolAnswer('{"did":"create_draft"}')


def serving(work: Work) -> McpToolServer:
    return McpToolServer.in_process(Space.PERSONAL, SERVER_NAME, MAIL_TOOLS, mail_server(work))


def command(tool: str, **arguments: Any) -> CallTool:
    return CallTool(
        space=Space.PERSONAL,
        run_id=RUN_ID,
        step_no=1,
        call_id="c1",
        tool=tool,
        arguments={"mailbox_id": "personal_gmail", **arguments},
        idempotency_key=f"{RUN_ID}:1:{tool}",
        timeout_s=5,
    )


# What the tools are


def test_three_mail_tools_read() -> None:
    assert [tool.name for tool in READ_TOOLS] == [
        "mail.search",
        "mail.get_message",
        "mail.list_labels",
    ]
    for tool in READ_TOOLS:
        assert tool.risk is ToolRisk.READ
        assert tool.external_effect is False
        assert tool.idempotent is True
        # What comes out of a mailbox was written by other people.
        assert tool.returns_untrusted is True
        # Which mailbox an agent may name is for the policy engine to decide.
        assert tool.argument_limits == (MAILBOX_LIMIT,)


def test_four_mail_tools_change_a_mailbox_and_none_sends_or_deletes() -> None:
    assert [tool.name for tool in WRITE_TOOLS] == [
        "mail.mark_read",
        "mail.apply_labels",
        "mail.archive",
        "mail.create_draft",
    ]
    assert (*READ_TOOLS, *WRITE_TOOLS) == MAIL_TOOLS
    for tool in WRITE_TOOLS:
        # A change the owner can undo: no approval is asked for it.
        assert tool.risk is ToolRisk.WRITE
        # Nothing leaves the mailbox, so a run that has read mail may still do it.
        assert tool.external_effect is False
        assert tool.returns_untrusted is False
        # Doing one twice leaves the mailbox as doing it once.
        assert tool.idempotent is True
        assert tool.argument_limits[0] == MAILBOX_LIMIT
        assert "shadow mode" in tool.description
    # Only labelling takes labels, and which ones is for the policy engine too.
    assert [tool.argument_limits[1:] for tool in WRITE_TOOLS] == [(), (LABEL_LIMIT,), (), ()]
    assert (LABEL_LIMIT.argument, LABEL_LIMIT.permission, LABEL_LIMIT.match) == (
        "labels",
        "label_prefixes",
        LimitMatch.PREFIX,
    )
    names = {tool.name for tool in MAIL_TOOLS}
    assert not {"mail.send_draft", "mail.delete", "mail.trash", "mail.send"} & names


@pytest.mark.parametrize(
    "labels",
    [
        [],
        ["finance"],
        ["AF/"],
        ["AF/Finance"],
        ["AF/fin ance"],
        ["AF/finance/2026"],
        ["af/finance"],
        ["xAF/finance"],
        ["TRASH/AF/finance"],
        [" AF/finance"],
        ["AF/finance\n"],
        ["AF/finance "],
        ["INBOX"],
        ["AF/finance", "TRASH"],
        ["AF/finance", "AF/finance"],
        [f"AF/l{n}" for n in range(11)],
        ["AF/" + "x" * 41],
        "AF/finance",
    ],
)
def test_the_tools_take_no_label_that_is_not_this_systems_own(labels: Any) -> None:
    arguments = {"mailbox_id": "personal_gmail", "message_id": "m1", "labels": labels}
    with pytest.raises(ToolArgumentsError):
        APPLY_LABELS_TOOL.validate_arguments(arguments)


def test_a_draft_is_a_message_to_answer_and_a_text_and_nothing_else() -> None:
    """Who a reply goes to and what it is called are not the model's to say, so the tool
    has no argument for either."""
    assert set(CreateDraftInput.model_fields) == {"mailbox_id", "message_id", "body"}
    assert "Nothing is sent" in CREATE_DRAFT_TOOL.description
    text = "Dear Sam,\n\n\tFriday works for me.\r\nSee you at one."
    arguments = CREATE_DRAFT_TOOL.validate_arguments(
        {"mailbox_id": "personal_gmail", "message_id": "m1", "body": text}
    )
    assert arguments == {"mailbox_id": "personal_gmail", "message_id": "m1", "body": text}
    longest = {"mailbox_id": "personal_gmail", "message_id": "m" * 200, "body": "x" * 10_000}
    assert CREATE_DRAFT_TOOL.validate_arguments(longest) == longest


@pytest.mark.parametrize(
    "more",
    [
        {},
        {"body": ""},
        {"body": " \n\t "},
        {"body": "x" * 10_001},
        {"body": 7},
        {"body": ["Friday works for me."]},
        # Not text.
        {"body": "Friday\x00works"},
        {"body": "Friday\x1b[2Jworks"},
        {"body": "Friday\x08works"},
        {"body": "Friday\x7fworks"},
        # Everything else a message has is decided by code.
        {"body": "Fine.", "to": "eve@example.net"},
        {"body": "Fine.", "cc": "eve@example.net"},
        {"body": "Fine.", "bcc": ["eve@example.net"]},
        {"body": "Fine.", "subject": "Another subject"},
        {"body": "Fine.", "reply_to": "eve@example.net"},
        {"body": "Fine.", "thread_id": "thread9"},
        {"body": "Fine.", "attachments": ["/etc/passwd"]},
        {"body": "Fine.", "send": True},
        {"body": "Fine.", "labels": ["AF/x"]},
    ],
)
def test_a_draft_takes_a_text_and_no_recipient_subject_or_file(more: dict[str, Any]) -> None:
    arguments = {"mailbox_id": "personal_gmail", "message_id": "m1", **more}
    with pytest.raises(ToolArgumentsError):
        CREATE_DRAFT_TOOL.validate_arguments(arguments)
    for missing in ("mailbox_id", "message_id"):
        without = {"mailbox_id": "personal_gmail", "message_id": "m1", "body": "Fine."}
        del without[missing]
        with pytest.raises(ToolArgumentsError):
            CREATE_DRAFT_TOOL.validate_arguments(without)


def test_labels_travel_as_a_list() -> None:
    arguments = APPLY_LABELS_TOOL.validate_arguments(
        {"mailbox_id": "personal_gmail", "message_id": "m1", "labels": ["AF/travel", "AF/a_1"]}
    )
    assert arguments["labels"] == ["AF/travel", "AF/a_1"]
    for tool in (MARK_READ_TOOL, ARCHIVE_TOOL):
        with pytest.raises(ToolArgumentsError):
            tool.validate_arguments(
                {"mailbox_id": "personal_gmail", "message_id": "m1", "labels": ["AF/x"]}
            )
    assert (MAILBOX_LIMIT.argument, MAILBOX_LIMIT.permission) == ("mailbox_id", "mailboxes")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (SEARCH_TOOL, {}),
        (SEARCH_TOOL, {"mailbox_id": "Personal Gmail"}),
        (SEARCH_TOOL, {"mailbox_id": "personal_gmail", "limit": 0}),
        (SEARCH_TOOL, {"mailbox_id": "personal_gmail", "limit": 51}),
        (SEARCH_TOOL, {"mailbox_id": "personal_gmail", "text": ""}),
        (SEARCH_TOOL, {"mailbox_id": "personal_gmail", "text": "x" * 201}),
        (SEARCH_TOOL, {"mailbox_id": "personal_gmail", "folder": "trash"}),
        # A moment without its offset could be any of 24 hours.
        (SEARCH_TOOL, {"mailbox_id": "personal_gmail", "received_after": "2026-12-01T10:00:00"}),
        (SEARCH_TOOL, {"mailbox_id": "personal_gmail", "query": "in:anywhere"}),
        (GET_MESSAGE_TOOL, {"mailbox_id": "personal_gmail"}),
        (GET_MESSAGE_TOOL, {"mailbox_id": "personal_gmail", "message_id": ""}),
        (GET_MESSAGE_TOOL, {"mailbox_id": "personal_gmail", "message_id": "x" * 201}),
        (GET_MESSAGE_TOOL, {"mailbox_id": "personal_gmail", "message_id": "m", "max_chars": 1}),
        (
            GET_MESSAGE_TOOL,
            {"mailbox_id": "personal_gmail", "message_id": "m", "max_chars": 30_001},
        ),
        (LIST_LABELS_TOOL, {"mailbox_id": "personal_gmail", "all": True}),
    ],
)
def test_arguments_outside_what_a_tool_takes_are_refused(tool: Any, arguments: Any) -> None:
    with pytest.raises(Exception, match=r"^\S+: \w+"):
        tool.validate_arguments(arguments)


def test_what_a_tool_takes_is_passed_on_in_a_form_that_travels() -> None:
    arguments = SEARCH_TOOL.validate_arguments(
        {"mailbox_id": "personal_gmail", "received_after": "2026-12-01T10:00:00+01:00"}
    )
    assert arguments["received_after"] == "2026-12-01T10:00:00+01:00"
    assert (arguments["limit"], arguments["text"], arguments["folder"]) == (20, None, None)
    read = GET_MESSAGE_TOOL.validate_arguments({"mailbox_id": "personal_gmail", "message_id": "m"})
    assert read["max_chars"] == 8000


def test_no_answer_can_be_longer_than_the_tool_may_say() -> None:
    assert (
        GET_MESSAGE_TOOL.max_output_chars > GetMessageInput.model_fields["max_chars"].metadata[1].le
    )


# The server


async def test_the_server_lists_exactly_what_this_repository_defines() -> None:
    async with Client(mail_server(Work())) as client:
        listed = (await client.list_tools()).tools
    assert [tool.name for tool in listed] == [tool.name for tool in MAIL_TOOLS]
    for shown, defined in zip(listed, MAIL_TOOLS, strict=True):
        assert shown.input_schema == defined.input_model.model_json_schema()
        assert shown.description == defined.description
    # And the client, which compares the two at start-up, takes it.
    async with serving(Work()) as server:
        assert server.definitions == tuple(sorted(MAIL_TOOLS, key=lambda tool: tool.name))


async def test_a_server_that_does_not_offer_what_is_defined_is_refused_at_start_up() -> None:
    work = Work()
    fewer = build_server(SERVER_NAME, mail_routes(work)[:2])
    with pytest.raises(McpStartupError, match=r"does not offer mail\.list_labels"):
        await McpToolServer.in_process(Space.PERSONAL, SERVER_NAME, READ_TOOLS, fewer).__aenter__()
    # A server that would offer a tool to change a mailbox where none is defined.
    with pytest.raises(McpStartupError, match=r"offers mail\.archive, which"):
        await McpToolServer.in_process(
            Space.PERSONAL, SERVER_NAME, READ_TOOLS, mail_server(work)
        ).__aenter__()
    other = build_server(SERVER_NAME, [Route(SEARCH_TOOL, work.search)])
    with pytest.raises(McpStartupError, match="does not define"):
        await McpToolServer.in_process(Space.PERSONAL, SERVER_NAME, (), other).__aenter__()


async def test_a_call_reaches_the_work_as_the_tools_input_model() -> None:
    work = Work()
    async with serving(work) as server:
        executor = McpToolExecutor(Space.PERSONAL, (server,))
        output = await executor.execute(
            command(
                "mail.search",
                text="invoice",
                received_after="2026-12-01T10:00:00+01:00",
                unread=True,
            )
        )
    assert (output.text, output.is_error) == ('{"found":"invoice"}', False)
    [wanted] = work.asked
    assert isinstance(wanted, SearchInput)
    assert wanted.received_after == datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    assert (wanted.mailbox_id, wanted.unread, wanted.limit) == ("personal_gmail", True, 20)


async def test_a_change_reaches_the_work_with_its_labels() -> None:
    work = Work()
    async with serving(work) as server:
        executor = McpToolExecutor(Space.PERSONAL, (server,))
        for tool, more, did in (
            ("mail.mark_read", {}, "mark_read"),
            ("mail.apply_labels", {"labels": ["AF/finance", "AF/travel"]}, "apply_labels"),
            ("mail.archive", {}, "archive"),
            ("mail.create_draft", {"body": "Friday works for me."}, "create_draft"),
        ):
            output = await executor.execute(command(tool, message_id="m1", **more))
            # Each tool reaches the work that carries its name, and no other.
            assert (output.text, output.is_error) == (f'{{"did":"{did}"}}', False)
    read, labelled, archived, drafted = work.asked
    assert isinstance(read, MarkReadInput)
    assert isinstance(labelled, ApplyLabelsInput)
    assert isinstance(archived, ArchiveInput)
    assert isinstance(drafted, CreateDraftInput)
    assert (drafted.message_id, drafted.body) == ("m1", "Friday works for me.")
    assert labelled.labels == ("AF/finance", "AF/travel")
    assert (archived.mailbox_id, archived.message_id) == ("personal_gmail", "m1")


async def test_a_tool_that_could_not_do_its_work_says_so_as_an_error() -> None:
    async with serving(Work()) as server:
        output = await McpToolExecutor(Space.PERSONAL, (server,)).execute(
            command("mail.get_message", message_id="m1")
        )
    assert (output.text, output.is_error, output.error_type) == (
        "the mailbox is not connected",
        True,
        "tool_error",
    )


async def test_the_server_checks_the_arguments_itself_and_never_repeats_a_value() -> None:
    work = Work()
    async with serving(work) as server:
        # Straight to the server, past the executor, which would have refused this.
        output = await server.call(
            "mail.search", {"mailbox_id": "personal_gmail", "limit": PRIVATE}, timeout_s=5
        )
    assert (output.is_error, output.text) == (True, "arguments not accepted: limit: int_parsing")
    assert work.asked == []


async def test_a_tool_the_server_does_not_have_is_an_error_and_not_a_crash() -> None:
    async with Client(mail_server(Work())) as client:
        result = await client.call_tool("mail.delete", {"mailbox_id": "personal_gmail"})
        without = await client.call_tool("mail.list_labels", None)
    assert result.is_error is True
    assert [b.text for b in result.content if isinstance(b, types.TextContent)] == [NO_SUCH_TOOL]
    assert without.is_error is True


async def test_work_that_raises_gives_an_answer_and_a_log_line_without_what_it_said() -> None:
    work = Work()
    work.fails = True
    async with serving(work) as server:
        with structlog.testing.capture_logs() as logs:
            output = await server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=5)
            work.fails = False
            again = await server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=5)
    assert (output.text, output.is_error) == (FAILED, True)
    assert logs == [
        {
            "event": "tool_failed",
            "tool": "mail.search",
            "error": "RuntimeError",
            "log_level": "error",
        }
    ]
    assert PRIVATE not in str(logs)
    # The server is still there for the next call.
    assert again.is_error is False


# A connection for each call


async def test_calls_at_the_same_time_do_not_wait_for_each_other() -> None:
    work = Work()
    work.gate = asyncio.Event()
    async with serving(work) as server:
        slow = asyncio.create_task(
            server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=5)
        )
        await work.started.wait()
        # The first call is still at work, and a second one is answered.
        labels = await server.call(
            "mail.list_labels", {"mailbox_id": "personal_gmail"}, timeout_s=5
        )
        assert (labels.text, slow.done()) == ("{}", False)
        work.gate.set()
        assert (await slow).is_error is False


async def test_a_call_that_takes_too_long_ends_and_the_next_one_works() -> None:
    work = Work()
    work.gate = asyncio.Event()
    async with serving(work) as server:
        late = await server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=0.2)
        assert (late.is_error, late.error_type) == (True, "timeout")
        work.gate = None
        after = await server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=5)
        assert after.is_error is False


async def test_a_server_that_was_not_checked_or_is_closed_runs_nothing() -> None:
    work = Work()
    server = serving(work)
    with pytest.raises(ToolUnavailableError):
        await server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=5)
    async with server:
        with pytest.raises(ToolUnavailableError):
            await server.call("mail.send_draft", {}, timeout_s=5)
    with pytest.raises(ToolUnavailableError):
        await server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=5)
    assert work.asked == []


class Broken:
    """Stands in for a connection that goes wrong at one point."""

    def __init__(self, at: str) -> None:
        self.at = at

    async def __aenter__(self) -> "Broken":
        if self.at == "making":
            raise MCPError(types.CONNECTION_CLOSED, PRIVATE)
        return self

    async def __aexit__(self, *_: object) -> None:
        if self.at == "ending":
            raise ExceptionGroup(PRIVATE, [RuntimeError(PRIVATE)])

    async def call_tool(self, *_: object, **__: object) -> types.CallToolResult:
        if self.at == "calling":
            raise MCPError(types.CONNECTION_CLOSED, PRIVATE)
        return types.CallToolResult(content=[types.TextContent(type="text", text="done")])


def breaking(at: str) -> McpToolServer:
    """A server that was checked, and whose next connections break at `at`."""
    good = mail_server(Work())
    made: list[int] = []

    def connect() -> Client:
        made.append(1)
        return Client(good) if len(made) == 1 else cast("Client", Broken(at))

    return McpToolServer(Space.PERSONAL, SERVER_NAME, MAIL_TOOLS, connect, per_call=True)


@pytest.mark.parametrize("at", ["making", "calling"])
async def test_a_connection_that_cannot_be_used_is_a_tool_that_cannot_be_reached(at: str) -> None:
    async with breaking(at) as server:
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolUnavailableError):
            await server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=5)
    # Said once, with the kind of error and nothing of what it carried.
    assert PRIVATE not in str(logs)
    assert [line["event"] for line in logs] == (["mcp_connection_failed"] if at == "making" else [])


async def test_an_answer_stands_when_only_the_end_of_the_connection_went_wrong() -> None:
    async with breaking("ending") as server:
        with structlog.testing.capture_logs() as logs:
            output = await server.call("mail.search", {"mailbox_id": "personal_gmail"}, timeout_s=5)
    # The tool did run. Saying it could not be reached would have it run again.
    assert (output.text, output.is_error) == ("done", False)
    assert logs == [
        {
            "event": "mcp_connection_failed",
            "server": "mail",
            "error": "ExceptionGroup",
            "log_level": "error",
        }
    ]
