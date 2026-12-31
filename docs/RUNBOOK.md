# Runbook

What to do, by situation. Each entry gives the commands and points to the document that
explains why. Commands are run from the repository's folder on the machine that runs the
stack.

The `af` commands need the gateway's token of the space in the terminal. Once per
terminal:

```
export AF_GATEWAY_TOKEN_PERSONAL=$(grep '^AF_GATEWAY_TOKEN_PERSONAL=' .env | cut -d= -f2-)
export AF_GATEWAY_TOKEN_SYNAPTION=$(grep '^AF_GATEWAY_TOKEN_SYNAPTION=' .env | cut -d= -f2-)
```

## Start, stop, look

| To | Run |
|---|---|
| Start or update everything | `make up` |
| Stop everything, keeping the data | `make down` |
| See what is running | `docker compose ps` |
| Follow the logs | `make logs` |
| See one service's log | `docker compose logs worker-personal` |
| Memory and CPU of each container | `make stats` |

`make up` publishes one port on the machine: the gateway's, which asks for a token. The
database, Redis and Temporal answer the stack's own containers only. `make up-debug`
publishes them too, with Temporal's web page at http://127.0.0.1:8080. That is for
developing. Temporal asks nobody who they are, so while it is published anything on the
machine can read the messages of the last days out of it; go back with `make up`
([SECURITY.md](SECURITY.md#6-someone-reaches-the-stack-from-the-same-machine)).

`make up` is safe to run at any time: it builds, creates or updates the database roles,
applies migrations and starts what is not running. Docker has to be running first.

The mailboxes are only read while the stack is up and the machine is awake. A start
that falls into a suspension is dropped, and the next one continues from where the last
ended ([MAIL_SYNC.md](MAIL_SYNC.md#schedules)).

**Never run `docker compose down -v`.** The `-v` deletes the database. `make down` does
not.

## How is it doing

```
uv run af --space personal status
```

```
personal, the last 24 hours
runs ended: 131 done, 3 failed, 1 escalated
  not done because: workflow_lost 3, paused 1
under way: 2, the oldest since 2026-12-14T09:30:00Z
waiting for you: 1 (af --space personal approvals list)
model calls: 140, tool calls: 12, cost: 0.42 USD
```

`--hours 168` looks back a week. What to look for:

| It shows | It means |
|---|---|
| Many `failed` with one reason | Something is wrong in one place. The reason names it: `llm_...` is the model provider, `workflow_lost` a run whose workflow was ended from outside ([DURABILITY.md](DURABILITY.md)), `invalid_output` a model answer that did not fit the form |
| `under way` with an oldest of hours ago | A run that waits for an approval, or one that is stuck (below) |
| A cost far above other days | Look at what ran: `uv run af --space personal mail triage`. The caps bound it ([SECURITY.md](SECURITY.md#4-runaway-cost)) |

With `uv run af --space personal mailboxes` for the mailboxes, this is the whole daily
look. Nothing sends an alert: the owner looks.

## Stop the agents now

```
uv run af --space personal pause
uv run af --space synaption pause
```

Nothing new begins, a run under way ends at its next step, and a tool call that has not
started does not run. There is no single command for both spaces, because no token is
valid for both.

A pause does **not** cut a call already in flight: a model call or a tool call that has
started finishes. To cut that too, stop the space's worker:

```
docker compose stop worker-personal
```

With the worker stopped nothing of that space runs at all, the reading of its mailboxes
included. What was interrupted is picked up when the worker starts again
([DURABILITY.md](DURABILITY.md)), so pause first if it should not be.

To go on:

```
docker compose start worker-personal
uv run af --space personal resume
uv run af --space personal pauses
```

A run that ended because of a pause is not brought back. Send the task again.
More in [GATEWAY.md](GATEWAY.md#pausing-the-kill-switch).

## A mailbox stopped working

```
uv run af --space personal mailboxes
```

The last word of each line is how the last reading ended. What each means and what to
do is in [MAIL_SYNC.md](MAIL_SYNC.md#how-a-run-ends). The two that need the owner:

| It says | Do |
|---|---|
| `not_authorised` or `credential_refused`, Gmail | `uv run af --space personal mailbox auth personal_gmail` and follow what it prints ([MAILBOXES.md](MAILBOXES.md#authorising-a-google-mailbox)) |
| `credential_refused`, iCloud | Make a new app-specific password (below) |

A change to `mailboxes.yaml` or to any file of the private configuration is read when
the worker starts: `docker compose restart worker-personal`.

Each line says `N messages of M days`: how many are in the copy and how far back it
reaches. To reach further back, raise `AF_MAIL_WINDOW_DAYS_PERSONAL` in `.env` and run
`make up`; the mailbox is then copied again from that day on, over some hours, and the
number of days on the line changes once the worker has begun
([MAIL_SYNC.md](MAIL_SYNC.md#how-far-back)).

Each line also says `sender checked by the provider for N`: for how many of the kept
messages the provider's word on the sender was read
([MAIL_SYNC.md](MAIL_SYNC.md#who-really-sent-it)). Mail copied before this check existed has
none, so the number starts near 0 and grows with new mail. If it stays at 0 for a mailbox
while new mail arrives, the provider writes its results under a name this code does not
know. Nothing breaks: its messages are then handled as before the check existed. Say
so, with the names after `Authentication-Results:` in the full headers of one message
(the names only), and the names are added. `(n NOT CONFIRMED)` are messages the
provider could not confirm: `af mail triage` lists each as yours to look at.

### The iCloud app-specific password

Make one, replace one, or withdraw one at `account.apple.com`, under Sign-In and
Security, App-Specific Passwords. Withdrawing it there cuts this system off from the
mailbox at once, whatever state this machine is in.

To put a new one in: write it into `.env` as `AF_ICLOUD_APP_PASSWORD_PERSONAL`, then:

```
make up
uv run af --space personal mailbox check personal_icloud
```

The check is what lifts a refusal: after a refused password the mailbox is not tried
again until it passes ([MAILBOXES.md](MAILBOXES.md#giving-an-icloud-mailbox-its-password)).

## Take a mailbox out of shadow mode, or put it back

In `mailboxes.yaml` of the private configuration, `shadow: false` on that mailbox, then
`docker compose restart worker-personal`. Back to `shadow: true` the same way. In shadow
mode nothing in the mailbox is changed; what would have been done is recorded
([MAIL_TOOLS.md](MAIL_TOOLS.md#shadow-mode)). Sending is a separate switch and stays off
until it is switched on ([MAIL_SENDING.md](MAIL_SENDING.md#switching-it-on)).

## A run is stuck

```
uv run af --space personal tasks show TASK_ID
uv run af --space personal runs timeline RUN_ID
```

A run that waits for an approval is not stuck: decide it or let it expire after 24
hours (`uv run af --space personal approvals list`).

A run whose workflow no longer exists is closed by itself within ten minutes, as failed
with the reason `workflow_lost`. A workflow that Temporal still counts as running and
that does nothing has to be terminated by hand first
([DURABILITY.md](DURABILITY.md#what-this-does-not-do)).

## Backups

| To | Run |
|---|---|
| Make one | `make backup` |
| List them | `make backup-list` |
| Prove the latest can be restored | `make backup-drill` |
| Check both audit logs against what was written down outside the database | `make audit-check` |

Restoring for real replaces the database and is described step by step in
[BACKUP.md](BACKUP.md#getting-it-back). The passphrase (`AF_BACKUP_PASSWORD`) is in
`.env` and in every backup's sealed copy of `.env`, so it must also be kept somewhere
that is neither: without it no backup opens.

If `make audit-check` says a log is not intact, stop the agents (above), keep the
backups that exist, and read [AUDIT.md](AUDIT.md) before anything else.

## Secrets

All of them are in `.env`, which is never committed. A backup holds a sealed copy.

| Secret | To replace it |
|---|---|
| Gateway tokens `AF_GATEWAY_TOKEN_*` | Write a new long random value into `.env`, `make up`, then export it again in the terminal |
| Database role passwords `AF_*_DB_PASSWORD` | Write a new value into `.env`, `make up`. The roles are updated at every start |
| Anthropic key `AF_ANTHROPIC_API_KEY_*` | Revoke the old one in the Anthropic console, write the new one into `.env`, `make up`, `make llm-smoke` |
| Google client `AF_GOOGLE_CLIENT_*` | Replace in the Google Cloud console and in `.env`, `make up`, then authorise each Gmail mailbox again |
| iCloud password | Above |
| Backup passphrase `AF_BACKUP_PASSWORD` | Write a new one into `.env`. Backups made before open only with the old one, so keep it until they have aged out (30 days) |
| Mailbox keys `AF_KEK_*` | Below |
| `POSTGRES_PASSWORD` | Not replaced by a start: it is set when the database is first created. Nothing outside the machine can reach the database ([SECURITY.md](SECURITY.md)) |

A value for a new token or password: `openssl rand -base64 36`.

### The mailbox keys

`AF_KEK_PERSONAL` and `AF_KEK_SYNAPTION` seal the stored Google authorisations
([MAILBOXES.md](MAILBOXES.md#secrets-in-the-database)). Keep a copy outside the machine;
a backup's sealed `.env` is one.

**A key that is lost takes what the trainer keeps with it** ([TRAINER.md](TRAINER.md)),
**and the brain** ([BRAIN.md](BRAIN.md)): the profile, the measures and the lines of the
brain are sealed with the space's key and cannot be made again.
Keep the key as you keep a backup, which holds it in its sealed `.env`. To replace a key
that you still have, add the new version next to the old one (`2:<key>,1:<key>`), `make
up`, re-wrap the trainer's rows with `db.trainer.rewrap_trainer` and the brain's with
`db.brain.rewrap_brain`, and only then remove the old version.

For the mailboxes alone, if a key is lost or is to be replaced, nothing else is lost with it: put a new key into
`.env` in the same form, `make up`, and authorise each Gmail mailbox of that space again with
`uv run af --space personal mailbox auth personal_gmail`. The code can also re-wrap the
stored rows under a new key without asking Google again
(`db.mailbox_credentials.rewrap_credentials`); there is no command for it, because
authorising again takes a minute and proves the new key works.

A new key in the right form:

```
python3 -c "import base64, os; print('1:' + base64.urlsafe_b64encode(os.urandom(32)).decode())"
```

If a secret may have leaked, replace it, then look at what was done while it was valid:
`uv run af --space personal mail triage`, the approvals list, and the worker's log.

## An agent stopped answering

`uv run af --space personal status` counts the runs that did not end well and why. Two
reasons mean that no second try will help, and both are mended in the configuration or
the code and not by waiting:

- `llm_rejected`: the provider refused the request. If it began with a change to the
  form an agent answers with, or to its model, the provider may be refusing the form:
  `make forms-live` asks it about every agent's form and prints what it said
  ([RUNTIME.md](RUNTIME.md#checked-against-the-real-api)).
- `config_error`: something the run reads from the private configuration is missing or
  wrong, most often an agent's prompt that was not copied from `config.example`. The
  worker's log names the file (`context_refused`).

For the trainer the worker's log also says which of its two readers it was
(`trainer_reader_not_done`). Until it is mended, what he asks with a word or with numbers
still works: only sentences go through a reader.

## Updating the code

```
git pull
make up
```

Before pulling a change that touches the workflows (`apps/worker/*workflows.py`), let
the runs under way end first:

```
uv run af --space personal pause
git pull
make up
uv run af --space personal resume
```

The reason: Temporal continues a run by replaying its history through the code. If the
code now takes different steps than the history shows, the run cannot continue and
stays as it is. Runs here last minutes, so waiting for them is the simple way. A change
that must take effect while runs are under way needs a version marker in the code
(`workflow.patched`); that is for whoever writes the change, and the pull request says
so when it applies.

Updates of the database image are tested against a database made under the first image
(`tests/db/test_pgvector_upgrade.py`). Make a backup before one all the same:
`make backup`, then `make up`.

### After the database image changes

Postgres records which version of the C library's sorting rules each database was built
with. A new image can bring a new one, and then an index built under the old rules may
be in an order the new rules do not agree with. Until the indexes are rebuilt, Postgres
copies no template, so no new database can be made and `make backup-drill` cannot run.

```
make collation-check
```

If it names any database, rebuild them. It stops the app, rebuilds, starts it again, and
records the new version only for what it has just rebuilt:

```
make collation-fix
```

```
make backup-drill
```

A backup made before the update carries the schema of before it, and the drill refuses a
dump whose migration is not the one running. That is the drill doing its job: make a
fresh backup after the update and drill that one. The older file still restores; the
migrations are applied after it.

## The machine is replaced or lost

1. On the new machine: Docker, the repository (`git clone`), the backup files.
2. `make env`, then follow [BACKUP.md](BACKUP.md#getting-it-back): it restores `.env`,
   the private configuration and the database.
3. `make up`, `make audit-check`, `uv run af --space personal mailboxes`.
4. If the old machine may be in someone else's hands: withdraw the iCloud app-specific
   password, remove the app's access in the Google account's security page, revoke the
   Anthropic key, and replace every secret in `.env` (above).

## Not covered here

- A server that is always on, and what stands in front of the gateway there (TLS, a
  private network, a limit on the size of a request). Nothing is deployed outside the
  owner's machine yet ([ADR 0007](adr/0007-private-network-and-oauth.md)).
- Alerts. Nothing tells the owner that something failed; he looks, with the two commands
  above. Sending traces or errors to an outside service was decided against for now
  ([PLAN.md](PLAN.md), M7-6).
