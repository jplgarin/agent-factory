# Orchestration: durable runs, delegation and approvals

How a task is carried out from start to end (SPEC 4.5 and 4.6, ADR 0001, M4 in the plan).
[RUNTIME.md](RUNTIME.md) describes the state machine that decides what an agent may do. This
page describes what carries those decisions out and keeps them across restarts.

| Part | Where |
| --- | --- |
| Agent registry, typed briefs | `core/orchestration/` |
| Delegation in the state machine and in the policy engine | `core/runtime/`, `core/policy/` |
| The workflow | `apps/worker/workflows.py` |
| The activities | `apps/worker/activities.py` |
| What a worker knows about its space | `apps/worker/catalog.py`, `apps/worker/assembly.py` |
| Runs, approvals and the tool journal in Postgres | `db/runs.py`, `db/approvals.py`, `db/tool_effects.py` |
| The agents | `agents/`, loaded by `apps/shared/agent_specs.py` |

How a task gets in, how an approval is decided, the run timeline, the command line and
pausing agents are in [GATEWAY.md](GATEWAY.md).

## A task is a workflow

Every task runs as one Temporal workflow, `AgentRun`, in its space's namespace and on its
space's task queue. The workflow's ID is the task's ID.

The workflow decides nothing about what an agent may do. It asks the state machine for the
next command, carries it out, and reports back what happened:

```mermaid
sequenceDiagram
  participant W as Workflow
  participant M as State machine (core)
  participant A as Activities
  participant DB as Postgres
  W->>A: begin_run
  A->>DB: task, run, context_assembled
  A-->>W: plan (agent, budget, price, context)
  loop until the run ends
    W->>M: start / step(observation)
    M-->>W: command + audit events
    W->>A: record_transition
    A->>DB: audit events, taint, status (once)
    A-->>W: is the agent paused?
    W->>A: carry out the command
    A-->>W: observation
  end
```

| Command | Carried out as |
| --- | --- |
| `CallLLM` | Activity `af.call_llm` |
| `CallTool` | Activity `af.call_tool` |
| `RequestApproval` | Activity `af.open_approval`, then a wait for the gateway's signal, at most 24 hours |
| `Delegate` | One child workflow per delegated task, awaited together |
| `Finish` | Nothing more: the transition that carries it was already recorded |

Two rules keep the record honest:

- **A transition is recorded before its command is carried out.** The policy decision for a
  tool call is in the audit log before the tool runs, and a run is marked as tainted in the
  database before its next command.
- **A transition is recorded once.** `runs.transition_seq` moves from `n - 1` to `n` in the
  same transaction as the transition's audit events. An activity that is repeated finds the
  counter already moved and writes nothing.

Recording a transition also answers whether the owner has paused the agent or its space. If
so, the workflow does not carry out the command: it asks the state machine to end the run
(`interrupt`), records that, and returns. The run ends as `escalated` with the reason `paused`
([GATEWAY.md](GATEWAY.md#pausing-the-kill-switch)).

Workflow code must be deterministic, because Temporal replays it from its history after a
restart. Time comes from `workflow.now()`, IDs from `workflow.uuid4()`, and the state machine
is pure. A test replays recorded histories against the current code.

### What a run is carried out with

`begin_run` returns a plan: the agent instance, the budget, the price of the agent's model
and the runtime settings. The plan is stored in the workflow's history, so a run that is
replayed next week uses the agent, budget and price of the day it began.

A run gets the budget it was asked to keep or its agent's own, whichever is smaller in each
part.

Two things cannot travel as data, because they are Python types: tool definitions and output
models. A workflow reads those from the worker's catalog (`apps/worker/catalog.py`), which is
fixed when the process starts. Changing a tool definition or an output model is therefore a
code change to a workflow, and needs the same care (ADR 0001, decision 10).

A run that cannot begin is recorded as failed with a fixed reason and never calls the model:

| Reason | Meaning |
| --- | --- |
| `unknown_agent` | No such agent runs in this space |
| `unknown_output_model` | The agent's output model is not in the catalog |
| `unknown_model_price` | The agent's model has no price |
| `config_error` | Profile, preferences or the agent's prompt are missing or invalid |
| `context_error` | The context does not fit its budget, or memory could not be searched |

### Activities and retries

Temporal runs an activity at least once. Each activity can be repeated without doing its work
twice.

| Activity | Safe to repeat because | Retried |
| --- | --- | --- |
| `af.begin_run` | Task and run are inserted once. Each assembly of the context is logged. | Until it succeeds |
| `af.record_transition` | `transition_seq` moves once | Until it succeeds |
| `af.call_llm` | A model call has no effect of its own. Its step is stored once. | 5 times, only for errors a retry can fix |
| `af.call_tool` | The tool journal, below | 3 times |
| `af.open_approval` | The approval is inserted once, under an ID the workflow chose | Until it succeeds |
| `af.expire_approval` | Expiring twice changes nothing | Until it succeeds |

Writes to our own database are repeated until they succeed, so a run is not lost because
Postgres was away. A write that can never succeed (a request for the other space, a transition
out of order) is raised as non-retryable and fails the workflow.

A model call gets what is left of the run's time budget, retries included. If the model
provider fails for good, the run ends as failed with the provider's kind of error, for example
`llm_unauthorized`. Only that kind enters the workflow's history, never the provider's message.

A repeated model call after a timeout can be billed twice by the provider while it is counted
once here. That cannot be avoided from this side.

## Tool calls

The tool activity trusts the workflow as little as it can.

1. **It decides the policy again.** The command has crossed the workflow's history by the
   time it runs. The activity runs the policy engine once more, and reads whether the run is
   tainted from the database, not from the command. A call it would not allow is not run: the
   refusal is logged as a `policy_decision` with `stage: activity` and the model is told.
2. **It runs an irreversible tool only against the owner's recorded approval.** See below.
3. **It goes through the journal.** `tool_effects` holds one entry per call, under the call's
   idempotency key (`<run id>:<step number>:<tool>`):

| What a repeated activity finds | What it does |
| --- | --- |
| No entry | Writes the intent, runs the tool, stores the answer |
| The answer | Returns the stored answer. The tool is not run again. |
| The intent, no answer, and the tool is `idempotent` | Runs the tool again |
| The intent, no answer, and the tool is not `idempotent` | Does not run it. The model is told the outcome of the earlier attempt is unknown (`outcome_unknown`). |

The last row is the honest answer to "did it happen?" when a worker died mid-call: nobody
knows, so the action is not repeated. Tools that can carry a key to their provider, such as
drafts in M5b, close that gap themselves (PLAN G12).

4. **It cuts large outputs before they travel.** An output is cut to the tool's
   `max_output_chars` inside the activity, and the size and hash of the whole go along. The
   model is told how much it was shown. Nothing larger than a tool's limit enters the
   workflow's history.

A step row is stored for every model call and tool call. It holds names, sizes, hashes, tokens,
cost and latency, and no content.

## Approvals

An irreversible tool needs the owner's approval (SPEC 2.4). The run stops and waits:

1. The state machine issues `RequestApproval` with exactly what the owner will be shown.
2. `af.open_approval` stores the approval as pending and announces it on the
   `ApprovalChannel`. The task's status becomes `waiting_approval`.
3. The workflow waits for the signal `resolve_approval`, at most 24 hours.
4. On an approving signal the state machine issues the tool call, marked as approved, and the
   tool activity checks the approval row before it runs anything.
5. With no signal in 24 hours the approval expires and the action does not run. The model is
   told and the run goes on. The wait is not charged to the run's time budget.

Who can do what:

| | Open | Let expire | Approve or reject |
| --- | --- | --- | --- |
| A worker's database role | yes | yes, pending only | **no** |
| The gateway's database role | no | no | yes, pending and not past its time |
| Anyone who can reach Temporal | | | can send the signal |

The last row is why the signal is not enough. A worker can reach Temporal, so a worker could
send the signal. What it cannot do is write the approval row: no role may update `approvals`,
and the function that records a decision can be called by the gateway's roles alone
([DATABASE.md](DATABASE.md#approvals)). The tool activity runs an approved call only if the row
says approved, for this run, this call, this tool and exactly these arguments. A signal without
the row runs nothing, and neither does an approval given for other arguments.

The workflow never reads the row to find a decision. If the gateway records a decision and its
signal is lost, the run keeps waiting and the approval ends as expired for the run: the action
does not happen. Sending the same decision again is harmless, so the gateway can simply repeat.

An `ApprovalChannel` only announces. Adding a channel later, such as a messaging app, cannot
add a way to approve: every decision still goes through the gateway. The channel of this
phase writes a log line, and the owner looks at pending approvals through the gateway
([GATEWAY.md](GATEWAY.md#approvals)).

A run that has read untrusted text is never offered this path: the policy engine denies an
irreversible tool to a tainted run before any approval is asked for
([RUNTIME.md](RUNTIME.md#taint-plan-g7)).

## Delegation

An agent hands work to another agent of its space with the built-in tool `runtime.delegate`.
It is offered only to agents whose spec lists agents in `can_delegate_to`, and its description
names them with what each does and returns.

A brief is typed: `objective`, `context`, `constraints`, `success_criteria`, an optional
`topic`, and `expected_output_schema`. The delegated agent starts from the brief alone.

The policy engine decides every delegation (`decide_delegation`). In order:

| Rule | Denies when |
| --- | --- |
| `space.agent`, `space.registry` | The agent or the registry belongs to another space |
| `delegation.unknown_agent` | The name is not an agent instance ID |
| `delegation.space` | The named agent belongs to another space |
| `delegation.undeclared` | The agent's spec does not list the target |
| `delegation.unknown_agent` | No such agent runs in this space |
| `delegation.depth` | The chain is as deep as it may get |
| `delegation.output_schema` | The output asked for is not what the target produces |

A delegation never needs approval. The delegated run has its own permissions and every tool
call it makes is decided on its own.

What holds for a delegated task:

- **Its own workflow.** A child workflow in the same namespace, with its own task row (origin
  `agent`, with its parent), run, steps and audit trail. Its ID follows from the delegating run
  and the call, so carrying out the same command twice names the same task.
- **Never more budget than is left.** Delegations of one reply start together. Each gets an
  equal part of what the delegating run has left in steps, tokens and cost, and never more than
  the target agent's own budget. Each may take as long as the delegating run has left. If a
  part would be empty, none of them starts.
- **What it spends is spent by the run that delegated.** A task's usage is the usage of
  everything done on its behalf, so the budget of the owner's task bounds the whole tree.
- **Its own permissions.** The command carries the brief, a budget and the place in the chain.
  The worker builds the delegated run from the registry, with the target agent's own
  permissions. Nothing of the delegating agent's is handed down, and nothing comes back up.
- **A depth limit.** A task the owner started is at depth 0. `max_delegation_depth` (default 2)
  is how deep the chain below an agent may go, and the strictest limit of every agent above a
  run applies to it. At the limit the tool is not offered.
- **Taint travels with the data, both ways.** A brief written by a tainted run starts the
  delegated run tainted. The result of a tainted run is fenced as untrusted text and taints the
  run that reads it (PLAN G7).
- **The same space.** A registry holds one space's agents and a worker serves one space's
  queue, so there is nothing to delegate to across spaces. The policy rule is a second check.

Delegated runs that waited for approvals side by side waited once: the longest wait is
credited to the delegating run's time budget, not the sum.

A delegating run keeps nothing in reserve. If the delegated tasks use up everything, the run
that delegated stops for its budget when they return. Their results are in their own task rows.

## Agents

An agent is a folder in `agents/` with a `spec.yaml` (SPEC 4.1, 4.5). Adding one needs the
folder, its prompt in the private configuration and, if it produces a new kind of answer, an
output model in the `agents` package. Nothing in `core/` changes.

| In the spec | Meaning |
| --- | --- |
| `id`, `description` | Its name, and what it does. Agents that may delegate to it read the description. |
| `spaces` | The spaces it runs in. One instance per space, `<id>.<space>` (PLAN G5). |
| `model`, `budgets` | Its model, and the most one task may spend |
| `system_prompt_path` | Its prompt, relative to the space's folder in the configuration |
| `tools` | The tools it may call |
| `output_schema` | The model its answer must fit, as `agents.<module>:<Class>` |
| `can_delegate_to`, `max_delegation_depth` | Who it may hand work to, and how deep |
| `owner_data` | How much of the owner it is shown: `full` (the default) is the space's whole profile and its memory, `name` is his name, languages and time zone and nothing else ([MEMORY.md](MEMORY.md#context)) |

What an agent may touch in one space, such as its mailbox IDs, is private and is not in the
spec. It is read from `spaces/<space>/agents.yaml` in the configuration directory.

Today there are two agents, the orchestrator of each space. Neither can delegate yet: the
first specialist, the email agent, arrives in M5b. The first tools exist since M5a-4a, the
mail tools that read ([MAIL_TOOLS.md](MAIL_TOOLS.md)), and no agent declares them yet.

## One worker per space

A worker process serves one space (ADR 0002). It holds only that space's things:

| | A worker has | It does not have |
| --- | --- | --- |
| Database | Its own space's role | The other space's role, the gateway's roles, the owner's |
| Model | Its own space's Anthropic key | The other space's key |
| Configuration | Its own space's folder, read-only | The other space's folder |
| Agents and tools | Its own space's catalog | Any agent or tool of the other space |
| Mailboxes | Its own space's access to them, for the sync and for the mail tools | The other space's access |
| Temporal | Its own space's namespace and queue | |

A request for the other space that reaches a worker is refused by every activity, and the
worker's database role could not write it anyway. Without a model key a worker still starts;
every task then fails at its first model call with `llm_not_configured`.

The gateway reads no private configuration and holds no model key. What it does hold is in
[GATEWAY.md](GATEWAY.md#who-is-calling).

## Limits

Temporal's limits, read from its documentation for self-hosted servers on 2026-12-02:

| Limit | Value | What keeps a run under it |
| --- | --- | --- |
| One payload | 2 MB (warning at 512 KB) | Tool outputs are cut to at most 200,000 characters in the activity. A model request over 1.5 MB is not sent: the run fails with `llm_request_too_large`. |
| History size | 50 MB (warning at 10 MB) | A model request travels through the history, so history grows with the tokens a run spends. The token budget bounds both. |
| History length | 51,200 events (warning at 10,240) | A step is about ten events, and `max_steps` bounds the steps. |

Known limits of this milestone:

- **A workflow ended from outside leaves its run open.** Terminating a workflow in Temporal
  stops it without a last transition. Its run and task stay as `running` in the database. The
  run that delegated to it is told and goes on.
- **The catalog must not change under a running workflow in a way that changes its
  decisions.** Runs are short, so in practice this means letting them finish before a deploy
  that changes tool definitions or agents.
- **The Temporal test servers are downloaded when the tests first run**, at the version the
  SDK chooses. They are a test-time download and are not pinned to a digest like the images.
- **Nothing writes memory items yet.** A finished run leaves an episode. Facts are first
  written by the email agent in M5b, which is where the run's taint is passed to the writer.

## Tests

| What | Where |
| --- | --- |
| Registry, briefs, delegation rules | `tests/unit/test_orchestration.py` |
| Delegation in the state machine: budgets, permissions, depth, taint, space | `tests/unit/test_delegation.py` |
| Who may decide an approval, recording once, the journal, the gateway's roles | `tests/db/test_orchestration.py` |
| Activities called again, as after a failure | `tests/db/workflows/test_activities.py` |
| Whole runs on a Temporal server | `tests/db/workflows/test_run_workflow.py` |
| Approvals, including the 24 hour expiry | `tests/db/workflows/test_approval_workflow.py` |
| Delegation as child workflows | `tests/db/workflows/test_delegation_workflow.py` |
| Pausing in running workflows | `tests/db/workflows/test_pause_workflow.py` |
| The stack: a task through the real workers | `tests/integration/test_stack.py` |

The workflow tests use the Temporal development server. The expiry test uses the test server
that jumps over waits, so it checks the real 24 hours. Both are downloaded on first use. Where
that is not possible the tests are skipped, except on CI, where a missing server is a failure.
