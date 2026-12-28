# Runtime, model layer, tools and policy

How one agent run works (SPEC 4.2 and 4.6, M2 in the plan): the model proposes, and
deterministic code decides what runs. Everything in `core/` here is pure: no network, no
database, no clock. The two pieces that touch the outside, the Anthropic adapter and the MCP
client, live under `integrations/`.

| Part | Where |
| --- | --- |
| Messages, `LLMProvider`, scripted fake, cost arithmetic | `core/llm/` |
| Tool definitions and the per-space registry | `core/domain/tool.py`, `core/tools/` |
| Policy engine | `core/policy/` |
| State machine, budgets, in-process runner | `core/runtime/` |
| Anthropic adapter and price table | `integrations/llm/anthropic/` |
| MCP client | `integrations/mcp_client/` |

These parts are pure and are tested without Temporal. How a workflow carries the commands out,
with the agent registry, delegation and approvals, is in [ORCHESTRATION.md](ORCHESTRATION.md).

## The loop

`AgentRuntime` is a state machine (PLAN G13, ADR 0001). It never does anything itself. It
returns a command, the caller carries it out and reports back with an observation.

```mermaid
stateDiagram-v2
  [*] --> PLAN: start(context)
  PLAN --> ACT: the model proposed tool calls
  ACT --> ACT: next call of the same reply
  ACT --> PLAN: results go back to the model (OBSERVE)
  PLAN --> PLAN: summary of older turns, or one correction of the answer
  PLAN --> DONE: answer fits the output model
  PLAN --> ESCALATED: model escalated or refused
  PLAN --> FAILED: bad answer twice, or the model call failed
  PLAN --> BUDGET_EXCEEDED
  ACT --> BUDGET_EXCEEDED
```

| Command | The caller must | Observation it returns |
| --- | --- | --- |
| `CallLLM` | send the request to the model, within `timeout_s` | `LLMReplied`, or `LLMFailed` after its own retries |
| `CallTool` | run the tool with the given arguments and idempotency key | `ToolReturned` (also for a tool that failed) |
| `RequestApproval` | show the payload to the owner and wait | `ApprovalResolved`: approved, rejected or expired |
| `Delegate` | run the delegated tasks side by side, as other agents of the space | `DelegationsReturned`, with how each ended |
| `Finish` | store the result; the run is over | none |

Each step also returns the audit events to write. The state is plain data and survives being
stored as JSON between steps, which is what a workflow does. The same observations always give
the same state, commands and audit events.

`core/runtime/local.py` carries out the commands in one process. It is used by tests, by the
smoke test and later by evals. It is not durable, so real tasks do not use it: they run as
Temporal workflows ([ORCHESTRATION.md](ORCHESTRATION.md)).

What the machine guarantees:

- A `CallTool` command exists only for a call the policy engine allowed, or that the owner
  approved after the engine asked. No other code path creates one.
- A `Delegate` command exists only for delegations the policy engine allowed. The tasks it
  starts never get more budget than the run has left, and what they spend counts as spent by
  the run ([ORCHESTRATION.md](ORCHESTRATION.md#delegation)).
- A tool that fails, a call that is denied and arguments that do not validate are answers the
  model receives. None of them ends the run.
- Tool output is cut to the tool's `max_output_chars`. Output written by other people is fenced
  with `core/untrusted.py`, the same fence the context builder uses. A caller may cut a large
  output itself and report the size and hash of the whole; the model is told the same either
  way.
- The final answer must fit the agent's output model. One correction is allowed, then the run
  fails with `invalid_output`.
- The model can stop and hand the task to the owner with the built-in tool `runtime.escalate`.
  A refusal by the model also ends the run as escalated.
- Reporting something the machine is not waiting for raises `ProtocolError`. An approval can
  only be answered with an approval decision for that same call.

Calls of one reply are handled one after the other, in the order the model gave them, and their
results go back together. Running independent calls in parallel can be added later without
changing the commands.

### Older turns are summarised

When the estimated prompt is larger than `compact_over_tokens` (60,000 by default), the machine
asks the model for a summary of the oldest turns and replaces them with it. The latest
`keep_recent_exchanges` exchanges (2 by default) stay word for word. A later summary includes
the earlier one. If the run is tainted, the summary is fenced like any untrusted text. A summary
that fails is skipped and not tried again, so a run cannot loop on summaries.

## Budgets

A task has four hard limits (SPEC 2.8). They are checked before every command.

| Budget | Counts | Stops the run when |
| --- | --- | --- |
| `max_steps` | Model calls and executed tool calls, including those of delegated tasks. A denied call is not a step. | steps used reach the limit |
| `max_tokens` | Every token of every model call: prompt, cached and output | tokens used reach the limit, or the next prompt cannot fit |
| `max_cost_usd` | Cost of every model call, computed here from the token counts | cost reaches the limit, or the next call might pass it |
| `timeout_s` | Time since the run started, as reported by the caller | the time is used up |

A run over budget ends with status `budget_exceeded` and a `BudgetExceeded` value naming the
budget, the limit and what was used. It is a result, not an exception. A model call that fails
after the run's time has run out is reported as the time budget, not as a failed call.

Tokens and cost include what delegated tasks spent: the budget of a task bounds everything
done on its behalf.

Two details keep the limits hard:

- Before a model call, the output it may produce is capped to what the token budget and the
  cost budget still allow. The cost cap assumes the whole prompt is billed at the dearest rate.
  If not even one output token fits, the call is not made.
- Every command carries the time that is left, so the caller never waits longer than the run may
  still take.

Limits of this design, stated plainly:

- The size of a prompt is estimated before the call (one token per three UTF-8 bytes) and
  measured after it. For text the estimate runs high. If the provider counts more than the
  estimate, the token or cost budget can be passed by the difference on that one call. The check
  after the call then stops the run.
- Time spent waiting for the owner's approval is not charged to the time budget. An approval has
  its own 24 hour limit (SPEC 4.6). Without this, any task that needs an approval would time
  out while waiting.

Cost is computed in `core/llm/pricing.py` from the token counts a provider reports. A model
without a price cannot be used: the run is refused before its first call.

## Tools

A `ToolDefinition` is written in this repository, next to the integration that serves the tool.
Besides the name, the description and the input model, it states:

| Field | Meaning |
| --- | --- |
| `risk` | `read`, `write` or `irreversible` |
| `external_effect` | The tool can pass data to someone outside: sending a message, calling a URL the model chose |
| `returns_untrusted` | The output holds text written by other people: an email, a web page, a file |
| `timeout_s`, `max_output_chars`, `idempotent` | Limits and whether a repeat is harmless |
| `argument_limits` | Which arguments are tied to a permission of the agent |

`external_effect` and `returns_untrusted` have no default. Whoever adds a tool has to decide
both.

An argument limit says, for example, that `mailbox_id` must be one of the agent's `mailboxes`,
or that every label must start with one of its `label_prefixes`. The allowed values belong to
the agent instance and come from the private configuration (PLAN G5), so the public spec never
holds a mailbox ID.

A `ToolRegistry` holds the tools of one space. A tool that is switched off is not registered,
so nothing can call it (ADR 0003). The model is shown only the tools the agent declares and
the space has registered, plus `runtime.escalate`.

## Policy

`core.policy.engine.decide` is a pure function. The first rule that applies decides, and its
name is recorded with the decision.

| Order | Rule | Decision | When |
| --- | --- | --- | --- |
| 1 | `space.agent` | deny | The agent belongs to another space than the run |
| 2 | `space.registry` | deny | The tool registry belongs to another space than the run |
| 3 | `tool.undeclared` | deny | The agent's spec does not list the tool |
| 4 | `tool.unregistered` | deny | The tool is not registered in this space |
| 5 | `taint.external_effect` | deny | The run is tainted and the tool is irreversible or has an external effect |
| 6 | `arguments.limit` | deny | An argument is outside what the agent's permissions allow |
| 7 | `risk.irreversible` | require approval | The tool is irreversible |
| 8 | `allow` | allow | None of the above |

### Taint (PLAN G7)

A run becomes tainted when it reads text written by other people. That happens when:

- its context includes untrusted memory,
- its brief was written by a run that was tainted,
- a tool with `returns_untrusted` answers,
- the caller marks a tool result as untrusted, or
- a task it delegated returns from a run that was tainted.

Taint never goes away. A tainted run cannot call a tool that is irreversible or has an
external effect, whatever the agent declares, and no approval is requested for such a call:
the rule sits before the approval rule. So an email cannot talk an agent into sending
something, even with the owner one click away from approving it.

The database records the same fact: `runs.tainted` can be set and never cleared, and the
episode of a tainted run must be untrusted ([DATABASE.md](DATABASE.md#taint)).

## Model layer

`LLMProvider` has one method, `complete(request) -> response`. Requests and responses are
provider-neutral: a system text, messages made of text, tool calls and tool results, the tools
on offer, an output limit and an optional JSON schema for the answer. `FakeLLMProvider` replies
from a script and is what every unit test uses (SPEC 6).

The Anthropic adapter (`integrations/llm/anthropic/`, PLAN G1):

- marks the system prompt and the tool definitions for prompt caching, since they are the same
  on every call of a run,
- sends the output schema as a JSON schema output format,
- sends tool names with `__` in place of `.`,
- turns API errors into a short kind and whether a retry can help. A used-up spend limit
  arrives as HTTP 429 like a rate limit, but waiting does not fix it, so it has its own kind
  (`spend_limit_reached`) and is not retried. The error keeps the status and the API's error
  codes. The API's own message is dropped, because it can repeat prompt text,
- does not retry by itself. Retrying belongs to the caller, so a workflow sees every attempt.

Prices are in `integrations/llm/anthropic/pricing.py`, read from the documentation on
2026-12-02, in USD per million tokens:

| Model | Input | Output | Cache write (5 min) | Cache read |
| --- | --- | --- | --- | --- |
| `claude-haiku-5-5`, prompt up to 100,000 tokens | 0.10 | 0.50 | 0.125 | 0.01 |
| `claude-haiku-5-5`, prompt over 100,000 tokens | 0.50 | 2.50 | 0.625 | 0.05 |
| `claude-sonnet-5-5` | 2 | 10 | 2.50 | 0.10 |
| `claude-opus-5-5` | 4 | 20 | 5 | 0.20 |

### Checked against the real API

Unit tests run the adapter against a stub of the API. The smoke test runs it against the API
itself: one synthetic task through the real runtime, where the model must call a tool, read
its result and answer in the required JSON form.

```sh
AF_ANTHROPIC_API_KEY=... make llm-smoke
```

It costs a fraction of a cent and is never part of CI. The same test can be started on GitHub,
for example from a phone: Actions, "LLM smoke test", "Run workflow". It reads the key from the
repository secret `AF_ANTHROPIC_API_KEY` and shows the result on the run page. The workflow has
no push or pull request trigger, so only someone with write access can start it and the key
never reaches code from a fork. If the call fails, the result names the kind of error, the
status and error code the API gave, and what to do.

**The forms are checked against it too.** An agent that answers with a form is held to it by
the API, which compiles the form before the model writes a word and refuses one it finds too
large with every request that carries it. The limit is not published, and a stub of the API
takes any form. On 2026-12-27 a form that had grown by four fields was refused that way, and
the agent that answered with it answered nothing until it was split in two
([TRAINER.md](TRAINER.md#why-there-are-two-readers)). Two things stand against a second time:

- A unit test counts the fields of every agent's form and allows 30
  (`MAX_FORM_FIELDS`, [integrations/llm/anthropic/provider.py](../integrations/llm/anthropic/provider.py)).
  That day the API took 35 and refused 36. The count is our own measure and not the API's.
- `make forms-live` sends every agent's form to the API, with the model the agent runs on and
  the tool every run carries, and says which it takes
  ([scripts/form_check.py](../scripts/form_check.py)). It reads the key of the personal space
  out of `.env` for that one command, sends one fixed sentence and no word of anyone's, and
  costs under a cent. For a form the API refuses it prints what the API said: this is the one
  place its message is shown, because nothing private went into the request.

```sh
make forms-live
```

It is never part of CI, for the reason the smoke test is not: the key. **A change to a form, or
to the model an agent runs on, is not merged before it has passed.**

Result of 2026-12-02, started from the workflow on `main`. Every run passed: two model calls,
one tool call, the right answer.

| Model | Prompt tokens, uncached | Written to cache | Read from cache | Output tokens | Cost (USD) |
| --- | --- | --- | --- | --- | --- |
| `claude-haiku-5-5` | 275 | 797 | 797 | 65 | 0.000168 |
| `claude-sonnet-5-5` | 275 | 797 | 797 | 65 | 0.003273 |
| `claude-opus-5-5` | 275 | 797 | 797 | 64 | 0.006525 |

What this shows: the request format is accepted, tool calls come back under our tool names, the
final answer is valid JSON for the output model, and prompt caching works (the first call wrote
the system prompt and the tool definitions to the cache, the second read them back). The cost
computed here matches the documented prices for those token counts.

What it does not show: how real API errors arrive (rate limits, a used-up spend limit, an
overloaded API are tested against the stub only), long prompts, Haiku's higher price above
100,000 prompt tokens, or any agent's real prompt and tools.

## MCP client

Every integration is an MCP server of one space's worker (ADR 0003). It runs as a child process
reached over stdin and stdout, or inside the worker itself, which is where the mail server runs
([MAIL_TOOLS.md](MAIL_TOOLS.md#where-the-tools-run)). `integrations/mcp_client/client.py` does
three things:

1. **Checks the server on start-up.** The tools it lists are compared with the definitions
   written in this repository. The server is refused if it offers a tool we do not define,
   lacks one we do, lists one twice, or describes other arguments (the JSON schemas must be
   equal). What a server says about its own safety is ignored.
2. **Calls tools** with the tool's timeout. A tool that reports an error, fails or does not
   answer in time gives an error output for the model. A server that is gone raises
   `ToolUnavailableError`, which the caller may retry. Non-text content is named and not
   passed on.
3. **Keeps secrets apart.** A child process gets only the environment in its configuration,
   plus PATH and the like. The worker's own variables, such as its database URL, are not
   passed on. `McpToolExecutor` belongs to one space and refuses servers and commands of the
   other.

A server inside the worker gets a connection for each call, made and ended by the task that
calls. A connection that cannot be made is a tool that cannot be reached, and is logged as
`mcp_connection_failed`. An answer that was already given stands if only the end of its
connection went wrong: saying the tool could not be reached would have it run again.

The executor checks the arguments against the input model again before the call. The tool
activity decides the policy again at that point
([ORCHESTRATION.md](ORCHESTRATION.md#tool-calls)).
