# Database

PostgreSQL 16 with pgvector. Schema changes are Alembic migrations in `db/migrations/`, applied by
the one-shot `db-migrate` container (`make migrate` or `make up`). This page describes the schema
after the second part of M5a; the design decisions are in ADR 0002 (roles, RLS), ADR 0004 (embeddings) and ADR 0005
(secrets, retention). How memory is written and searched is in [MEMORY.md](MEMORY.md), and how
runs, approvals and the tool journal are used is in [ORCHESTRATION.md](ORCHESTRATION.md).

## Roles

| Role | Login | Used by | Can do |
| --- | --- | --- | --- |
| `af_owner` | yes | `db-migrate` only | Owns every table and function. Migrations refuse any other role. |
| `af_personal` | yes | `worker-personal` | Reads and writes `personal` rows only. |
| `af_synaption` | yes | `worker-synaption` | Reads and writes `synaption` rows only. |
| `af_gateway_personal` | yes | gateway | Reads what the owner may see of `personal`, takes in tasks, records the owner's decision on an approval. |
| `af_gateway_synaption` | yes | gateway | The same for `synaption`. |
| `af_retention` | yes | retention job | May call `retention_sweep()`, which clears text older than 30 days, and can do nothing else: it reads and writes no table ([RETENTION.md](RETENTION.md)). |

`infra/postgres/roles.sql` creates the roles and resets their passwords from `.env` on every run.
All six are `NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB` and members of no other role. `PUBLIC`
loses `CONNECT` on every database and `CREATE` on schema `public`.

The gateway and the workers of a space use different roles on purpose. A worker's role cannot
record a decision on an approval or lift a pause, and the gateway's role cannot write runs,
steps or memory.

The same script creates the `vector` extension (pgvector), because creating an extension needs a
superuser and migrations run as `af_owner`. It runs before every migration, in the stack and in
each test database.

The script also runs `ALTER EXTENSION vector UPDATE`. A newer image brings a newer pgvector
library, and the extension inside a database that already exists stays at the version it was
created with until it is told to follow. `tests/db/test_pgvector_upgrade.py` makes a database
under the image this project began with (0.8.7), opens the same data directory under the
image of `infra/docker-compose.yml`, sets it up the way a start of the stack does, and checks
that every stored vector and its distances are what they were. It was added for the move to
pgvector 1.0.0 and runs on every change, so the next move is tested the same way. It also
covers what that move showed on the owner's machine: a new image can bring a new version
of the library that sorts text, and until the indexes built under the old one are rebuilt
Postgres copies no template, so no database can be made. `make collation-check` and
`make collation-fix` are the remedy ([RUNBOOK.md](RUNBOOK.md#after-the-database-image-changes)).

The space roles and the gateway roles get session defaults, so a stuck session cannot hold or
wait on locks indefinitely:

| Setting | Value | Why |
| --- | --- | --- |
| `lock_timeout` | 5 s | A query waiting on a lock fails instead of stalling the worker. |
| `statement_timeout` | 30 s | Queries are single-row reads and writes or short scans; anything slower is a bug. |
| `idle_in_transaction_session_timeout` | 60 s | Ends a session left inside an open transaction, releasing its locks. |

These are defaults, not limits: a session can change them with `SET`. What stops one space from
stalling the other is the grants. Row-level security does not cover table locks, and a lock
that makes other sessions wait needs a table-level `UPDATE`, `DELETE` or `TRUNCATE` grant. No
app role holds one on any table: where a role may update, the grant names the columns. A test
tries every blocking lock mode on every table as each role.

Only `postgres`, `db-roles` and the Temporal containers receive the superuser password. Each worker
receives only its own space's password; the gateway receives the two gateway roles' passwords, as
two separate connection URLs, and no worker's.
Readiness fails if a process is connected as any role other than the one it expects, or as a role
that can bypass RLS.

## Tables

Every table has a `space` column, RLS enabled and forced, and one policy per space role restricted
to that role's own space. References between tables include `space` in the foreign key, so a row
cannot point to a row in another space even when the writer could see both.

| Table | A worker's role may | The gateway's role may | Notes |
| --- | --- | --- | --- |
| `tasks` | select, insert, update `status` | select, insert a pending task of the owner | `agent_id` must belong to the row's space. |
| `runs` | select, insert, update its progress | select | See "Runs" below. |
| `steps` | select, insert | select | One row per model call or tool call. No content. |
| `approvals` | select, insert as pending | select | Nobody may update. See "Approvals" below. |
| `tool_effects` | select, insert, update the answer once | nothing | The journal of tool calls. See below. |
| `agent_pauses` | select | select, insert | Nobody may update or delete. See "Pauses" below. |
| `mailbox_credentials` | select, insert, replace the secret, mark it as refused | nothing | The encrypted credential of each mailbox. See [MAILBOXES.md](MAILBOXES.md#what-the-database-guarantees). |
| `mailbox_auth_flows` | select, insert, mark as used | nothing | An authorisation under way. Used once, lives for minutes. |
| `mail_messages` | select, insert, refresh what can change about a message | nothing | One row per message of the inbox and sent mail. No body. `stamp` (migration `0008`) is what a provider's listing says about the message's state, for a mailbox kept up to date by passes. `sender_check` (migration `0019`) is what the provider's own check says about the sender's address: `passed`, `failed`, `silent`, or NULL where it was not read. See [MAIL_SYNC.md](MAIL_SYNC.md#what-is-kept). |
| `mail_sync_state` | select, insert, update where the sync stands and how its last run ended | nothing | One row per mailbox. `refused_at` (migration `0008`) is set when a mail server refuses a password that is not kept in the database, such as iCloud's. `window_days` (migration `0020`) is how far back the copy of that mailbox reaches, in days: raising the owner's setting above it has the mailbox copied again from the new day ([MAIL_SYNC.md](MAIL_SYNC.md#how-far-back)). |
| `mail_actions` | select, insert, move the time a row was last asked for | nothing | What a mail tool did to a message, or in shadow mode would have done (migration `0009`). One row for the same thing on the same message. No content. `first_at` is the database's to set. See [MAIL_TOOLS.md](MAIL_TOOLS.md#what-is-recorded). |
| `mail_drafts` | select, insert, move the time a row was last asked for, fill in where the mailbox holds the draft | nothing | A reply a mail tool put into a mailbox's drafts, or in shadow mode would have (migration `0010`). One row for the same text in answer to the same message. The text itself is in `message_content`, under `body_hash`. A recorded draft cannot be turned into a made one, and `first_at` is the database's to set. See [MAIL_TOOLS.md](MAIL_TOOLS.md#what-is-recorded). |
| `mail_send_orders` | select, mark one as used | insert, for its own space | The owner's order to send one draft under one seal (migration `0018`). The gateway writes it for a request that carried the space's token, and a worker sends nothing without one that is unused and at most five minutes old. A worker cannot write, renew, change or delete one; a trigger, `mail_send_order_used_once`, lets an order be used once and sets the time itself. No address and no text. See [MAIL_SENDING.md](MAIL_SENDING.md#who-sends). |
| `mail_sends` | select, insert as `asked`, write down how a send ended, begin again a send that ended with nothing sent | nothing | A draft the owner asked to have sent, and how far the send got (migration `0011`). The row is written before the mailbox is asked, so a send that was cut off stays `asked` and is not begun again. A trigger, `mail_send_step`, refuses every step but `asked` to `sent`, `asked` to `not_sent` and `not_sent` to `asked`: `sent` is final. No address and no text. See [MAIL_SENDING.md](MAIL_SENDING.md#what-keeps-a-message-from-going-out-twice). |
| `mail_triage` | select, insert as `asked`, store how an attempt ended, claim again an attempt that failed or never came back | nothing | What the email agent said about a message (migration `0012`): the state, the tries, the task of the latest run, the verdict and a fixed reason. The verdict is whole or absent, and only an answer has one. Migration `0013` adds what the space's rules did with a sorted message: when, which of the three changes, and whether they were made in the mailbox or only recorded in shadow mode. Only a sorted message can be marked as acted on. Migration `0014` adds the reply drafted to it: the attempt, the tries, and the key of the draft in `mail_drafts`. A drafted reply names its draft, and a failed attempt its reason. `summary` is the model's words about text someone else wrote. See [MAIL_TRIAGE.md](MAIL_TRIAGE.md). |
| `outbound_messages` | select, insert, and the changes that count a try and close it | nothing | What the system set out to say to its owner and how it ended (migration `0023`). The row is written before the provider is called, so an attempt with no outcome is one whose end nobody knows, and it is not made again. One brief per day per space, held by a unique key and not by the schedule. Migration `0024` adds `slot`, which tells the facts of one day apart; a brief is always slot 0. Migration `0027` adds the news as a third kind, `0028` the markets as a fourth and `0029` the answer to something the owner wrote as a fifth, whose slot is that message's place in its day. Its text holds nothing of anybody's mail except, if the owner's file asks for it, the name and the site of who wrote what is urgent or waits for a reply. See [MESSAGING.md](MESSAGING.md). |
| `facts` | select, insert as `making`, close once with what came of it | nothing | The facts told to the owner through the day (migration `0024`): one row for each time of a day, the claim, each sentence with the sites that state it or why it was left out (migration `0026`), what was found with a quote of each, and the claims that were dropped with why and what was found about them (migration `0025`). The database refuses a checked fact with no claim or fewer than three sources. No role may change what a fact was about, or delete one. See [FACTS.md](FACTS.md). |
| `inbound_messages` | select, insert, and the one change that closes a message with what became of it | nothing | What the owner wrote to the system (migration `0029`): one row for each message of his, under the provider's own number for it and the moment it was written, which are unique together, so what arrives twice is one message. Written before anything is done about it. A worker cannot change what he wrote, the day or the place in it, and cannot delete a row. What anybody else writes to the bot is never here. See [CONVERSATION.md](CONVERSATION.md). Since migration `0030` a worker may also empty the words of a message, which it does for one that was for the trainer. A trigger refuses any other change to them. |
| `trainer_users` | select, insert, and the change that writes down what the trainer last asked | nothing | Who the trainer works for (migration `0030`, [TRAINER.md](TRAINER.md)): one row for each account its messages arrive from. Whose data a message touches is decided by this and never by what a model wrote. |
| `trainer_profiles` | select, insert, and re-wrapping under a new key | nothing | What the trainer knows of a user, sealed (ADR 0005), one row for each time it changed. What a row says is written once: a worker cannot change it or remove it. Unique on the message that caused it, so one message changes a profile once. |
| `trainer_measurements` | select, insert, marking a measure as taken back, and re-wrapping | nothing | One sealed row for each measure of his body a user gave, with the day in the clear. Unique on the message that caused it and its place in that message. Never removed. |
| `trainer_sets` | select, insert, marking a row as taken back, and re-wrapping | nothing | One sealed row for the sets of each exercise a user reported, with the day in the clear. Unique on the message that caused it and its place in that message. Never removed. |
| `trainer_aerobic` | select, insert, marking a row as taken back, and re-wrapping | nothing | One sealed row for each block of aerobic work a user reported (migration `0033`), with the day he did it on in the clear. Unique on the message that caused it and its place in that message. Never removed. |
| `trainer_pending` | select, insert, closing one with how it ended, and re-wrapping | nothing | A sealed change to a profile that waits for the user's yes, closed as `yes`, `no`, `expired` or `replaced`. |
| `brain_entries` | select, insert, marking an entry as taken back, and re-wrapping | nothing | One line the owner told his agents to keep in mind (migration `0032`, [BRAIN.md](BRAIN.md)). The line is sealed (ADR 0005); its kind, its areas and its dates are in the clear. What a row says is written once. A trigger keeps the mark of an entry that was taken back from being lifted or moved, and the retention sweep deletes the row 30 days after it: no role may delete one. |
| `brain_orders` | select, mark one as used | insert, for its own space | The owner's order to keep one entry of the brain or to take one back (migration `0032`). The gateway writes it for a request that carried the space's token, with a hash over the whole request and nothing of the line. A worker changes nothing in the brain without an unused one that is five minutes old at most, and uses it once: a trigger refuses a second use. |
| `news_briefs` | select, insert as `making`, close once with what came of it | nothing | The news told to the owner (migration `0027`): one row for each time of a day, the stories that were told with every item grouped into each, how each feed answered, and whether a model grouped them. The database refuses a told brief with no story and one with nothing told and no reason. No role may change which day a brief was for, or delete one. Headlines of public feeds and nothing of the owner's. See [NEWS.md](NEWS.md). |
| `market_briefs` | select, insert as `making`, close once with what came of it | nothing | How the markets closed, as it was told to the owner (migration `0028`): one row for each time of a day, each figure with its day, its source and its check, what was left out and why, and how each source answered. The database refuses one that was told with no figure and one with nothing told and no reason. No role may change which day a row was for, or delete one. No figure of FRED is in it. See [MARKETS.md](MARKETS.md). |
| `job_scan`, `job_mail`, `job_applications` | select, insert, and the changes that claim a message, store its reading, name an application and keep the status the owner set by hand (migration `0021`), and move the messages of applications the owner joins onto the one he keeps | nothing | The job applications tracker (migration `0015`): how far each mailbox was looked through, each message that may be about an application with what the job reader said, and each application. A reading is whole or absent, and only a message that was read belongs to an application. How an application stands is worked out from its messages and not stored, and so are the forms its company and role are compared by (migration `0022` dropped `company_key` and `role_key`). See [JOB_TRACKER.md](JOB_TRACKER.md). |
| `message_content` | select, insert | nothing | Email bodies, and the text of a reply a mail tool drafted. `content_hash` must equal `sha256(content)`. |
| `memory_items` | select, insert | nothing | Facts and notes with a 384-dimension embedding. See below. |
| `memory_episodes` | select, insert | nothing | One summary per run. The run must be in the same space. |
| `audit_events` | select, insert | select, insert | Append-only for every role, including `af_owner`. |
| `audit_chain_heads` | select | select | Moved only by the audit trigger. |

`created_at` is set only by the database: on tables that have it, space roles get `INSERT` and
`UPDATE` on every other column. This matters most on `message_content`, where `created_at` decides
when retention deletes the body. Every `SECURITY DEFINER` function sets
`search_path = pg_catalog, public, pg_temp`.

The text of a database error never holds the values of the statement that failed: every engine
is built with them hidden (`db/engine.py`). An error's text reaches logs and Temporal's record of
a failed activity, and a value can be a line of somebody's mail.

`tests/db` discovers tables with a `space` column from the system catalog and fails if one lacks
forced RLS, a policy for either space role, or an isolation seed.

## Runs

A worker may update five columns of a run: `status`, `finished_at`, `tainted`, `result` and
`transition_seq`. Everything else about a run is fixed when it is inserted.

| Rule | Enforced by |
| --- | --- |
| A run's transitions are recorded in order, one at a time. | Trigger `progress_is_ordered`: `transition_seq` stays or grows by one. |
| A finished run keeps its status, time and result. | The same trigger. |
| A run has a result if and only if it has finished. | Check constraint. |
| A tainted run cannot become untainted. | Trigger `taint_is_permanent`. |
| The episode of a tainted run must be untrusted. | Trigger `follow_taint` on `memory_episodes`. |

`transition_seq` is what makes recording safe to repeat. The activity that records transition
`n` moves the counter from `n - 1` to `n` and writes the transition's audit events in the same
transaction. Repeated, it finds the counter moved and writes nothing
([ORCHESTRATION.md](ORCHESTRATION.md#a-task-is-a-workflow)).

### Taint

`runs.tainted` records that a run has read text written by other people (PLAN G7,
[RUNTIME.md](RUNTIME.md#taint-plan-g7)). It starts false, or true for a run whose brief was
written by a tainted run.

The episode trigger reads the run under a row lock (`FOR SHARE`). If another transaction is
setting the flag at that moment, the insert waits for it and then sees the result, so a trusted
episode cannot slip in while the taint is being written. A trusted episode written before the
run was tainted stays as it is, and recording the taint is never refused.

Both functions run as the inserting role, which sees only its own space's runs. The row lock
needs `UPDATE` on at least one column of `runs`, which the space roles have.

## Approvals

An approval is opened as pending by a worker and decided by the owner through the gateway
(SPEC 4.6). The database makes the second part true:

| Rule | Enforced by |
| --- | --- |
| No role updates or deletes an approval directly. | No `UPDATE` or `DELETE` grant to any app role. |
| A worker can open an approval only as pending. | The insert policy of the space roles. |
| Only the gateway's roles record a decision. | `approval_decide` is granted to them alone. |
| A decision needs a pending approval that is not past its time, and names who decided. | `approval_decide`. Deciding the same way twice is harmless. |
| A worker can only turn pending into expired. | `approval_expire`. A decided approval stays as it is. |
| A role acts only on approvals of its own space. | Both functions take the space from the role that logged in, never from an argument. |

Both functions are `SECURITY DEFINER` and run as `af_owner`, which is why they ask
`af_session_space()` for the caller's space. `af_owner` belongs to no space, so even the
migration role cannot decide an approval through them.

The worst a worker's role can do with `approval_expire` is make an action not happen.

## Pauses

`agent_pauses` is a log (SPEC 7). Each row pauses or resumes one agent of a space, or every
agent of the space with the scope `*`. What holds now for a scope is its latest row. An agent
is paused while its own scope or its space's scope says so.

| Rule | Enforced by |
| --- | --- |
| Only the gateway's roles pause and resume. | Only they have `INSERT`. A worker's role has `SELECT`. |
| A pause is never rewritten or removed. | No `UPDATE` or `DELETE` grant to any app role. |
| A row names an agent of its own space, or `*`. | Check constraint. |
| A role pauses and reads only in its own space. | RLS policies per role. |

So an agent cannot resume itself, and a pause of one space cannot be written or seen by the
other. How a pause takes effect is in [GATEWAY.md](GATEWAY.md#pausing-the-kill-switch).

## Tool journal

`tool_effects` has one row per tool call, under the call's idempotency key (ADR 0001, decision
4). The intent is inserted before the tool runs, with the hash of the arguments. The answer is
written once, after it. A trigger refuses any change to a finished row, and the key belongs to
one call: using it for other arguments is an error.

The stored answer is the tool's output cut to the tool's limit, which can hold text from
email. Clearing answers older than 30 days belongs to the retention job in M7, with the
results of runs.

## Memory tables

`memory_items` and `memory_episodes` are insert-only for the space roles: stored memory cannot be
changed or deleted by a worker. The checks below repeat the rules of `core.memory`, so they hold
even if a writer skips that code.

| Check on `memory_items` | Why |
| --- | --- |
| `source_kind` of `email`, `web` or `document` requires `trust = 'untrusted'` | External text is never stored as trusted (SPEC 2.5). |
| `content_hash = sha256(content)` | The hash used to find duplicates is the hash of the text. |
| `created_by_agent` ends with the row's space | An item is written by an agent of its own space. |
| `confidence` between 0 and 1; content of 1 to 2000 characters | |
| `embedding_dim = vector_dims(embedding)`; the embedding is not the zero vector | Every stored vector can be compared (ADR 0004). |
| `expires_at` is after `created_at` | |

The `embedding` column is `vector(384)`, the dimension of the configured model, and each row stores
`embedding_model`. Searches compare only rows of one model. A model with another dimension needs a
new column and a re-embed (ADR 0004).

`memory_episodes` references `runs` by `(space, run_id)` and allows one episode per run. Its topic
is a lowercase key of at most 200 characters.

Neither table has an index on the embedding: search is exact (measurements in
[MEMORY.md](MEMORY.md#search)).

## Audit chain

Each space has its own hash chain. A space role inserts only `space`, `event_type`, `actor`,
`task_id`, `run_id` and `payload`. A `BEFORE INSERT` trigger, running as `af_owner`, locks the
space's row in `audit_chain_heads`, then sets `seq`, `occurred_at`, `prev_hash` and `hash` and moves
the head. Concurrent appends therefore form one gapless sequence. Updates, deletes and truncates
raise an error.

```text
hash = SHA-256(prev_hash || H(space) || H(seq) || H(occurred_at) || H(event_type)
               || H(actor) || H(task_id) || H(run_id) || H(payload))
```

`H(x)` is SHA-256 of the UTF-8 text. `occurred_at` is UTC, `YYYY-MM-DDTHH:MM:SS.ffffffZ`. Absent
IDs hash as the empty string. `payload` is canonical JSON (sorted keys, no whitespace). The first
event's `prev_hash` is 32 zero bytes.

`core.audit.chain.verify_chain` recomputes every hash in Python and compares the last event with the
chain head, so it detects edited, removed, reordered and appended-then-truncated events. It cannot
detect a rewrite by someone who also rewrites the head; anchoring heads outside the database (M7)
closes that gap.
