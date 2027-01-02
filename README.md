# agent-factory

A private, self-hosted multi-agent system: orchestration, memory and delegation. Agents work for one
person across two isolated spaces (`personal` and `synaption`). The model proposes actions;
deterministic code validates, authorizes, audits and executes them.

This repository is public and contains code, docs and synthetic examples only. Real configuration
lives in a separate private repository loaded through `AF_CONFIG_DIR`.

**Status:** the foundation is being built. Done so far: M0 (repository, tooling, local stack), M1
(database, space isolation, audit chain), M2 (model layer, runtime, tools, policy), M3 (memory,
context builder) and M4 (durable runs as Temporal workflows, delegation between agents,
approvals, and the gateway: tasks, approvals, run timeline and pausing over an API and the `af`
command). A task now goes in through the gateway, runs in its space's worker with every step
recorded, and can be read back. M5a is under way: each space's mailboxes, encryption of stored
secrets, the authorisation of a Google mailbox, and a copy of each mailbox's inbox and sent
mail kept up to date every five minutes, for Gmail and for iCloud Mail over IMAP
([docs/MAIL_SYNC.md](docs/MAIL_SYNC.md)). Both have run against a real mailbox. The tools
an agent reads mail with exist too: search, read one message, list the labels
([docs/MAIL_TOOLS.md](docs/MAIL_TOOLS.md)). So do the tools that file a message: mark it as
read, label it, take it out of the inbox. And one that writes a reply into a mailbox's
drafts: the model gives the text, and code decides who it goes to. Every mailbox is in
shadow mode, where these record what they would do and change nothing, until its owner
switches that off. No tool deletes or sends. Sending is the owner's alone: a command shows
him a draft, who it goes to and all of what it says, and sends it when he says so
([docs/MAIL_SENDING.md](docs/MAIL_SENDING.md)). The email agent sorts the new
mail of a mailbox its owner switched sorting on for: it is handed one message, holds no
tool, and answers with a verdict that code stores
([docs/MAIL_TRIAGE.md](docs/MAIL_TRIAGE.md)). Code then applies the space's rules to what
was sorted: a label, and for mail nobody waits for an answer to, marking as read or
taking out of the inbox. A second agent, also without tools, drafts a reply to mail whose
sender expects one: code addresses it and puts it among the drafts, and only the owner
sends. `af digest` shows the owner a day of his mail, with what needs him first, and
`af mail shadow` what was recorded in shadow mode and not done. How well the model sorts
is measured on forty synthetic messages per space (`make eval-live`,
[the first run](docs/MAIL_TRIAGE.md#measuring-it)).

The first use of all of it is a **job applications tracker** in the personal space
([docs/JOB_TRACKER.md](docs/JOB_TRACKER.md)): code picks out the mail that may be about an
application, a third agent without tools reads each message, and code links the messages
into applications and works out how each one stands. The record is also written as an
Excel file into a folder of the owner's computer, with every text out of mail stored as
text and no formula in it. The two orchestrators have nobody to delegate
to yet.

Each space can also **tell its owner things** where he is, through a channel of its own
([docs/MESSAGING.md](docs/MESSAGING.md)): a Telegram bot today, WhatsApp next. The first
thing it says is a morning brief of what his mail did, which is counts and the system's
own words and carries no address, no subject and nothing a model wrote. No agent has a
tool that reaches the channel, and the system still has no public surface.
The owner can **write to the bot** and be answered ([docs/CONVERSATION.md](docs/CONVERSATION.md)):
one word out of a short list, compared by code, each of which reads and changes nothing.
Only his own account is listened to, and the worker asks Telegram for it, so nothing calls
this machine. If he switches it on, a sentence is read by a model with no tools that can
only name one of the same words.

One of those words reaches a **personal trainer** ([docs/TRAINER.md](docs/TRAINER.md)), the
one part of the conversation that writes. He tells it his goal, his shifts, what hurts and
his weight. A model with no tools turns a sentence into a form of numbers and fixed words,
and code checks it, decides what is kept and what waits for his yes, and seals it with the
space's key. It writes in its own tables and can reach nothing else
([ADR 0009](docs/adr/0009-the-trainer-writes.md)). From what it knows of him, code makes the
plan of his cycle and the session of each day, lifting first and then aerobic work and
stretching, every rule resting on a named source or said to be ours. Days with no lifting
can hold aerobic work of their own, if he says how long he has. He reports the sets and the
aerobic work he does, and the plan rises by that record and by nothing else. It is worked
out each time and never stored, so when his shifts change he says so once. When he cannot
train on a day, code finds another one for that session and moves it if he says yes.

Each space has a **brain** ([docs/BRAIN.md](docs/BRAIN.md),
[ADR 0010](docs/adr/0010-the-brain.md)): what the owner told his agents to keep in mind,
one line at a time and in his own words. He types a line at his terminal, code checks it
(one line, no link, nothing that looks like a key or a card), and what passes is sealed
with the space's key. No model writes a line, and a worker changes nothing without an
order the gateway's own database role wrote for that request. He sees his lines with
`af brain` or by writing `cerebro` to the bot. The two agents of his mail are given the
lines of their own work when a run begins, with their instructions and never with the
message they read: the sorter facts about him and how he wants his mail sorted, the
writer how he wants replies written and nothing about him. A line changes how the work
is done and is never a permission. The record of each run names the lines it was given.

Through the day it can also tell him **something worth knowing**
([docs/FACTS.md](docs/FACTS.md)). A model proposes a fact and the story behind it, code
looks it up on the web, and each sentence is told only if three sources that do not depend
on one another state it. Which
sources are independent is decided by code, and nothing a page says is ever in a message.

And it can tell him **the news of the day** from the outlets he chose
([docs/NEWS.md](docs/NEWS.md)). Code reads the feeds those outlets publish, a model says
only which headlines of different outlets are the same story, and code tells the stories
most of them report, each in an outlet's own headline with the names of those that carry
it. No model writes a line of it.

On the morning after each trading day it can tell him **how the markets closed**
([docs/MARKETS.md](docs/MARKETS.md)): the main indices, gold, oil, currencies and bitcoin.
No model has a part in it. Each figure is official or was checked against a second source,
says which, and is not told when the two disagree.

`af spend` says **what the agents cost**, by the day, by the month and by agent
([docs/SPEND.md](docs/SPEND.md)). Nothing is stored for it: every model call already
records its cost and the run it belongs to, so the bill is that record read back. Small
amounts are written out in full rather than rounded, because a cheap model's real
spending would otherwise read as nothing. See
[docs/PLAN.md](docs/PLAN.md) for the milestones and [docs/adr/](docs/adr/) for the accepted
decisions. [docs/SPEC.md](docs/SPEC.md) is the source of truth.

## Architecture

```mermaid
flowchart LR
  you[You, over Tailscale] -->|bearer token, TLS| gw[Gateway<br/>FastAPI]
  gw --> pg[(Postgres 16<br/>+ pgvector)]
  gw --> t[Temporal]
  t --> wp[Worker: personal]
  t --> ws[Worker: synaption]
  wp --> pg
  ws --> pg
  wp --> r[(Redis)]
  ws --> r
```

One worker process per space, each with its own Temporal namespace and task queue (ADR 0001), its
own database role under row-level security (ADR 0002), its own model key and its own folder of
the private configuration. The gateway has database roles of its own: only they can record the
owner's decision on an approval or pause an agent. Every request to it carries the token of one
space and acts in that space only. Every published port binds `127.0.0.1` (ADR 0007).

## Quick start

Requires Docker with Compose v2.20+, [uv](https://docs.astral.sh/uv/) and GNU make.
[docs/FIRST_RUN.md](docs/FIRST_RUN.md) goes through a first set-up on your own machine, with what
can go wrong and how each thing shows itself.

```sh
make setup   # dependencies, git hooks, .env with random local passwords
make up      # build and start the stack, wait until every service is healthy
curl -s http://127.0.0.1:8000/readyz
make down
```

`make up` publishes one port on the machine, the gateway's, and the gateway asks for a token.
The database, Redis and Temporal answer the stack's own containers only. `make up-debug`
publishes those too, with Temporal's web page at http://127.0.0.1:8080, and is what
`make test-integration` needs. It is for developing, not for a machine that runs your mail
day to day ([docs/SECURITY.md](docs/SECURITY.md#6-someone-reaches-the-stack-from-the-same-machine)).

With the stack up, `af` talks to the gateway. `make env` wrote a token per space into `.env`:

```sh
export AF_GATEWAY_TOKEN_PERSONAL=$(grep '^AF_GATEWAY_TOKEN_PERSONAL=' .env | cut -d= -f2)
uv run af --space personal tasks submit orchestrator_personal "Say hello."
uv run af --space personal tasks show <task id>
uv run af --space personal approvals list
uv run af --space personal pause      # the kill switch for the space
uv run af --space personal mailboxes  # how each mailbox and its sync are doing
```

Without a model key in `.env` the task ends at its first model call with `llm_not_configured`.

## Development

| Target | What it does |
| --- | --- |
| `make lint` | Ruff lint and format check |
| `make typecheck` | Pyright, strict on `core/` |
| `make test` | Unit, database and workflow tests with coverage (needs Docker; downloads Temporal's test servers once) |
| `make test-integration` | Tests against the running stack |
| `make migrate` | Create or update database roles, apply migrations |
| `make eval` | Check the synthetic evaluation sets and measure what is code, the attacks included: what code is meant to stop, it stops. `make eval-live` asks the real model, `make redteam-live` runs the attacks on it ([docs/REDTEAM.md](docs/REDTEAM.md)), and `make trainer-live` counts how well what is written to the trainer is read ([docs/TRAINER.md](docs/TRAINER.md#how-well-he-is-read)) |
| `make backup` | Seal a dump of the database, `.env` and the private configuration into your backup folder. `make backup-drill` restores the latest into a scratch database and checks it ([docs/BACKUP.md](docs/BACKUP.md)) |
| `make llm-smoke` | One live model call through the runtime (needs `AF_ANTHROPIC_API_KEY`) |
| `make forms-live` | Ask the real provider whether it takes the form every agent answers with. Run it before merging a change to a form: no test that fakes the provider can say this ([docs/RUNTIME.md](docs/RUNTIME.md#checked-against-the-real-api)) |
| `make stats` | Memory and CPU per container |

Schema, roles and the audit chain: [docs/DATABASE.md](docs/DATABASE.md). Memory, embeddings and the
context builder: [docs/MEMORY.md](docs/MEMORY.md). The agent loop, budgets, tools, policy, the
model layer and the MCP client: [docs/RUNTIME.md](docs/RUNTIME.md). Workflows, delegation,
approvals and the agents: [docs/ORCHESTRATION.md](docs/ORCHESTRATION.md). The gateway's API,
its tokens, the `af` command and pausing: [docs/GATEWAY.md](docs/GATEWAY.md). Mailboxes,
stored secrets, authorising a Google mailbox and giving an iCloud mailbox its password:
[docs/MAILBOXES.md](docs/MAILBOXES.md), with Google's rules in
[docs/GOOGLE_OAUTH.md](docs/GOOGLE_OAUTH.md).

Running it: [docs/RUNBOOK.md](docs/RUNBOOK.md) says what to do in each situation, from stopping
the agents to replacing a secret or the machine. What it protects, by what, and what is left:
[docs/SECURITY.md](docs/SECURITY.md), and what an attack on it found: [docs/REDTEAM.md](docs/REDTEAM.md). Retention, backups, the audit log's checks and what
happens when a worker dies: [docs/RETENTION.md](docs/RETENTION.md),
[docs/BACKUP.md](docs/BACKUP.md), [docs/AUDIT.md](docs/AUDIT.md),
[docs/DURABILITY.md](docs/DURABILITY.md).

Agents live in `agents/`, one folder each with a `spec.yaml`.

`core/` may import only the standard library and pydantic; a unit test enforces it. Vendor code goes
under `integrations/`, processes under `apps/`.

## How this is built

I design and build this project working with an AI assistant (Claude, from Anthropic) every day.
It helps me plan, write code, tests and documentation, and check them. I decide what gets built.
Every change goes through a pull request that I open, check against the CI and merge myself.
Commits carry my name because I answer for what is in them.

## License

MIT
