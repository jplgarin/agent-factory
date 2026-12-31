# config.example

Fully synthetic example of the private configuration that Agent Factory loads from `AF_CONFIG_DIR`.
Every name, address and preference here is invented. Addresses use reserved example domains
(RFC 2606), and a test fails if any other domain appears.

Your real configuration lives in a separate private repository. Point `AF_CONFIG_DIR_HOST` in `.env`
at it. Docker Compose gives each worker its own space's folder, read-only, and nothing else: the
personal worker cannot read the synaption folder, and the gateway reads none of it.

```text
config.example/
└── spaces/
    ├── personal/
    │   ├── mailboxes.yaml      # the mailboxes of this space
    │   ├── profile.yaml        # who the agents work for, in this space
    │   ├── preferences.yaml    # how they should do their work
    │   ├── prompts/
    │   │   └── orchestrator.md # the system prompt of each agent that runs in this space
    │   └── agents.yaml         # optional: what each agent may touch in this space
    └── synaption/
        ├── mailboxes.yaml
        ├── profile.yaml
        ├── preferences.yaml
        └── prompts/
            └── orchestrator.md
```

## Profile and preferences

Both files are read every time an agent's context is built and are never copied into the database.
The audit log records the SHA-256 of each file, so every run states which version it used.
Unknown keys are rejected. `apps/shared/space_config.py` loads them; the schemas are
`SpaceProfile` and `Preferences` in `core/context/documents.py`.

`profile.yaml`: stable facts about you in this space.

| Key | Required | Meaning |
| --- | --- | --- |
| `name` | yes | Your name. |
| `role` | no | Your role in this space. Not shown to the agent that writes replies. |
| `languages` | yes | Language tags you write in, for example `[en, es]`. |
| `timezone` | yes | IANA time zone, for example `Europe/Madrid`. |
| `facts` | no | Up to 50 one-line facts the agents should always know. The agent that writes replies is not shown them: what it writes is meant for someone else (docs/MAIL_TRIAGE.md). |

`preferences.yaml`: how you want things done.

| Key | Required | Meaning |
| --- | --- | --- |
| `style` | no | Up to 30 named settings, for example `reply_tone: formal`. |
| `rules` | no | Up to 50 one-line standing rules. |

## Mailboxes

`mailboxes.yaml` lists the mailboxes of the space whose folder it is in. Agents, tools and the
audit log name a mailbox by its `id`. The address stays in this file.

| Key | Required | Meaning |
| --- | --- | --- |
| `id` | yes | Lowercase letters, digits and `_`, for example `personal_gmail`. |
| `provider` | yes | `gmail` (also for Google Workspace) or `icloud`. |
| `address` | yes | The mailbox's own address. An authorisation by any other account is refused. |

A space without the file has no mailboxes. `apps/shared/mailboxes.py` loads it.

## Prompts

An agent's system prompt is a file in the folder of each space the agent runs in. The agent's
spec in `agents/<agent>/spec.yaml` names it with `system_prompt_path`, relative to the space's
folder: `prompts/orchestrator.md` is read from `spaces/personal/prompts/orchestrator.md` for the
personal orchestrator. A run cannot begin without its prompt. The audit log records the SHA-256
of the prompt each run used.

Every agent in `agents/` needs its prompt in every space it lists. Today that is three
files per space: `prompts/orchestrator.md`, `prompts/email.md` and
`prompts/email_writer.md`. The email agent sorts mail that other people wrote, and the
email writer drafts replies to it. Their prompts say how to judge a message and how the
owner writes. What they may do is not in a prompt: they hold no tools
(docs/MAIL_TRIAGE.md).

## Mail rules

What is done with a message the email agent has sorted is the space's choice. Without a
file the space has the rules this system ships with (docs/MAIL_TRIAGE.md). To state its
own, a space has `mail_rules.yaml` next to its `mailboxes.yaml`:

```yaml
archive: [newsletters, promotions]   # leave the inbox, if the priority is low enough
archive_up_to_priority: 2
mark_read: [notifications]          # marked as read, if the priority is low enough
mark_read_up_to_priority: 3
draft_from_priority: 3               # draft a reply where one is expected; null: never
```

Only categories of the space can be named, and never `important`.

## Job tracker

The personal space can track the owner's job applications from his mail. It is off unless
a file `job_tracker.yaml`, next to `mailboxes.yaml`, says `enabled: true`
(docs/JOB_TRACKER.md). The job reader needs its prompt too: `prompts/job_reader.md`.
The Excel report of the applications is written into the folder that
`AF_REPORTS_DIR_HOST` names in `.env`. That folder is not part of this configuration and
belongs in no repository.

## Telling you things

A space tells its owner what his mail did through a channel of its own, which is off
unless a file `messaging.yaml`, next to `mailboxes.yaml`, says `enabled: true`
(docs/MESSAGING.md). It holds the channel, where the messages go, and the hour of the
morning brief. The token that opens the channel is a secret and is not here: it is
`AF_TELEGRAM_TOKEN_<SPACE>` in `.env`.

The brief says how much mail of each kind there was. With `senders: true` in that file it
also says who wrote what is urgent or waits for a reply: a name and a site, never a subject.
Whoever carries the message can read that, so it is off until the owner turns it on.

Like a mailbox, a channel starts in shadow mode: the message is built and recorded and
carried nowhere, and `af brief sent` shows what would have been sent.

## Writing to the bot

A space reads what you write to its bot only if a file `conversation.yaml`, next to
`messaging.yaml`, says `enabled: true` (docs/CONVERSATION.md). Only the account that
`messaging.yaml` names in `to` is listened to. What you can ask for is a short list of
words, each of which reads and changes nothing, and no model reads what you write.

It has a shadow mode of its own: the answer is built and recorded and not sent, and
`af brief sent` shows it. With `files: true` the word `jobs` is answered with the Excel
report of your applications as a file. With `sentences: true` a message that is not one
of the words is read by a model that can only name one of them, and that agent needs its
prompt, `prompts/message_reader.md`. Both are off until you turn them on.

## Facts through the day

The personal space can tell its owner a few things worth knowing each day. It is off
unless a file `facts.yaml`, next to `messaging.yaml`, says `enabled: true`
(docs/FACTS.md). It holds the hours, the subjects, and a shadow mode of its own. The two
agents need their prompts: `prompts/fact_writer.md` and `prompts/fact_checker.md`. Each
fact asks two models and pays for a search.

## The news of the day

The personal space can tell its owner the news from outlets he names. It is off unless a
file `news.yaml`, next to `messaging.yaml`, says `enabled: true` (docs/NEWS.md). It holds
the outlets and the feeds of each, the sections, the hours, and a shadow mode of its own.
The addresses in it are the only ones the worker asks for, and `af news feeds` says which
of them answer. The one agent needs its prompt, `prompts/news_grouper.md`.

## How the markets closed

The personal space can tell its owner how the markets closed, from Tuesday to Saturday. It
is off unless a file `markets.yaml`, next to `messaging.yaml`, says `enabled: true`
(docs/MARKETS.md). It holds the hour, what is told, and a shadow mode of its own. Where a
figure is read from and how it is checked is in code. The three keys it uses are secrets
and are not here: they are `AF_EODHD_API_KEY_PERSONAL`, `AF_FRED_API_KEY_PERSONAL` and
`AF_EIA_API_KEY_PERSONAL` in `.env`.

## The brain

A space can keep what its owner told his agents to keep in mind, one line at a time
(docs/BRAIN.md). It is off unless a file `brain.yaml`, next to `messaging.yaml`, says
`enabled: true`. The file holds that switch and nothing else: the lines themselves are
not in a file. You type them with `af brain add`, and they are kept sealed in the
database with the space's key (`AF_KEK_PERSONAL` in `.env`). The agents of your mail are
given the lines you keep for `mail` and `mail_writing`.

## Agent permissions

`agents.yaml` is optional. It holds what an agent may touch in this space, which is private
and so is not in the public spec. `mailboxes` lists the mailboxes whose mail an agent may
read and file with the mail tools (docs/MAIL_TOOLS.md): a tool call that names any other
mailbox is refused. `label_prefixes` says how the labels it may give a message begin: a call
with any other label is refused, and an agent without this permission gives no label. For
the email agent of M5b it will read:

```yaml
agents:
  email:
    permissions:
      mailboxes: [personal_gmail, personal_icloud]
      label_prefixes: [AF/]
```

Whether the tools change a mailbox at all is not an agent's permission. It is said for each
mailbox in `mailboxes.yaml`, and every mailbox starts in shadow mode.

Unknown keys are rejected, and so are permissions for an agent that does not run in the space.
No agent needs this file yet, so the example has none.
