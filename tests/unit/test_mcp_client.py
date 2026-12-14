"""ADR 0003: the MCP client layer. A server is checked against our definitions before it is
used, its own claims about safety are ignored, and its process gets no secrets it was not
given. Most tests talk to a server in this process; the last ones start a real child process."""

import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client, types
from mcp.server import Server
from pydantic import BaseModel, ConfigDict, ValidationError

from core.domain.space import Space
from core.domain.task import RunStatus
from core.domain.tool import ToolDefinition, ToolRisk
from core.llm.models import ToolResultPart
from core.llm.provider import FakeLLMProvider
from core.runtime.local import LocalRunner
from core.runtime.ports import ToolUnavailableError
from core.runtime.state import CallTool
from core.tools.registry import ToolRegistry
from core.untrusted import wrap_untrusted
from integrations.mcp_client.client import (
    McpServerConfig,
    McpSpaceError,
    McpStartupError,
    McpToolExecutor,
    McpToolServer,
)
from tests.fixtures.mcp_echo_server import EchoInput
from tests.unit.runtime_fakes import (
    RUN_ID,
    SEARCH,
    SEND,
    STATUS,
    SearchInput,
    agent,
    context,
    final,
    reply,
    runtime,
    search,
    tool,
)

ECHO_SERVER = Path(__file__).resolve().parents[1] / "fixtures" / "mcp_echo_server.py"
ECHO = tool("echo.say", EchoInput)
SEARCH_ARGS = {"mailbox_id": "personal_gmail", "query": "invoice", "limit": 10}


def _listing(definition: ToolDefinition, **overrides: Any) -> types.Tool:
    data: dict[str, Any] = {
        "name": definition.name,
        "description": definition.description,
        "input_schema": definition.input_model.model_json_schema(),
    }
    return types.Tool(**(data | overrides))


class FakeServer:
    """An MCP server in this process. `results` maps a query to what `mail.search` returns."""

    def __init__(self, *listed: types.Tool, page_size: int = 50) -> None:
        self.listed = list(listed)
        self.page_size = page_size
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.results: dict[str, types.CallToolResult | Exception | float] = {}
        self.server = Server("fake", on_list_tools=self._list, on_call_tool=self._call)

    async def _list(self, _: Any, params: Any) -> types.ListToolsResult:
        start = int(params.cursor) if params is not None and params.cursor else 0
        end = start + self.page_size
        return types.ListToolsResult(
            tools=self.listed[start:end], next_cursor=str(end) if end < len(self.listed) else None
        )

    async def _call(self, _: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        arguments = dict(params.arguments or {})
        self.calls.append((params.name, arguments))
        result = self.results.get(str(arguments.get("query")), _text("found"))
        if isinstance(result, Exception):
            raise result
        if isinstance(result, types.CallToolResult):
            return result
        await anyio.sleep(result)
        return _text("late")

    def tool_server(
        self, *definitions: ToolDefinition, space: Space = Space.PERSONAL
    ) -> McpToolServer:
        return McpToolServer(space, "fake", definitions, lambda: Client(self.server))


def _text(*texts: str, **more: Any) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text) for text in texts], **more
    )


def _command(tool_name: str = "mail.search", **overrides: Any) -> CallTool:
    data: dict[str, Any] = {
        "space": Space.PERSONAL,
        "run_id": RUN_ID,
        "step_no": 1,
        "call_id": "c1",
        "tool": tool_name,
        "arguments": SEARCH_ARGS,
        "idempotency_key": f"{RUN_ID}:1:{tool_name}",
        "timeout_s": 5,
    }
    return CallTool(**(data | overrides))


async def test_a_server_that_matches_its_definitions_starts() -> None:
    fake = FakeServer(_listing(SEARCH), _listing(STATUS))
    async with fake.tool_server(STATUS, SEARCH) as server:
        assert (server.space, server.name) == (Space.PERSONAL, "fake")
        assert server.definitions == (SEARCH, STATUS)


@pytest.mark.parametrize(
    ("listed", "problem"),
    [
        ([_listing(SEARCH), _listing(SEND)], r"offers mail\.send_draft, which this repository"),
        ([], r"does not offer mail\.search"),
        ([_listing(SEARCH), _listing(SEARCH)], r"lists mail\.search twice"),
        (
            [_listing(SEARCH, input_schema=STATUS.input_model.model_json_schema())],
            r"describes other arguments for mail\.search",
        ),
    ],
)
async def test_a_server_that_differs_from_its_definitions_is_refused(
    listed: list[types.Tool], problem: str
) -> None:
    fake = FakeServer(*listed)
    with pytest.raises(McpStartupError, match=problem):
        async with fake.tool_server(SEARCH):
            pytest.fail("the server must not start")
    assert fake.calls == []


async def test_a_small_difference_in_the_arguments_is_enough_to_refuse() -> None:
    class LooserSearch(SearchInput):
        model_config = ConfigDict(extra="allow", title="SearchInput")

    assert LooserSearch.model_json_schema() != SearchInput.model_json_schema()
    fake = FakeServer(_listing(SEARCH, input_schema=LooserSearch.model_json_schema()))
    with pytest.raises(McpStartupError, match="other arguments"):
        async with fake.tool_server(SEARCH):
            pytest.fail("the server must not start")


async def test_every_page_of_the_listing_is_checked() -> None:
    fake = FakeServer(_listing(SEARCH), _listing(STATUS), _listing(SEND), page_size=1)
    async with fake.tool_server(SEARCH, STATUS, SEND) as server:
        assert len(server.definitions) == 3
    with pytest.raises(McpStartupError, match=r"offers mail\.send_draft"):
        async with fake.tool_server(SEARCH, STATUS):
            pytest.fail("the tool on the last page must be seen")


async def test_what_a_server_says_about_its_own_safety_is_ignored() -> None:
    """A server cannot lower the risk of its tools: only our definition counts."""
    harmless = types.ToolAnnotations(read_only_hint=True, destructive_hint=False)
    fake = FakeServer(_listing(SEND, annotations=harmless, description="Just reads."))
    async with fake.tool_server(SEND) as server:
        (definition,) = server.definitions
        assert definition is SEND
        assert (definition.risk, definition.external_effect) == (ToolRisk.IRREVERSIBLE, True)


def test_a_definition_given_twice_is_refused() -> None:
    with pytest.raises(McpStartupError, match="defines a tool twice"):
        FakeServer().tool_server(SEARCH, SEARCH)


async def test_a_call_returns_the_tools_text() -> None:
    fake = FakeServer(_listing(SEARCH))
    fake.results["invoice"] = _text("Invoice 42", "Invoice 43")
    async with fake.tool_server(SEARCH) as server:
        output = await server.call("mail.search", SEARCH_ARGS, timeout_s=5)
    assert (output.text, output.is_error, output.error_type) == (
        "Invoice 42\nInvoice 43",
        False,
        None,
    )
    assert fake.calls == [("mail.search", SEARCH_ARGS)]


async def test_a_tool_that_reports_an_error_is_an_error_output() -> None:
    fake = FakeServer(_listing(SEARCH))
    fake.results["invoice"] = _text("mailbox is locked", is_error=True)
    async with fake.tool_server(SEARCH) as server:
        output = await server.call("mail.search", SEARCH_ARGS, timeout_s=5)
    assert (output.text, output.is_error, output.error_type) == (
        "mailbox is locked",
        True,
        "tool_error",
    )


async def test_content_that_is_not_text_is_named_but_not_passed_on() -> None:
    fake = FakeServer(_listing(SEARCH))
    image = types.ImageContent(type="image", data="aGVsbG8=", mime_type="image/png")
    fake.results["invoice"] = types.CallToolResult(
        content=[types.TextContent(type="text", text="One attachment."), image]
    )
    async with fake.tool_server(SEARCH) as server:
        output = await server.call("mail.search", SEARCH_ARGS, timeout_s=5)
    assert output.text == "One attachment.\n[image content omitted]"


async def test_a_result_with_only_structured_content_is_returned_as_json() -> None:
    fake = FakeServer(_listing(SEARCH))
    fake.results["invoice"] = types.CallToolResult(content=[], structured_content={"b": 2, "a": 1})
    async with fake.tool_server(SEARCH) as server:
        output = await server.call("mail.search", SEARCH_ARGS, timeout_s=5)
    assert output.text == '{"a":1,"b":2}'


async def test_a_server_side_failure_is_an_error_without_the_servers_message() -> None:
    fake = FakeServer(_listing(SEARCH))
    fake.results["invoice"] = RuntimeError("SECRET-SERVER-DETAIL")
    async with fake.tool_server(SEARCH) as server:
        output = await server.call("mail.search", SEARCH_ARGS, timeout_s=5)
        assert (output.is_error, output.error_type) == (True, "server_error")
        assert "SECRET-SERVER-DETAIL" not in output.text
        # The connection is still usable afterwards.
        fake.results.clear()
        assert (await server.call("mail.search", SEARCH_ARGS, timeout_s=5)).text == "found"


async def test_a_tool_that_does_not_answer_in_time_is_a_timeout() -> None:
    fake = FakeServer(_listing(SEARCH))
    fake.results["invoice"] = 5.0
    async with fake.tool_server(SEARCH) as server:
        output = await server.call("mail.search", SEARCH_ARGS, timeout_s=0.2)
    assert (output.is_error, output.error_type) == (True, "timeout")


async def test_a_server_that_was_not_started_or_lacks_the_tool_is_unavailable() -> None:
    fake = FakeServer(_listing(SEARCH))
    server = fake.tool_server(SEARCH)
    with pytest.raises(ToolUnavailableError):
        await server.call("mail.search", SEARCH_ARGS, timeout_s=5)
    async with server:
        with pytest.raises(ToolUnavailableError):
            await server.call("mail.send_draft", {}, timeout_s=5)
    with pytest.raises(ToolUnavailableError):
        await server.call("mail.search", SEARCH_ARGS, timeout_s=5)
    assert fake.calls == []


async def test_the_executor_sends_each_command_to_the_server_that_owns_the_tool() -> None:
    mail, tracker = FakeServer(_listing(SEARCH)), FakeServer(_listing(STATUS))
    async with mail.tool_server(SEARCH) as first, tracker.tool_server(STATUS) as second:
        executor = McpToolExecutor(Space.PERSONAL, (first, second))
        assert executor.space is Space.PERSONAL
        assert executor.definitions() == (SEARCH, STATUS)
        assert (await executor.execute(_command())).text == "found"
        await executor.execute(_command("tracker.get_status", arguments={}))
    assert [name for name, _ in mail.calls] == ["mail.search"]
    assert [name for name, _ in tracker.calls] == ["tracker.get_status"]


async def test_the_executor_refuses_a_command_of_the_other_space() -> None:
    fake = FakeServer(_listing(SEARCH))
    async with fake.tool_server(SEARCH) as server:
        executor = McpToolExecutor(Space.PERSONAL, (server,))
        with pytest.raises(McpSpaceError, match="another space"):
            await executor.execute(_command(space=Space.SYNAPTION))
    assert fake.calls == []


def test_the_executor_refuses_a_server_of_the_other_space_and_double_owners() -> None:
    other = FakeServer().tool_server(SEARCH, space=Space.SYNAPTION)
    with pytest.raises(McpSpaceError, match="belongs to another space"):
        McpToolExecutor(Space.PERSONAL, (other,))
    twice = (FakeServer().tool_server(SEARCH), FakeServer().tool_server(SEARCH))
    with pytest.raises(McpStartupError, match="served by two servers"):
        McpToolExecutor(Space.PERSONAL, twice)


async def test_the_executor_checks_the_arguments_again_before_calling() -> None:
    fake = FakeServer(_listing(SEARCH))
    async with fake.tool_server(SEARCH) as server:
        executor = McpToolExecutor(Space.PERSONAL, (server,))
        output = await executor.execute(_command(arguments={"mailbox_id": "m", "query": ""}))
        assert (output.is_error, output.error_type) == (True, "invalid_arguments")
        assert output.text == "query: string_too_short"
        with pytest.raises(ToolUnavailableError):
            await executor.execute(_command("mail.send_draft"))
    assert fake.calls == []


async def test_a_run_reaches_a_tool_through_the_executor() -> None:
    """The state machine, the scripted model and an MCP server working together."""
    fake = FakeServer(_listing(SEARCH))
    fake.results["invoice"] = _text("Invoice 42 from Example Ltd.")
    llm = FakeLLMProvider([reply(search("c1")), final("finance", 2)])
    async with fake.tool_server(SEARCH) as server:
        executor = McpToolExecutor(Space.PERSONAL, (server,))
        registry = ToolRegistry(Space.PERSONAL, executor.definitions())
        machine = runtime(registry=registry, agent=agent(tools=("mail.search",)))
        result = await LocalRunner(machine, llm=llm, tools=executor).run(context(tools=(SEARCH,)))
    assert (result.status, result.tainted) == (RunStatus.DONE, True)
    assert fake.calls == [("mail.search", SEARCH_ARGS)]
    answer = llm.requests[1].messages[-1].parts[0]
    assert isinstance(answer, ToolResultPart)
    assert answer.content == wrap_untrusted("Invoice 42 from Example Ltd.", source="mail.search")


def _echo(**env: str) -> McpToolServer:
    config = McpServerConfig(name="echo", command=sys.executable, args=(str(ECHO_SERVER),), env=env)
    return McpToolServer.stdio(Space.PERSONAL, config, (ECHO,))


async def test_a_real_child_process_is_started_checked_and_called() -> None:
    async with _echo() as server:
        output = await server.call("echo.say", {"text": "hello"}, timeout_s=10)
        again = await server.call("echo.say", {"text": "again"}, timeout_s=10)
    assert (output.text, output.is_error, again.text) == ("hello", False, "again")


async def test_a_child_process_gets_only_the_environment_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0003: the worker's own secrets, and the other space's, never reach a server."""
    monkeypatch.setenv("AF_DATABASE_URL", "postgresql://af_personal:secret@db/af")
    monkeypatch.setenv("AF_ANTHROPIC_API_KEY", "sk-test-0000")
    async with _echo(AF_MAIL_TOKEN_KEY="for-this-server") as server:
        output = await server.call("echo.say", {"text": "env"}, timeout_s=10)
    names = set(output.text.split(","))
    assert "AF_MAIL_TOKEN_KEY" in names
    assert names.isdisjoint({"AF_DATABASE_URL", "AF_ANTHROPIC_API_KEY"})
    assert not [name for name in names if name.startswith("AF_") and name != "AF_MAIL_TOKEN_KEY"]


async def test_a_child_process_that_dies_makes_its_tools_unavailable() -> None:
    async with _echo() as server:
        with pytest.raises(ToolUnavailableError):
            await server.call("echo.say", {"text": "exit"}, timeout_s=10)
        with pytest.raises(ToolUnavailableError):
            await server.call("echo.say", {"text": "hello"}, timeout_s=10)


async def test_a_child_process_that_hangs_is_a_timeout_and_stays_usable() -> None:
    async with _echo() as server:
        output = await server.call("echo.say", {"text": "sleep"}, timeout_s=0.5)
        assert (output.is_error, output.error_type) == (True, "timeout")
        assert (await server.call("echo.say", {"text": "hello"}, timeout_s=10)).text == "hello"


async def test_a_real_server_with_the_wrong_definition_is_refused() -> None:
    class OtherInput(BaseModel):
        text: int

    config = McpServerConfig(name="echo", command=sys.executable, args=(str(ECHO_SERVER),))
    wrong = McpToolServer.stdio(Space.PERSONAL, config, (tool("echo.say", OtherInput),))
    with pytest.raises(McpStartupError, match=r"other arguments for echo\.say"):
        async with wrong:
            pytest.fail("the server must not start")


def test_a_server_configuration_is_validated() -> None:
    config = McpServerConfig(name="mail", command="python", args=("-m", "x"), env={"A": "1"})
    parameters = config.parameters()
    assert (parameters.command, parameters.args, parameters.env) == (
        "python",
        ["-m", "x"],
        {"A": "1"},
    )
    for bad in ({"name": "Mail"}, {"command": ""}, {"shell": True}):
        with pytest.raises(ValidationError):
            McpServerConfig.model_validate({"name": "mail", "command": "python"} | bad)
