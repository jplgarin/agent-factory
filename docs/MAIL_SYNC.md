# Mail sync: a copy of each mailbox, kept up to date

How the system reads a mailbox and keeps a copy of its inbox and sent mail (SPEC 1, 3 and
5.2, ADR 0001 decision 8). This is the second part of M5a. It covers Gmail. iCloud follows on
the same interface, and the mail tools the agents use come after that.
[MAILBOXES.md](MAILBOXES.md) describes how a mailbox is configured and authorised.

| Part | Where |
| --- | --- |
| The interface to a mailbox | `core/mail/provider.py` |
| What is kept about a message, and where a sync stands | `core/mail/models.py` |
| The sync itself, the same for every provider | `core/mail/sync.py` |
| Gmail behind that interface | `integrations/mail/gmail.py` |
| The stored copy | `db/mail.py`, migration `0007` |
| Access tokens and one run of the sync, inside the worker | `apps/worker/mail_sync.py` |
| The workflows and the schedules | `apps/worker/mail_workflows.py`, `apps/worker/schedules.py` |
| What the owner is told | `GET /mailboxes`, `af mailboxes` |

## What is kept

One row per message in `mail_messages`: the provider's ID, the thread, the `Message-ID`
header, sender, recipients, subject, a snippet of at most 500 characters, the date, the labels
and the size. **No body.** A body is fetched when a tool needs it, which comes with the mail
tools.

- **Inbox and sent mail**, of the last 30 days when a mailbox is first synced. Drafts, spam
  and the bin are not copied.
- Sender, subject and snippet are text written by other people. They are stored and shown,
  and never followed as instructions (SPEC 2.5). Each is cut to a fixed length, and the
  database refuses a longer one.
- A message that is archived keeps its row, with `in_inbox` false and its new labels. A
  message that was deleted for good, or that a full sync no longer finds, gets `gone_at`.
  Nothing is deleted from the table: removing old rows is the retention job's work in M7.
- What a tool should treat as "in the mailbox now" is `gone_at IS NULL` together with
  `in_inbox` or `in_sent`.

## How a sync works

A sync of a mailbox is in one of two phases, stored in `mail_sync_state`.

```mermaid
stateDiagram-v2
    [*] --> Full: first sync
    Full --> Full: next page, or next run
    Full --> Incremental: last page listed
    Incremental --> Incremental: changes followed
    Incremental --> Full: the provider has forgotten the changes
```

**Full.** Look at every message of the window.

1. Take the provider's cursor for "now" **before** listing anything, and store it.
2. List the inbox and sent mail of the window, page by page. Fetch each listed message and
   store it.
3. After the last page, mark as gone every stored message of the window that this sync did
   not come across.
4. Switch to incremental, starting from the cursor of step 1. Whatever arrived or changed
   while the listing ran is picked up there, so nothing falls between the two.

**Incremental.** Ask the provider what changed since the cursor. Fetch each changed message
as it is now and store it. Mark the deleted ones. Store the new cursor.

The rules that make it safe to interrupt:

- **Every write is an upsert or a mark.** Doing a step twice leaves the same rows.
- **Where the sync stands is stored after every page.** A run that is cut off, by its limit
  or by an error, repeats at most the page it was on. Within that page it fetches only what
  it had not stored yet.
- **One run does a bounded amount of work**: it stops at the end of the page on which it has
  fetched 100 messages, after 20 pages, or after 3 minutes. If there is more, it says so and
  the next run continues.
- **A cursor the provider no longer knows starts a full sync again.** This is the safe
  resync. What is still in the mailbox stays as it is, what has left is marked as gone, and
  what lies outside the window is not touched.
- **What a full sync has seen is told apart by time.** If the worker's clock is set back
  between two runs, nothing is stamped earlier than the start of the sync, so no message is
  taken for unseen and marked as gone.

## Gmail

Checked against Google's Gmail API reference and guides on 2026-12-07.

| Step | Gmail API | Quota units |
| --- | --- | --- |
| The cursor for "now" | `users.getProfile`, field `historyId` | 1 |
| List the window | `users.messages.list` with `q=(in:inbox OR in:sent) after:<seconds>`, 50 per page | 5 |
| Fetch a message | `users.messages.get` with `format=metadata` and five headers | 20 |
| What changed | `users.history.list` from the stored `historyId`, 25 records per page | 2 |

- Only `GET` requests. Nothing in this part changes a mailbox.
- `format=metadata` returns headers and labels and no body, so a body never reaches the
  worker during a sync.
- The window is sent as seconds since 1970. A date would be read as midnight in Pacific time.
- `history.list` answers **404** when the stored `historyId` is too old. Google keeps the
  record of changes for a limited time, typically at least a week. That is the case that
  starts the safe resync.
- A user may spend 6,000 units a minute. A run of a full sync fetches at most 149 messages
  (the limit of 100 plus the rest of the page it was reached on), about 3,000 units, and runs
  of one mailbox are at least 30 seconds apart.
- **A page token that is refused starts its listing again.** A first sync stores the token
  of its next page between runs, and a machine can sleep for hours in between. Google does
  not say whether such a token can stop working, or what it answers when one has. So the
  rule does not depend on it: when a request that carried a page token is refused as a bad
  request, the listing starts again from its first page. What was already copied is not
  fetched again. If a token handed out after that is refused too, the run ends as
  `unavailable`, so that it shows and does not go round in circles.

How Gmail's refusals are read:

| Gmail answers | It is treated as | What happens |
| --- | --- | --- |
| 401 | The access token is no longer taken. | One new token is asked for and the request repeated. A second 401 ends the run as `access_refused`. |
| 429, or 403 with `rateLimitExceeded` or `userRateLimitExceeded` | Slow down. | The run ends as `rate_limited`. The next one continues. |
| 403 with another reason, such as `accessNotConfigured` | Something about the project or the account. | The run ends as `unavailable`, with Google's word for it. |
| 5xx, no answer, or an answer that cannot be read | Not available. | The run ends as `unavailable`. |

An error carries Google's own short word for the cause, such as `accessNotConfigured`, and
never its message, which could quote something from the mailbox.

## Access tokens

The worker turns the stored refresh token into an access token when it needs one
([MAILBOXES.md](MAILBOXES.md#secrets-in-the-database)).

- The access token is kept in the worker's memory until two minutes before it ends, and
  nowhere else. It is not written to the database, to a log or into a workflow.
- Each mailbox has its own. Two callers that need one at the same moment ask Google once.

### When Google refuses the stored token

A refresh token stops working when the owner withdraws access, changes the account's
password, or leaves it unused for six months ([GOOGLE_OAUTH.md](GOOGLE_OAUTH.md)). Google then
answers `invalid_grant`.

1. The credential is marked as refused (`mailbox_credentials.refused_at`), with an entry in
   the audit log (`mailbox_auth`, stage `token_refused`). This happens once.
2. From then on a sync of that mailbox ends as `credential_refused` **without asking Google
   again**. A refused token is never tried in a loop.
3. `af mailboxes` shows the mailbox as needing authorisation. What was copied before stays.
4. `af mailbox auth <mailbox id>` stores a new token, and the sync continues where it was.

Only `invalid_grant` from Google's token endpoint marks a credential. A refusal of the
project's client (`invalid_client`), Google being away, or Gmail answering 401 are reported
and tried again at the next run. If the owner authorises the mailbox again at the very moment
the old token is refused, the new one is not marked.

## Schedules

Each worker sets up one Temporal schedule per Google mailbox of its space when it starts,
named `mail-sync-<mailbox id>`, in its own namespace.

- **Every 5 minutes.** A new schedule also starts its first sync at once.
- **Never two at once.** While a sync of a mailbox is going, the next start is skipped.
- **One start makes several runs**, 30 seconds apart, while there is more to do: at most 6,
  and none that would begin later than 4 minutes after the start. A start has then ended
  when the next one is due. That is about 500 messages per 5 minutes during a first sync.
  A run that did not do its work is not repeated at once: the next try comes with the
  schedule.
- **Only while the machine is awake.** A start that was due while the machine was suspended
  or switched off is not made up for afterwards. The sync goes on at the next 5 minute
  mark, from where it stood.
- **The schedules follow the configuration.** A mailbox added to `mailboxes.yaml` gets a
  schedule at the next start of the worker, and the schedule of a mailbox no longer there is
  removed. If the file cannot be read, no schedule is touched.
- A schedule that was paused by hand in Temporal stays paused.
- A mailbox that is not authorised yet has a schedule too. Its sync ends at once as
  `not_authorised`, and begins to work within 5 minutes of the authorisation.

## How a run ends

Every run ends with one word. It is stored with the time, so the last one is always visible.

| Outcome | Meaning | What to do |
| --- | --- | --- |
| `ok` | The copy is up to date. | |
| `more` | The run did what one run may do. The next continues. | |
| `not_authorised` | No credential is stored for the mailbox. | `af mailbox auth <mailbox id>` |
| `credential_refused` | Google refuses the stored token. | `af mailbox auth <mailbox id>` |
| `client_refused` | Google refuses the project's client. | Check the client ID and secret in `.env`. |
| `access_refused` | Gmail refused a token Google had just issued. | Nothing. It is tried again. |
| `not_configured` | The worker has no key or no Google client, its key does not open the credential, or its mailboxes file cannot be read. | Check `.env` and the file. |
| `rate_limited` | Gmail asked for fewer requests. | Nothing. It is tried again. |
| `unavailable` | No usable answer. With `accessNotConfigured`: the Gmail API is not enabled in the Google Cloud project. | Enable the API, or wait. |
| `timed_out` | The run took longer than 3 minutes. | Nothing. What it stored stays. |
| `failed` | An error nobody foresaw. The worker's log has it. | Look at the log. |
| `unknown_mailbox`, `not_supported` | The mailbox is not in the configuration, or has no sync yet (iCloud). | |

## What the owner sees

```sh
af --space personal mailboxes
```

```
personal_gmail  gmail  authorised  412 messages  last run 2026-12-07T12:05:00Z: ok
personal_icloud  icloud  not authorised
```

A run that went wrong shows its outcome, Google's word for it where there is one, and when
the last good run was:

```
personal_gmail  gmail  authorised  412 messages  last run 2026-12-07T12:10:00Z: unavailable (accessNotConfigured)  last good run 2026-12-07T12:05:00Z
personal_gmail  gmail  NEEDS AUTHORISING AGAIN (af mailbox auth personal_gmail)  412 messages  last run 2026-12-07T12:10:00Z: credential_refused  last good run 2026-12-07T12:05:00Z
```

The gateway does not know any of this itself. `GET /mailboxes` asks the space's worker
through a short workflow, like the authorisation does. The answer names each mailbox by its
ID and holds no address and nothing out of a message.

## What the database guarantees

| Rule | Enforced by |
| --- | --- |
| Only a space's worker reads or writes its rows. | RLS, forced, on both tables. |
| The gateway's roles reach neither table. | They have no grant on them. |
| A row is never deleted, and never moved to another mailbox or space. | Column grants: no `DELETE`, no update of `space`, `mailbox_id` or `provider_id`. |
| When a message was first seen cannot be rewritten. | `first_seen_at` is set by the database and no role may write it. |
| A row stays small whatever a sender wrote. | Check constraints on every text and list. |
| A sync that follows changes has a cursor to follow them from. | Check constraint on `mail_sync_state`. |

## What each party sees

| Party | Sees | Never sees |
| --- | --- | --- |
| The space's worker | The access token, in memory. Headers and snippets of the messages it syncs. | A body, during a sync. |
| The database | Headers, snippets and labels. The refresh token as ciphertext. | An access token, a body. |
| Temporal's history | The mailbox ID, counts and the outcome. | Any token, any address, anything out of a message. |
| The gateway | The status of each mailbox, when the owner asks. | Any token, any address, any message. |
| The log | The mailbox ID, counts and the outcome. | The same as Temporal. |

Tests read the workflows' histories back from Temporal, and capture the log of a sync, and
check that no token, address, subject or sender is in them.

### What an error may say

An error is where content gets into a log by accident, so three things hold for every
process, not only for the sync:

- **A logged traceback shows no local variables.** It names the file, the line and the
  function. The variables on the way hold whatever the code was working on.
- **A database error does not quote the values of its statement.** Every engine is built
  that way and cannot be built otherwise.
- **Token-shaped text in an error's message is masked**, like everywhere else in the log.

And one for the sync: an error nobody foresaw is logged with its kind and the lines of this
project it passed through, and **without its message**, because an error raised while a
message is handled can quote that message.

What this does not cover: an error's message is free text. If code somewhere else puts a
piece of content into the message of an error it raises, and that error is logged with its
message, no filter recognises it. The sync does not do that. The rest of the code has not
been gone through for it line by line, which is recorded for M7.

## Things to know

- **Mail older than the window is not copied** by the first sync. A message that was copied
  stays on record after it leaves the window.
- **Labels are Gmail's label IDs**, such as `INBOX` or `Label_12`. Their names come with the
  mail tools.
- **Text no database could store is taken out of a message**: a NUL character, or half of
  a character pair. A sender can put either into a header, and one such message must not
  stop the sync of a mailbox.
- **A message Gmail gives without an ID or a date stops the sync at that message.** Every
  run then ends as `unavailable` until it can be read. Gmail's own messages always carry
  both, so this is not expected, and it would be visible in `af mailboxes`.
- **Nothing tells you by itself that a mailbox needs authorising again.** It is in
  `af mailboxes`, the audit log and the worker's log, and nothing is sent to you. The daily
  digest of M5b will name such a mailbox.
- **A new mailbox in the configuration is picked up when the worker starts**, not while it
  runs.
- **A first sync that takes longer than Gmail keeps its record of changes would start
  again.** The cursor for following changes is taken when a first sync begins. On a machine
  that is asleep most of the time, a first sync could take more than the week or so Gmail
  keeps that record, and the sync after it would find the cursor too old and look at
  everything again. On a server that is always on this does not arise.

## What the first real sync showed (2026-12-08)

A personal Gmail mailbox was authorised and synced on the owner's own machine.

- **Listing the window and reading messages works against the real API.** Hundreds of real
  messages were listed, read and stored, 100 per run, with no failed run. So the fake Gmail
  of the tests agrees with the real one for `getProfile`, `messages.list` and
  `messages.get`.
- **No request was refused for rate.** A run of 100 messages took between 26 and 58 seconds.
- **Six runs took 5 minutes and 6 seconds**, so the first start ran into the second, which
  the schedule left out. The pace was half of what this page said. A start is now bounded
  by time as well as by a number of runs (see Schedules).
- **The machine was suspended in the middle of the first sync**, for almost two hours.
  Temporal counted the starts that fell into that time as missed and dropped them, the
  sync went on at the next 5 minute mark, and nothing was lost. The stored page token was
  still taken after that time.

## Not verified

- **Following changes with a real mailbox.** When this was written the first sync was still
  copying. `history.list` has only been answered by the fake.
- **The fake Gmail was written from Google's reference**, not recorded from a mailbox. The
  first real sync agrees with it for three of the four methods, as said above.
- **The quota figures and the 404 for an old `historyId`** are from Google's pages, read on
  2026-12-07. Neither has been provoked against the real API.
- **Whether a page token can stop working.** Google does not say. One survived a suspension
  of almost two hours. The rule for a refused one has only been tried against the fake.

## Tests

| What | Where |
| --- | --- |
| The sync in memory: first sync, bounded runs, resuming, idempotence, following changes, the safe resync, a clock set back | `tests/unit/test_mail_sync.py` |
| Gmail: reading a message, the listing, the history, every refusal, the sync through the adapter, the quota | `tests/unit/test_gmail_provider.py` |
| Refreshing a token | `tests/unit/test_google_oauth.py` |
| What the database guarantees, and the sync writing through the real store | `tests/db/test_mail_store.py` |
| A run inside the worker: every outcome, the refused token, access tokens, what is logged | `tests/db/workflows/test_mail_sync.py` |
| Schedules, the workflow, replay, the status through the gateway, what Temporal keeps | `tests/db/workflows/test_mail_sync_workflow.py` |
| `GET /mailboxes` and `af mailboxes` | `tests/db/test_gateway_api.py`, `tests/unit/test_cli.py` |
| The stack: each worker's schedules and its first sync | `tests/integration/test_stack.py` |
