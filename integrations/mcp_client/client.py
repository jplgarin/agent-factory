"""MCP client layer (SPEC 3, ADR 0003): how the runtime reaches its tools.

Every integration is an MCP server of one space's worker. It runs either as a child process,
spoken to over stdin and stdout, or inside the worker itself, which is where a server
belongs that needs what the worker already holds (ADR 0003, amendment of 2026-12-08).
Nothing listens on the network.

The server runs the tool; this repository decides everything about it. On start-up the tools
a server lists are compared with the definitions written next to the integration, and the
server is refused if it offers a tool we do not define, lacks one we do, or describes
different arguments. Whatever a server says about risk or safety is ignored.

A child process receives only the environment given in its configuration, plus a few
harmless variables such as PATH. The worker's own secrets are not passed on.
"""

from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack, suppress
from types import TracebackType
from typing import Any, Self

import structlog
from mcp import Client, MCPError, StdioServerParameters, types
from mcp.server import Server
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from core.audit.chain import canonical_json
from core.domain.space import Space
from core.domain.tool import ToolArgumentsError, ToolDefinition
from core.runtime.ports import ToolOutput, ToolUnavailableError
from core.runtime.state import CallTool

log = structlog.get_logger(__name__)

ClientFactory = Callable[[], Client]


class McpStartupError(Exception):
    """A server does not match the tools this repository defines for it."""


class McpSpaceError(Exception):
    """Something of one space was handed to the MCP layer of the other."""


class McpServerConfig(BaseModel):
    """How to start one MCP server as a child process of a space's worker."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    command: str = Field(min_length=1)
    args: tuple[str, ...] = ()
    # The only variables the server gets besides PATH and the like: its own space's
    # credentials, never the other space's (ADR 0003).
    env: dict[str, str] = Field(default_factory=dict[str, str])

    def parameters(self) -> StdioServerParameters:
        return StdioServerParameters(command=self.command, args=list(self.args), env=self.env)


def _schema_text(schema: Mapping[str, object]) -> str:
    return canonical_json(dict(schema))  # pyright: ignore[reportArgumentType]


def _render(result: types.CallToolResult) -> str:
    """The text of a tool result. Images and other non-text content are named, not passed on."""
    pieces = [
        block.text if isinstance(block, types.TextContent) else f"[{block.type} content omitted]"
        for block in result.content
    ]
    if not pieces and result.structured_content is not None:
        return _schema_text(result.structured_content)
    return "\n".join(pieces)


class McpToolServer:
    """One MCP server of one space: checked against its definitions, then called."""

    def __init__(
        self,
        space: Space,
        name: str,
        tools: Sequence[ToolDefinition],
        connect: ClientFactory,
        *,
        per_call: bool = False,
    ) -> None:
        self._space = space
        self._name = name
        self._tools = {tool.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise McpStartupError(f"server {name} defines a tool twice")
        self._connect = connect
        self._per_call = per_call
        self._checked = False
        self._stack = AsyncExitStack()
        self._client: Client | None = None

    @classmethod
    def stdio(
        cls, space: Space, config: McpServerConfig, tools: Sequence[ToolDefinition]
    ) -> "McpToolServer":
        return cls(space, config.name, tools, lambda: Client(config.parameters()))

    @classmethod
    def in_process(
        cls, space: Space, name: str, tools: Sequence[ToolDefinition], server: Server[Any]
    ) -> "McpToolServer":
        """A server that runs inside this process. Each call gets a connection of its own,
        made and ended by the task that calls. Making one costs next to nothing here, and
        no connection is left standing that could end between two calls and stay ended."""
        return cls(space, name, tools, lambda: Client(server), per_call=True)

    @property
    def space(self) -> Space:
        return self._space

    @property
    def name(self) -> str:
        return self._name

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(self._tools[name] for name in sorted(self._tools))

    async def __aenter__(self) -> Self:
        if self._per_call:
            async with self._connect() as client:
                listed = await self._listed(client)
            # Outside the connection: an error that leaves that block comes out wrapped
            # in a group by the tasks the connection runs in.
            self._verify(listed)
            self._checked = True
            return self
        try:
            client = await self._stack.enter_async_context(self._connect())
            self._verify(await self._listed(client))
        except BaseException:
            await self._stack.aclose()
            raise
        self._client = client
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._client = None
        self._checked = False
        await self._stack.aclose()

    @staticmethod
    async def _listed(client: Client) -> list[types.Tool]:
        listed: list[types.Tool] = []
        cursor: str | None = None
        while True:
            page = await client.list_tools(cursor=cursor)
            listed.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                return listed

    def _verify(self, listed: list[types.Tool]) -> None:
        names = [tool.name for tool in listed]
        problems: list[str] = []
        problems += [
            f"lists {name} twice" for name in sorted({n for n in names if names.count(n) > 1})
        ]
        problems += [
            f"offers {name}, which this repository does not define"
            for name in sorted(set(names) - set(self._tools))
        ]
        problems += [f"does not offer {name}" for name in sorted(set(self._tools) - set(names))]
        for tool in listed:
            definition = self._tools.get(tool.name)
            if definition is None:
                continue
            expected = definition.input_model.model_json_schema()
            if _schema_text(tool.input_schema) != _schema_text(expected):
                problems.append(f"describes other arguments for {tool.name} than its definition")
        if problems:
            raise McpStartupError(f"MCP server {self._name}: {'; '.join(problems)}")

    async def call(
        self, tool: str, arguments: Mapping[str, JsonValue], *, timeout_s: float
    ) -> ToolOutput:
        if tool not in self._tools:
            raise ToolUnavailableError(tool)
        if self._per_call:
            if not self._checked:
                raise ToolUnavailableError(tool)
            return await self._call_fresh(tool, arguments, timeout_s)
        if self._client is None:
            raise ToolUnavailableError(tool)
        return await self._call_on(self._client, tool, arguments, timeout_s)

    async def _call_fresh(
        self, tool: str, arguments: Mapping[str, JsonValue], timeout_s: float
    ) -> ToolOutput:
        """One call on a connection of its own, made and ended here."""
        output: ToolOutput | None = None
        try:
            async with self._connect() as client:
                # A tool that cannot be reached is said below. An error that leaves this
                # block comes out wrapped in a group by the tasks the connection runs in.
                with suppress(ToolUnavailableError):
                    output = await self._call_on(client, tool, arguments, timeout_s)
        except (MCPError, ExceptionGroup) as error:
            # Not from the call, which answers for itself: the connection could not be
            # made, or did not end cleanly. An answer that was already given stands.
            log.error("mcp_connection_failed", server=self._name, error=type(error).__name__)
        if output is None:
            raise ToolUnavailableError(tool)
        return output

    @staticmethod
    async def _call_on(
        client: Client, tool: str, arguments: Mapping[str, JsonValue], timeout_s: float
    ) -> ToolOutput:
        try:
            result = await client.call_tool(tool, dict(arguments), read_timeout_seconds=timeout_s)
        except MCPError as error:
            if error.code == types.CONNECTION_CLOSED:
                raise ToolUnavailableError(tool) from None
            kind = "timeout" if error.code == types.REQUEST_TIMEOUT else "server_error"
            # The server's own message is not passed on: it is not a tool result.
            return ToolOutput(
                text=f"the tool call ended with {kind}", is_error=True, error_type=kind
            )
        failed = bool(result.is_error)
        return ToolOutput(
            text=_render(result), is_error=failed, error_type="tool_error" if failed else None
        )


class McpToolExecutor:
    """Runs the runtime's `CallTool` commands on the MCP servers of one space."""

    def __init__(self, space: Space, servers: Sequence[McpToolServer]) -> None:
        self._space = space
        self._servers: dict[str, McpToolServer] = {}
        for server in servers:
            if server.space is not space:
                raise McpSpaceError(f"MCP server {server.name} belongs to another space")
            for tool in server.definitions:
                if tool.name in self._servers:
                    raise McpStartupError(f"tool {tool.name} is served by two servers")
                self._servers[tool.name] = server

    @property
    def space(self) -> Space:
        return self._space

    def definitions(self) -> tuple[ToolDefinition, ...]:
        """Every tool these servers run. This is what the space's registry is built from."""
        found = {t.name: t for server in self._servers.values() for t in server.definitions}
        return tuple(found[name] for name in sorted(found))

    async def execute(self, command: CallTool) -> ToolOutput:
        if command.space is not self._space:
            raise McpSpaceError("a command of another space reached this executor")
        server = self._servers.get(command.tool)
        if server is None:
            raise ToolUnavailableError(command.tool)
        definition = next(t for t in server.definitions if t.name == command.tool)
        try:
            arguments = definition.validate_arguments(command.arguments)
        except ToolArgumentsError as error:
            return ToolOutput(
                text="; ".join(error.problems), is_error=True, error_type="invalid_arguments"
            )
        return await server.call(command.tool, arguments, timeout_s=command.timeout_s)
