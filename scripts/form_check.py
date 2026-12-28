"""Asks the real provider whether it takes the form every agent answers with.

An agent that answers with a form is held to it by the provider, which compiles the form
before the model writes a word. A form it finds too large it refuses, with every request,
and the agent then answers nothing at all. No test that fakes the provider can see that:
the limit is the provider's, it is not published, and it is not a count of anything a
test can count for certain (docs/TRAINER.md tells of the day a form passed it).

So a change to a form, or to the model an agent runs on, is shown to the provider before
it is merged. This sends each form once, with the model its agent runs on and the tool
every run carries, as a run would send them, and says which were taken. It sends no word
of anyone's: one fixed sentence in place of a prompt and a brief, and a form that is in
this repository. It costs under a cent and is never part of CI. Run it from a machine
with the key:

    make forms-live

which reads the key of the personal space out of .env for this one command, or with the
key in the environment:

    AF_ANTHROPIC_API_KEY=... uv run python -m scripts.form_check
"""

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

from pydantic import BaseModel, JsonValue, SecretStr

from apps.shared.agent_specs import load_agent_specs, load_output_models
from core.domain.agent import AgentSpec
from core.llm.provider import LLMError
from core.runtime.machine import ESCALATE_SPEC
from integrations.llm.anthropic.provider import (
    DEFAULT_TIMEOUT_S,
    MAX_FORM_FIELDS,
    client_for,
    form_fields,
    form_refusal,
)

# Asks about one form on one model: why it is refused, or None.
Ask = Callable[[str, Mapping[str, JsonValue]], Awaitable[str | None]]

OK, REFUSED, NOT_ASKED = "ok", "REFUSED", "NOT ASKED"
# What to do about the errors a call is most likely to hit. A refusal has its own words.
HINTS = {
    "unauthorized": "The API rejected the key. Check that .env holds the whole key.",
    "payment_required": "The organization has no usable credit. Buy credits in the Console.",
    "spend_limit_reached": "A spend limit is used up. Raise it in the Console or wait.",
    "not_found": "The API does not know this model for this key.",
    "rate_limited": "Too many requests just now. Run it again in a minute.",
    "overloaded": "The API is busy. Run it again in a minute.",
    "timeout": "No answer in time. A form is compiled the first time it is seen: run it again.",
    "connection": "The API could not be reached from this machine.",
}


@dataclass(frozen=True)
class Form:
    """One form on one model, and the agents that answer with it."""

    model: str
    name: str
    agents: tuple[str, ...]
    schema: Mapping[str, JsonValue]

    @property
    def fields(self) -> int:
        return form_fields(self.schema)


@dataclass(frozen=True)
class Verdict:
    form: Form
    outcome: str
    # The provider's reason for a refusal, or the kind of error that kept it from being asked.
    why: str | None = None


def forms(specs: Sequence[AgentSpec], models: Mapping[str, type[BaseModel]]) -> tuple[Form, ...]:
    """The forms the agents answer with, each once for each model it is used on."""
    users: dict[tuple[str, str], list[str]] = {}
    for spec in specs:
        users.setdefault((spec.model, spec.output_schema), []).append(spec.id)
    return tuple(
        Form(
            model=model,
            name=name,
            agents=tuple(sorted(agents)),
            schema=models[name].model_json_schema(),
        )
        for (model, name), agents in sorted(users.items())
    )


async def asked(form: Form, ask: Ask) -> Verdict:
    try:
        refusal = await ask(form.model, form.schema)
    except LLMError as error:
        return Verdict(form, NOT_ASKED, error.kind)
    return Verdict(form, OK) if refusal is None else Verdict(form, REFUSED, refusal)


async def check(shown: Sequence[Form], ask: Ask) -> tuple[Verdict, ...]:
    """Every form asked about, one after another: a form the provider has not seen is
    compiled when it arrives, and that is slow enough without a crowd."""
    return tuple([await asked(form, ask) for form in shown])


def report(verdicts: Sequence[Verdict]) -> str:
    lines: list[str] = []
    for verdict in verdicts:
        form = verdict.form
        size = "1 field" if form.fields == 1 else f"{form.fields} fields"
        over = "" if form.fields <= MAX_FORM_FIELDS else f" (over the {MAX_FORM_FIELDS} we allow)"
        lines.append(
            f"{verdict.outcome:9} {', '.join(form.agents)}: {form.name.rpartition(':')[2]}"
            f" on {form.model}, {size}{over}"
        )
        if verdict.outcome == REFUSED:
            lines.append(f"          the provider said: {verdict.why}")
        elif verdict.outcome == NOT_ASKED:
            hint = HINTS.get(verdict.why or "", "The call failed before the form was judged.")
            lines.append(f"          {verdict.why}: {hint}")
    taken = sum(verdict.outcome == OK for verdict in verdicts)
    lines.append(f"{taken} of {len(verdicts)} forms taken by the provider.")
    return "\n".join(lines)


def passed(verdicts: Sequence[Verdict]) -> bool:
    return bool(verdicts) and all(verdict.outcome == OK for verdict in verdicts)


def main() -> int:
    key = os.environ.get("AF_ANTHROPIC_API_KEY")
    if not key:
        print(
            "No key. Run `make forms-live`, which reads it out of .env for this one command,"
            " or set AF_ANTHROPIC_API_KEY.",
            file=sys.stderr,
        )
        return 2
    specs = load_agent_specs()
    shown = forms(specs, load_output_models(tuple(specs)))
    client = client_for(SecretStr(key), timeout_s=DEFAULT_TIMEOUT_S)

    async def ask(model: str, schema: Mapping[str, JsonValue]) -> str | None:
        # The tool every run is offered goes with the form, as it does in a run.
        return await form_refusal(client, model=model, schema=schema, tools=(ESCALATE_SPEC,))

    verdicts = asyncio.run(check(shown, ask))
    print(report(verdicts))
    return 0 if passed(verdicts) else 1


if __name__ == "__main__":
    sys.exit(main())
