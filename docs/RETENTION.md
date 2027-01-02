# Retention

Text that came from mail, and what a model wrote about it, is cleared from the database
once it is 30 days old (PLAN G2, M7). This page says what is cleared, what is kept and
why, and who can do the clearing.

## What is cleared after 30 days

| Where | What it held | What is left |
|---|---|---|
| `message_content` | The text of each reply an agent drafted | Nothing. The row is deleted. A draft whose text is gone is shown without it and cannot be sent |
| `tasks.input` | The brief of a task. For a task that sorted or read a message, the brief holds that message | A brief that says `(cleared after 30 days)`. Who asked, which agent, when and how it ended stay |
| `runs.result` | The agent's answer (`output`) and any free text the model added (`detail`) | How the run ended, the fixed reason, what it cost, and that it read untrusted text |
| `tool_effects.output` | What a tool answered, which can be the text of a message | An empty output. Its hash and length stay in `steps` |
| `approvals.payload` | The arguments of a tool call the owner was asked about | A mark that it was cleared. The decision, who made it and when stay |
| `memory_episodes` | The episode of a run that read untrusted text: the task and the start of the answer | Nothing. The row is deleted |

A task that has not ended and an approval nobody has decided are left alone however old
they are. An episode of a run that read nothing untrusted is the agent's memory and stays.

## What is deleted when it has expired

Three kinds of row carry their own end, and the same sweep deletes them once it has passed:

| Where | When |
|---|---|
| `memory_items` with an `expires_at` | As soon as it has passed. Every search already ignored them |
| `mailbox_auth_flows` | A day after the authorisation ended. One lives fifteen minutes at most and works once |
| `brain_entries` that the owner took back | 30 days after he did. From the moment he takes one back it is shown nowhere and counted nowhere, and it stays sealed until it is deleted ([BRAIN.md](BRAIN.md#taking-one-back)) |

## What is kept, and why

| Where | What it holds | Why it stays |
|---|---|---|
| `mail_messages` | The copy of each mailbox: sender, recipients, subject, the first words, dates. Never the whole text | It is the index the tools search. It follows the mailbox: a message deleted or archived there is marked gone here. A row that is gone is **not** deleted, because the list of job applications shows the subject of each message it was built from, and archived messages are gone in this sense. Deleting them is the owner's decision to make, and costs those subjects |
| `mail_triage` | The verdict on each message, with the model's summary of it | It is what `af mail triage` and the digest show |
| `job_applications`, `job_mail` | What the job reader took from each message | It is the owner's record of his applications, and the Excel report is written from it |
| `facts` | A few public claims a day, with short quotes of public pages. Nothing of the owner's | What was told is what must not be proposed again |
| `news_briefs` | The headlines that were told, from public feeds, and how each feed answered. Nothing of the owner's | What was told in the last days is what is not told again, and the rest is his record of it |
| `market_briefs` | The closes that were told, with their sources. Nothing of the owner's, and nothing of FRED's, whose terms do not let it be kept | It is his record of what he was told and how it was checked |
| `outbound_messages` | Every message to the owner as it was built. A brief holds counts and, if his file asks for it, the name and the site of who wrote what needed him. No subject and no text | It is his record of what was said to him, and what keeps a day from being said twice |
| `inbound_messages` | What the owner wrote to the bot, up to 500 characters a message, and what became of it. Nothing anybody else wrote to the bot. The words of a message that was for the trainer are emptied once it is dealt with | It is his own words, it is what keeps a message from being answered twice, and it is how he finds out why one was not answered |
| `trainer_users`, `trainer_profiles`, `trainer_measurements`, `trainer_sets`, `trainer_aerobic`, `trainer_pending` | What the owner told his trainer: his goal, what he trains with, his shifts, what hurts, his weight and measures, and the sets and the aerobic work he did. Sealed with the space's key, except who, when and how many | It is the trainer's whole memory of him: every version of the profile and every measure, so that a trend can be read and a wrong reading traced. Nothing sweeps it |
| `brain_entries` that stand | What the owner told his agents to keep in mind, a line at a time. Sealed with the space's key, except its kind, its areas and its dates | It is his, and it stays until he takes it back |
| `brain_orders` | That the owner ordered an entry kept or taken back, when, and a hash. Nothing of the line | The record of who changed the brain, with the audit log |
| `mail_actions`, `mail_drafts`, `mail_sends` | What was done or would have been done to a message. No text of one | The record the owner decides by |
| `steps` | Hashes, counts and names. No text | |
| `audit_events` | Hashes and fixed fields | The audit log is never changed |
| `memory_items` without an end | What the owner or a trusted run stored | It is the memory |

Two things outside the database:

- **Temporal** keeps the history of each workflow, which includes the brief, for 7 days
  (`infra/temporal/create-namespaces.sh`). A line the owner gives his brain, the
  list he is shown of it, and the lines an agent is given for a run pass through a
  workflow too and are there for the same 7 days.
- **The Excel report** is a file in the owner's folder. Nothing here deletes it.
- **Backups** are kept for 30 days ([BACKUP.md](BACKUP.md)). So what the database cleared
  is still in a backup for at most 30 days more.

The audit log records the hash of each brief. Once a brief is cleared, that hash can no
longer be compared with anything. The chain of the log itself is not touched.

## Who clears it

One database function, `retention_sweep()`, does all of the above and takes no argument:
the 30 days are written inside it.

The job that calls it is the `retention` container. It sweeps when it starts and then
once a day, and after a sweep that failed it tries again in ten minutes. It logs how many
rows of each kind were cleared and nothing of any row.

Its database role, `af_retention`, may call that function and can do nothing else: it
reads no table, writes none, and cannot act as another role. Its container is given the
database address and no other secret, mounts no folder and opens no port. So the most
somebody could do with that role's password is run the sweep early, which clears what
was due to be cleared anyway.

A finished run and a finished tool call cannot be changed: two triggers refuse it. They
let through exactly one change, for a row older than 30 days: the result without what a
model wrote, and the output emptied. Any other change to such a row is refused as
before, whoever asks.

## For the owner

Nothing to switch on. `make env` adds the role's password to `.env`, and `make up` starts
the job. To see what it did:

```
docker compose logs retention
```

The window is 30 days and is not a setting: changing it is a migration, on purpose.

## Not verified

- **A sweep on the owner's real database.** His oldest rows were a few days old when this
  was built, so the first sweeps there clear nothing. The first one that does is about a
  month after the first run.
- **How long a sweep takes on a large database.** It is one statement for each kind of
  row, with a five minute limit. The tables are small today.

## Tests

| What | Where |
|---|---|
| Expired memory and ended authorisations are deleted in both spaces; what has not expired, or has no end, stays | `tests/db/test_retention.py` |
| An entry of the brain is deleted 30 days after it was taken back, in both spaces; one taken back more recently, and one that stands however old, stay | `tests/db/test_retention.py` |
| A sweep clears what is older than 30 days in both spaces and nothing younger; what is cleared is still a valid brief and a valid result; unfinished tasks, pending approvals and trusted episodes stay | `tests/db/test_retention.py` |
| The role can call the sweep and do nothing else; no other role can call it | `tests/db/test_retention.py` |
| A finished run and a finished tool call still refuse every other change | `tests/db/test_retention.py` |
| The job logs counts, waits a day, and tries again soon after a failure | `tests/db/test_retention.py`, `tests/unit/test_retention_job.py` |
| The container is given the database and nothing else, and holds a password no other container holds | `tests/unit/test_compose_credentials.py` |
| In the built stack the job has swept as its own role, and that role can read no table | `tests/integration/test_stack.py` |
