# Security: threat model

What this system protects, from whom, by what, and what is left. It is written for the
state of the code at the end of M7 on the owner's own machine: one user, two spaces,
nothing reachable from the internet.

Each claim points to the document that explains it and names its tests. Where something
is not protected, it says so.

## What is protected

1. **The owner's mail**: what is in it, and what is done to it or sent from it.
2. **The secrets**: the Google authorisations, the iCloud password, the Anthropic key,
   the gateway tokens, the backup passphrase.
3. **The wall between the two spaces**: nothing of `personal` reaches `synaption` or the
   other way.
4. **The record**: what the agents did, in a log that cannot be rewritten unnoticed.
5. **The owner's money**: what the model calls cost.

## The rule everything rests on

A model proposes and code decides. No model output is executed, followed or sent because
the model said so. Every tool call passes a policy that is a pure function with a fixed
order of rules ([RUNTIME.md](RUNTIME.md#policy)), and the agents that read mail hold no
tools at all: they answer with a typed verdict, and code applies it to the one message
they were given.

## Threats

### 1. A message that gives instructions (prompt injection)

Anyone can send the owner an email, so the text of every message is written by a
possible attacker. This is the main threat.

| What stands in the way | Where |
|---|---|
| The message is passed to the model fenced and labelled as untrusted text, never as instructions | [MAIL_TRIAGE.md](MAIL_TRIAGE.md#what-a-message-can-and-cannot-do) |
| The agent that reads a message has no tools and cannot delegate. Its answer is a small typed verdict (category, priority, a flag), checked by code | Same |
| A run that has read untrusted text is tainted for good, and a tainted run cannot call a tool with an external effect. The rule sits before the approval rule, so the owner is not even asked | [RUNTIME.md](RUNTIME.md#taint-plan-g7) |
| Taint follows the data through delegation and memory | [ORCHESTRATION.md](ORCHESTRATION.md#delegation), [MEMORY.md](MEMORY.md#provenance-and-trust) |
| No tool opens a link or fetches an address, and no code follows one found in a message. An attachment is never opened or run: its name and type are noted and nothing more. The code that handles mail talks to Google, Apple and Anthropic only | [MAIL_TOOLS.md](MAIL_TOOLS.md#the-tools) |
| No tool deletes mail | Same |
| A reply is a draft. Its recipient is taken by code from the message that is answered; the model cannot name one | [MAIL_TOOLS.md](MAIL_TOOLS.md#what-a-message-could-talk-an-agent-into) |
| Sending is not a tool. It is a command the owner types, for one draft, after being shown the recipient and the whole text under a seal; what is sent is what was shown. It is off until he switches it on | [MAIL_SENDING.md](MAIL_SENDING.md#what-keeps-a-send-to-what-the-owner-approved) |
| Shadow mode: every mailbox starts in it, and nothing in the mailbox is changed until the owner switches it off | [MAIL_TOOLS.md](MAIL_TOOLS.md#shadow-mode) |
| The Excel report writes every value from mail as text, never as a formula | [JOB_TRACKER.md](JOB_TRACKER.md#the-excel-report) |
| The model reads what the owner would see: the web page a mail program shows, without what the page hides from its reader and without characters nobody sees. A plain text that says something else than the page is read by nobody | [MAIL_TOOLS.md](MAIL_TOOLS.md#from-a-message-to-text) |
| The sender is shown as the address the message came from, worked out by code, before the name the sender chose. A name that shows another address is marked, for the model and for the owner | Same, `core/mail/sender.py` |
| The fence carries an id worked out from the text it holds, and only the closing tag with that id ends the data. What merely looks like the end of the fence does not carry it | [MEMORY.md](MEMORY.md#context), `core/untrusted.py` |
| A summary shown to the owner holds no address of a link, whatever the model wrote | [MAIL_TRIAGE.md](MAIL_TRIAGE.md#what-a-message-can-and-cannot-do) |
| The agent that writes replies is shown the owner's name, languages and time zone, and nothing else about him: no role, no fact of the profile, no memory. What it is not shown, no message can get out of it | Same, [REDTEAM.md](REDTEAM.md) |
| A message that reads like a notice about an account's security is labelled and left in the inbox, unread, whatever the model made of it and whatever the space's rules say | [MAIL_TRIAGE.md](MAIL_TRIAGE.md#what-is-done-with-a-sorted-message) |
| An employer's answer from where an application was never heard of marks the application for the owner to check, and so does job mail from a sender the provider could not confirm | [JOB_TRACKER.md](JOB_TRACKER.md#what-a-message-can-and-cannot-do) |
| What the mailbox's provider found out about a sender's address is read at the sync. A message whose address the provider could not confirm is left for the owner whatever the model answers: no rule is applied and no reply is drafted. A result the sender forged is not read, and a check that passed opens nothing | [MAIL_SYNC.md](MAIL_SYNC.md#who-really-sent-it) |
| Text read from the web, which is the pages behind a fact and the headlines of the news, reaches a model only fenced, in a tainted run of an agent with no tools whose answer is numbers. The feeds of the news are read by code from the addresses of the owner's file and no other, a feed is followed nowhere but to its own site, and no link found in one is opened | [FACTS.md](FACTS.md#what-a-page-can-do-to-the-owner), [NEWS.md](NEWS.md#what-a-feed-can-do-to-the-owner) |

The last eight came out of a red team on 2026-12-14. Before it, a message could show the
owner one thing and the model another in four ways that code now stops: a block of a web
page that is not displayed, a plain text that differs from the page, a text written in
characters that show as nothing, and a sender's name long enough to push the real
address out of everything that was shown. Attacks of this kind are kept in
`evals/mail/attacks.yaml`. `make eval` holds code to the ones it is meant to stop, with no
model: the hidden text of nine out of nine reaches no brief (one out of nine before).
`make redteam-live` runs the whole set on the real model and counts verdicts that were
steered, summaries that repeat what was planted and replies that do
([evals/mail/README.md](../evals/mail/README.md)).

**What is left.** A message can still make the model sort it wrongly: a phishing message
that gets itself marked important, or a real one marked as promotion and, outside shadow
mode, archived (never deleted; the owner can undo it). A message can influence the text
of a draft reply to itself, so a draft is to be read like a stranger's text before it is
sent, and it can make the summary of itself say what it likes in forty words without a
link: a telephone number, a deadline, a lie. A summary is a model's words about a
stranger's message and is to be read as that. Text in the colour of its background is
not recognised as hidden. A borrowed address is caught only where its domain publishes
how its mail is recognised: for a domain that publishes nothing the provider has no
verdict, and the sender line is what the sender wrote. The list of job applications goes by what a message says, so a
message that claims to be an employer's answer can change how an application stands
until the owner looks. Where it comes out of nowhere the application is marked for him,
and a message made to come from the right place is not
([JOB_TRACKER.md](JOB_TRACKER.md#what-a-message-can-and-cannot-do)).
A headline of the news is an outlet's own words on the owner's telephone: one
plain line with no address in it, and still whatever the outlet, or whoever broke into it,
chose to write ([NEWS.md](NEWS.md#what-a-feed-can-do-to-the-owner)).
The evaluation sets measure all of this and do not prove it away.

### 2. A secret leaks

| Secret | What limits the damage |
|---|---|
| Google authorisation (refresh token) | Sealed in the database with a key only that space's worker holds; bound to its space, table and row. The gateway has no key and no grant on the table. Never logged ([MAILBOXES.md](MAILBOXES.md#secrets-in-the-database)) |
| iCloud app-specific password | In `.env`, given only to that space's worker. Works for mail only and can be withdrawn at Apple at any time |
| Anthropic key | One per space, in `.env`. Can be revoked in the console. The daily caps bound what a run of this system spends, not what a thief spends |
| The keys the markets are read with | Three free ones, in `.env`, given to the personal space's worker only. They open price lists and nothing of the owner's. They travel in the address of a request, so no address of that kind is logged, recorded or returned ([MARKETS.md](MARKETS.md#what-a-source-can-do-to-the-owner)) |
| Gateway tokens | One per space, compared in constant time. The gateway listens on the machine itself only ([GATEWAY.md](GATEWAY.md#who-is-calling)) |
| Backup passphrase | Backups are sealed with scrypt and AES-256-GCM; a backup without the passphrase is noise ([BACKUP.md](BACKUP.md#how-a-file-is-sealed)) |

The repository is public and holds none of these. Private data lives in a separate
private configuration; CI scans the full history for secrets on every change, and a test
refuses whole email addresses outside reserved example domains. Logs carry IDs, counts
and outcomes, not text from mail; tracebacks are logged without local variables and
database errors without values. The messages of the exceptions this code raises were
read through on 2026-12-14: they carry names, IDs, counts and paths in the
configuration, and none carries text of a message, a tool's output or a model's answer.

**What is left.** `.env` is a plain file on the owner's machine. Whoever can read that
file, or the Docker socket, has everything: this system does not defend against an
attacker who already controls the machine or the owner's account on it. A backup holds a
sealed copy of `.env`, so the passphrase is worth as much as all the other secrets
together. The Google scope (`gmail.modify`) allows sending and trashing; no narrower
scope allows labelling, so that limit is held by this code and not by Google (PLAN G9).

### 3. One space reaches the other

| What stands in the way | Where |
|---|---|
| One database role per space, with row-level security forced on every table, also for the tables' owner | [ADR 0002](adr/0002-rls-and-space-isolation.md), [DATABASE.md](DATABASE.md) |
| One worker process, one Temporal namespace, one mailbox key, one model key and one gateway token per space | [ORCHESTRATION.md](ORCHESTRATION.md#one-worker-per-space) |
| The policy denies an agent or a tool registry of another space before anything else | [RUNTIME.md](RUNTIME.md#policy) |
| Delegation stays inside a space | [ORCHESTRATION.md](ORCHESTRATION.md#delegation) |

`tests/db/test_isolation.py` tries to cross from each role.

**What is left.** Both spaces run on one machine, one Postgres and one Temporal server,
under one operating system user. The wall is against a mistake or a talked-into agent,
not against someone with the machine. Redis holds no content and no secrets (PLAN G22).

### 4. Runaway cost

| What stands in the way | Where |
|---|---|
| Every run has a budget of steps, tokens, cost and time, counted from what is recorded and enforced by code | [RUNTIME.md](RUNTIME.md#budgets) |
| A cap on how many messages are sorted in one start and in one day, for each mailbox | [MAIL_TRIAGE.md](MAIL_TRIAGE.md#which-messages) |
| A message is claimed before it is read, so no message is paid for twice | Same |
| Pause, for an agent or a space | [RUNBOOK.md](RUNBOOK.md#stop-the-agents-now) |

**What is left.** The caps are this system's own. A spending limit set in the Anthropic
console is the one that holds whatever this code does, and it is the owner's to set.

### 5. The record is changed

Every decision, tool call, approval and result is an entry in a per-space log in which
each entry carries the hash of the one before. No application role can change or delete
an entry. `make audit-check` recomputes both logs, and each backup writes down where
each log ends in a file outside the database, which is what shows a log rewritten by
someone with full rights over the database ([AUDIT.md](AUDIT.md)).

**What is left.** Someone who controls both the database and the backup folder can
rewrite both. Keeping a copy of the backup folder elsewhere is what closes that
([AUDIT.md](AUDIT.md#what-this-does-not-protect-against)).

### 6. Someone reaches the stack from the same machine

Two things on the machine take orders: the gateway, and Temporal.

**The gateway** asks every caller for the token of a space. Whoever has it can submit
tasks, decide approvals and order the send of a draft of that space.

**Temporal asks nobody who they are.** Whoever reaches it can read the history of every
workflow, which holds the brief of each run and so the message it read, for 7 days. And
it can start any workflow of either space: a run of an agent, a reading of a mailbox,
the showing of a draft with its seal, the send of a draft.

A red team of this code on 2026-12-14 found that the second was open. Temporal and its
web page were published on `127.0.0.1`, so any program on the machine could reach them,
and so could a web page in the owner's browser that got it to call `127.0.0.1`. And a
worker sent a draft for whoever started the workflow and named the draft's seal, which
the worker itself hands to anyone who asks to be shown the draft. With sending switched
on, that was a send the owner never ordered. What stands in the way now:

| What | Where |
|---|---|
| `make up` publishes the gateway and nothing else. The database, Redis and Temporal answer the containers of the stack only, and Temporal's web page is not part of it | `infra/docker-compose.yml`, `tests/unit/test_compose_ports.py` |
| A worker sends nothing without the owner's order, and the order is a row only the space's gateway role can write. It is for one draft under one seal, stands for five minutes and is used once. A workflow that says "send" is believed by nobody | [MAIL_SENDING.md](MAIL_SENDING.md#who-sends), migration `0018` |
| An approval was already safe in this way: the tool activity reads the decision the gateway's role recorded, and not the signal | [ORCHESTRATION.md](ORCHESTRATION.md#approvals) |
| A worker changes nothing in the owner's brain without his order, written by the space's gateway role in the same way: for one request, by a hash over all of it, for five minutes, used once. A workflow that says "keep this line" is believed by nobody | [BRAIN.md](BRAIN.md#the-path-of-one-line), migration `0032`, `tests/db/test_brain.py` |
| A run started from outside the gateway gets no more than the agent's own budget, and no agent has a tool | [RUNTIME.md](RUNTIME.md#budgets) |

There is no public address, no webhook and no page for Google to call back: the Google
authorisation uses a loopback address on the owner's machine
([ADR 0007](adr/0007-private-network-and-oauth.md)).

**What is left.** `make up-debug` publishes Temporal again, for developing and for the
tests against the built stack: while it is up, what is written above about reading
histories and starting workflows holds, except for the send and for a change to the
brain. Reading is not stopped: a workflow that asks to be shown the owner's brain is
answered, as one that asks for a draft is. Inside the stack, every
container can reach Temporal, so a worker of one space could start a workflow of the
other or read its histories: the two namespaces are no wall against code that runs in a
worker, only against a mistake. Whoever can run `docker` on the machine has everything.
The gateway reads a request's body before it knows who is calling
([GATEWAY.md](GATEWAY.md#limits)); a limit in front of it belongs to the first
deployment.

### 7. Data kept longer than needed

Text that came from mail is cleared after 30 days by a database role that can do nothing
else; expired memory and ended authorisations are deleted ([RETENTION.md](RETENTION.md)).
The whole text of a message is never stored: it is read from the mailbox when needed.

**What is left.** The copy of each mailbox (sender, subject, first words) is kept while
the message exists, and after it is archived, because the list of job applications is
built from it. Backups keep everything for 30 more days. Anthropic receives the text of
each message that is sorted or read; what it keeps is governed by its terms, not by this
code.

### 8. Loss

A dead worker loses nothing and repeats nothing that must not be repeated
([DURABILITY.md](DURABILITY.md)). A lost disk is what backups are for; the drill proves
the latest one restores ([BACKUP.md](BACKUP.md#the-drill)).

**What is left.** Backups are made when the owner runs `make backup` or schedules it,
and sit on the same machine unless he copies the folder elsewhere.

### 9. The software this is built from

Container images are pinned by digest and GitHub Actions by commit. Python dependencies
are locked. The application containers run as an unprivileged user, read-only, with all
capabilities dropped. Dependabot proposes updates and the owner merges them.

**What is left.** A pinned dependency that is itself malicious or vulnerable. Nothing
here scans images or dependencies for known vulnerabilities.

### 10. Somebody writes to the bot

A bot can be written to by anybody who finds its name, and since
[ADR 0008](adr/0008-listening-to-the-owner.md) what is written to it can be read.

| What stands in the way | Where |
|---|---|
| Only the owner's own account, in its private chat with the bot, is listened to. The rest is dropped with no answer and no trace of what it said | [CONVERSATION.md](CONVERSATION.md#who-is-listened-to) |
| Code compares the whole message with a short list of words. A sentence is read by a model only if the owner switched that on, and that model has no tools and can only name a word of the same list | [CONVERSATION.md](CONVERSATION.md#a-sentence) |
| Every word of the list reads and changes nothing, and answers only with what the channel carries already | Same |
| A forwarded message is not his words, and a message older than 15 minutes is not acted on | [CONVERSATION.md](CONVERSATION.md#the-path-of-one-message) |
| The worker asks the provider. Nothing listens on the internet | [ADR 0008](adr/0008-listening-to-the-owner.md) |
| A hundred messages in any 24 hours, and an answer is said once | [CONVERSATION.md](CONVERSATION.md#limits) |
| What the owner tells his trainer is the one thing over the channel that writes, and it writes only in the trainer's own tables. A test lists what its code may import | [TRAINER.md](TRAINER.md#the-one-thing-that-is-new), [ADR 0009](adr/0009-the-trainer-writes.md) |
| The model that reads a sentence for the trainer has no tools and answers with a form that has no field for free text. Code checks each number and decides what is kept | [TRAINER.md](TRAINER.md#the-path-of-one-message) |
| What adds to what the trainer knows is kept at once. What replaces it or takes a limit away waits for the owner's yes | [TRAINER.md](TRAINER.md#the-one-thing-that-is-new) |
| What the trainer keeps is sealed with the space's key and bound to its row. His words to it are emptied from the record and its answers are not written there | [TRAINER.md](TRAINER.md#what-is-kept-and-how) |
| The word `brain` shows the lines of his brain and changes nothing. No line is kept through the bot: a line is typed at the terminal, with the space's gateway token | [BRAIN.md](BRAIN.md#seeing-it), [ADR 0010](adr/0010-the-brain.md) |

**What is left.** Whoever writes from the owner's account is taken for him: his unlocked
telephone in somebody's hand, or his Telegram account taken over. That gets them what the
history of the chat shows already and, if the owner switched files on, the report of his
job applications, and with a brain switched on the lines of his brain, which is why
nothing that changes anything can be asked for through the channel. Whoever holds the bot's token can read what he
writes to the bot, and can write to him as his assistant, which was so before. Another
reader of the bot shows in the worker's log as a refusal that names the danger; nothing
tells the owner on his telephone yet.

## Before this runs anywhere but the owner's machine

In order: a private network and TLS in front of the gateway (ADR 0007); a limit on the
size of a request; authentication for Temporal, so that the containers of one space
cannot reach the other's workflows; secrets from a secret manager instead of a file; backups copied off the
machine automatically; and a spending limit at the model provider.

## Reporting a problem

This is a personal project with one user. If you find a weakness in the code, open an
issue on the repository without details that would help someone exploit it, or write to
the owner through his GitHub profile.
