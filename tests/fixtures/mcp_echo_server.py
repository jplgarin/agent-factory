"""A minimal MCP server over stdio, started as a child process by tests/unit/test_mcp_client.py.

`echo.say` returns its text. Three texts are special: "env" returns the names of the server's
environment variables, "sleep" waits, and "exit" ends the process without answering.
"""

import os
from typing import Any

import anyio
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict


class EchoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str


TOOL = types.Tool(
    name="echo.say", description="Return the text.", input_schema=EchoInput.model_json_schema()
)


async def _list_tools(context: Any, params: Any) -> types.ListToolsResult:
    return types.ListToolsResult(tools=[TOOL])


async def _call_tool(context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    text = EchoInput.model_validate(params.arguments).text
    if text == "exit":
        os._exit(3)
    if text == "sleep":
        await anyio.sleep(30)
    if text == "env":
        text = ",".join(sorted(os.environ))
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


async def main() -> None:
    server = Server("echo", on_list_tools=_list_tools, on_call_tool=_call_tool)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(main)
