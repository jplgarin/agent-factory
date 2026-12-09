"""The mail tools as an MCP server (SPEC 3, ADR 0003).

This is the protocol's side only: it lists the tools exactly as their definitions describe
them, checks what a call brings against the tool's input model, and hands it to whatever
does the work. What a tool does with a mailbox is in the worker of the mailbox's space,
which holds that space's access to it.

A server made here knows nothing about risk or permissions. Those are decided before a
call reaches it, by the policy engine, from the definitions.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import structlog
from mcp import types
from mcp.server import Server
from pydantic import ValidationError

from core.domain.tool import ToolDefinition, validation_problems
from integrations.mail.tools import (
    APPLY_LABELS_TOOL,
    ARCHIVE_TOOL,
    CREATE_DRAFT_TOOL,
    GET_MESSAGE_TOOL,
    LIST_LABELS_TOOL,
    MARK_READ_TOOL,
    SEARCH_TOOL,
    ApplyLabelsInput,
    ArchiveInput,
    CreateDraftInput,
    GetMessageInput,
    ListLabelsInput,
    MarkReadInput,
    SearchInput,
)

log = structlog.get_logger(__name__)

SERVER_NAME = "mail"
NO_SUCH_TOOL = "this server has no such tool"
FAILED = "the tool failed and gave no result"


@dataclass(frozen=True)
class ToolAnswer:
    """What a tool says back. A tool that could not do its work says so here: it sets
    `is_error` and gives the reason in a sentence, and raises nothing."""

    text: str
    is_error: bool = False


@dataclass(frozen=True)
class Route:
    """A tool and what does its work. The work gets the arguments as the tool's input
    model, already checked."""

    definition: ToolDefinition
    work: Callable[[Any], Awaitable[ToolAnswer]]


def _result(answer: ToolAnswer) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=answer.text)], is_error=answer.is_error
    )


def build_server(name: str, routes: Sequence[Route]) -> Server[Any]:
    """An MCP server that offers these tools and nothing else."""
    by_name = {route.definition.name: route for route in routes}
    listed = [
        types.Tool(
            name=route.definition.name,
            description=route.definition.description,
            # Exactly the model's own schema: the client refuses a server that describes
            # other arguments than the definition (ADR 0003).
            input_schema=route.definition.input_model.model_json_schema(),
        )
        for route in routes
    ]

    async def list_tools(context: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=listed)

    async def call_tool(context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        route = by_name.get(params.name)
        if route is None:
            return _result(ToolAnswer(NO_SUCH_TOOL, is_error=True))
        try:
            wanted = route.definition.input_model.model_validate(dict(params.arguments or {}))
        except ValidationError as error:
            # Where and which rule, never the value: it may be text out of an email.
            problems = "; ".join(validation_problems(error))
            return _result(ToolAnswer(f"arguments not accepted: {problems}", is_error=True))
        try:
            return _result(await route.work(wanted))
        except Exception as error:
            # Something the tool did not foresee. The caller gets an answer all the same,
            # and the log gets the kind of error, not what it said: an error raised while
            # a message is being handled can quote that message.
            log.error("tool_failed", tool=params.name, error=type(error).__name__)
            return _result(ToolAnswer(FAILED, is_error=True))

    return Server(name, on_list_tools=list_tools, on_call_tool=call_tool)


class MailWork(Protocol):
    """What does the work of the mail tools for one space."""

    async def search(self, wanted: SearchInput) -> ToolAnswer: ...

    async def get_message(self, wanted: GetMessageInput) -> ToolAnswer: ...

    async def list_labels(self, wanted: ListLabelsInput) -> ToolAnswer: ...

    async def mark_read(self, wanted: MarkReadInput) -> ToolAnswer: ...

    async def apply_labels(self, wanted: ApplyLabelsInput) -> ToolAnswer: ...

    async def archive(self, wanted: ArchiveInput) -> ToolAnswer: ...

    async def create_draft(self, wanted: CreateDraftInput) -> ToolAnswer: ...


def mail_routes(work: MailWork) -> tuple[Route, ...]:
    return (
        Route(SEARCH_TOOL, work.search),
        Route(GET_MESSAGE_TOOL, work.get_message),
        Route(LIST_LABELS_TOOL, work.list_labels),
        Route(MARK_READ_TOOL, work.mark_read),
        Route(APPLY_LABELS_TOOL, work.apply_labels),
        Route(ARCHIVE_TOOL, work.archive),
        Route(CREATE_DRAFT_TOOL, work.create_draft),
    )


def mail_server(work: MailWork) -> Server[Any]:
    """The mail server of one space: the tools that read, the tools that change a message
    and the one that writes a draft. No tool that sends or deletes is among them."""
    return build_server(SERVER_NAME, mail_routes(work))
