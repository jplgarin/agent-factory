"""Live smoke test of the model layer (PLAN M2).

Runs one synthetic task through the real runtime with the Anthropic adapter: the model must
call a tool, read its result and answer in the required JSON form. It shows that the request
format, tool calls, structured output and token accounting work against the real API.

It uses no personal data and costs a fraction of a cent. It is never part of CI. Run it from
a machine with the key in the environment:

    AF_ANTHROPIC_API_KEY=... make llm-smoke

or start the "LLM smoke test" workflow by hand on GitHub, which reads the key from the
repository secret AF_ANTHROPIC_API_KEY.
"""

import asyncio
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from core.context.builder import ContextBudget, ContextRequest, SystemPrompt, build_context
from core.context.documents import FileRef, Preferences, SpaceProfile
from core.domain.agent import AgentInstance
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.task import RunStatus
from core.domain.tool import ToolDefinition, ToolRisk
from core.llm.models import LLMRequest, LLMResponse
from core.llm.pricing import PriceTable
from core.llm.provider import LLMError, LLMProvider
from core.runtime.local import LocalRunner
from core.runtime.machine import AgentRuntime, RunConfig
from core.runtime.ports import ToolOutput
from core.runtime.state import CallTool, RunResult
from core.tools.registry import ToolRegistry
from integrations.llm.anthropic.pricing import PRICES
from integrations.llm.anthropic.provider import AnthropicProvider

DEFAULT_MODEL = "claude-haiku-5-5"
ORDER_NUMBER = 4711
PROMPT = (
    "You are a test agent. Use the smoke.lookup tool to find what you are asked for. "
    "Never guess a value you can look up.\n"
)
BUDGET = Budget(max_steps=6, max_tokens=20_000, max_cost_usd=Decimal("0.05"), timeout_s=120)


class LookupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=50)


class Brief(BaseModel):
    objective: str


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_number: int


LOOKUP = ToolDefinition(
    name="smoke.lookup",
    description="Look up a stored value by its key. The only key is 'order_number'.",
    input_model=LookupInput,
    risk=ToolRisk.READ,
    external_effect=False,
    returns_untrusted=False,
    timeout_s=5,
    max_output_chars=200,
    idempotent=True,
)


# What to do about the errors a first call is most likely to hit.
HINTS = {
    "unauthorized": "The API rejected the key. Check that the secret holds the whole key.",
    "payment_required": "The organization has no usable credit. Buy credits in the Console.",
    "spend_limit_reached": "A spend limit is used up. Raise it in the Console or wait.",
    "not_found": "The API does not know this model for this key.",
    "rejected": "The API refused the request. If the detail names billing, buy credits.",
}


class Recording:
    """Passes calls through to a provider and remembers the last error it raised, so the
    report can say why a call failed. The runtime itself keeps only the kind."""

    def __init__(self, provider: LLMProvider) -> None:
        self._provider = provider
        self.last_error: LLMError | None = None

    async def complete(self, request: LLMRequest) -> LLMResponse:
        try:
            return await self._provider.complete(request)
        except LLMError as error:
            self.last_error = error
            raise


class _Lookup:
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, command: CallTool) -> ToolOutput:
        self.calls += 1
        if command.arguments.get("key") == "order_number":
            return ToolOutput(text=f"order_number = {ORDER_NUMBER}")
        return ToolOutput(text="unknown key", is_error=True, error_type="not_found")


async def smoke(provider: LLMProvider, model: str, prices: PriceTable) -> tuple[RunResult, int]:
    """Run the synthetic task. Returns the result and how often the tool was called."""
    space = Space.PERSONAL
    agent = AgentInstance(
        id="smoke.personal",
        space=space,
        description="Looks up one value for the smoke test.",
        version="1.0.0",
        model=model,
        system_prompt_path="prompts/smoke.md",
        tools=(LOOKUP.name,),
        output_schema="smoke.answer",
        budgets=BUDGET,
    )
    registry = ToolRegistry(space, (LOOKUP,))
    context = build_context(
        ContextRequest(
            space=space,
            agent_id=agent.id,
            agent_version=agent.version,
            system_prompt=SystemPrompt(
                text=PROMPT,
                source=FileRef(
                    path="prompts/smoke.md", sha256=hashlib.sha256(PROMPT.encode()).hexdigest()
                ),
            ),
            profile=SpaceProfile(name="Smoke Test", languages=("en",), timezone="UTC"),
            profile_source=FileRef(path="spaces/personal/profile.yaml", sha256="0" * 64),
            owner_data=agent.owner_data,
            preferences=Preferences(),
            preferences_source=FileRef(path="spaces/personal/preferences.yaml", sha256="0" * 64),
            task_brief=Brief(objective="Report the order number stored under 'order_number'."),
            tools=(LOOKUP,),
            budget=ContextBudget(
                system_prompt=200, profile=100, preferences=100, memory=0, task_brief=100, tools=400
            ),
        )
    )
    runtime = AgentRuntime(
        RunConfig(
            space=space,
            task_id=uuid4(),
            run_id=uuid4(),
            agent=agent,
            registry=registry,
            budget=BUDGET,
            prices=prices,
            output_model=Answer,
        )
    )
    tools = _Lookup()
    result = await LocalRunner(runtime, llm=provider, tools=tools).run(context)
    return result, tools.calls


def passed(result: RunResult, tool_calls: int) -> bool:
    return (
        result.status is RunStatus.DONE
        and result.output == {"order_number": ORDER_NUMBER}
        and tool_calls >= 1
    )


def report(result: RunResult, tool_calls: int, model: str, error: LLMError | None = None) -> str:
    usage = result.usage
    shown: dict[str, object] = {
        "passed": passed(result, tool_calls),
        "model": model,
        "status": result.status.value,
        "reason": result.reason,
        "output": result.output,
        "tool_calls": tool_calls,
        "llm_calls": usage.llm_calls,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cost_usd": str(usage.cost_usd),
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if error is not None:
        shown |= {
            "error": error.kind,
            "error_detail": error.detail,
            "retryable": error.retryable,
            "hint": HINTS.get(error.kind),
        }
    return json.dumps(shown, indent=2)


def main() -> int:
    key = os.environ.get("AF_ANTHROPIC_API_KEY")
    if not key:
        print(
            "Set AF_ANTHROPIC_API_KEY to run the live smoke test. On GitHub it is read from"
            " the repository secret of the same name.",
            file=sys.stderr,
        )
        return 2
    model = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_MODEL
    if model not in PRICES.prices:
        print(f"No price is configured for {model}: {sorted(PRICES.prices)}", file=sys.stderr)
        return 2
    provider = Recording(AnthropicProvider.from_api_key(SecretStr(key)))
    result, tool_calls = asyncio.run(smoke(provider, model, PRICES))
    print(report(result, tool_calls, model, provider.last_error))
    return 0 if passed(result, tool_calls) else 1


if __name__ == "__main__":
    sys.exit(main())
