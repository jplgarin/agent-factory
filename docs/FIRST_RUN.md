# Running it on your own machine for the first time

What it takes to get from a fresh clone to a mailbox that is being copied, with what went
wrong the first time it was done (2026-12-08, Windows with WSL 2 and Docker Desktop) and how
each thing shows itself. The short version is in the [README](../README.md#quick-start).
[MAILBOXES.md](MAILBOXES.md) and [MAIL_SYNC.md](MAIL_SYNC.md) describe what happens inside.

## What you need

| Thing | How to check | If it is missing |
| --- | --- | --- |
| Docker with Compose 2.20 or later | `docker compose version` | Install Docker Desktop. On WSL, see below. |
| uv | `uv --version` | `curl -LsSf https://astral.sh/uv/install.sh \| sh`, then open a new terminal. |
| GNU make | `make --version` | It comes with the usual build tools of your system. |

`make setup` fails with `make: uv: No such file or directory` when uv is missing.

### Docker inside WSL

In a WSL terminal, `docker` only exists when Docker Desktop shares it with that
distribution. Without that, the terminal says
`The command 'docker' could not be found in this WSL 2 distro`.

1. Open Docker Desktop in Windows.
2. Settings, Resources, WSL integration: turn it on for your distribution.
3. Apply and restart, then open a new WSL terminal.

The repository works from a folder of Windows (`/mnt/c/...`). It is slower there than in the
home folder of the distribution.

## The private configuration

The stack reads your profile, preferences, prompts and mailboxes from a folder outside this
repository. `AF_CONFIG_DIR_HOST` in `.env` names it. Until you set it, the stack uses
`config.example`, with its made-up mailboxes.

```
AF_CONFIG_DIR_HOST=/full/path/to/your/configuration
```

**Use the full path.** A relative one is read from the folder of this repository, and one
wrong character is enough: Docker makes an empty folder for a path that does not exist and
says nothing. The first time, the path began with `./` where it needed `../`.

How a wrong path shows itself:

- The space's worker reports itself as not ready, so after about two minutes `make up` ends
  with that worker as unhealthy, and `docker compose ps` shows it so.
- `docker compose logs worker-personal` has a line `configuration_folder_empty`. If the
  folder is there and a file in it is missing or wrong, the line is `configuration_unusable`
  and names the file.

Correct the path in `.env` and run `make up` again: the worker is made again with the right
folder. Before this check existed, the worker started as if the space had no mailboxes, and
`af mailbox auth` answered `unknown_mailbox`.

**The same line with a path that is right** is Docker Desktop's doing. After it or Windows
is restarted it starts the containers before the folders of the machine are ready, and gives
them empty ones that stay empty ([docker/desktop-feedback#731](https://github.com/docker/desktop-feedback/issues/731)).
A worker that is given one does no work, touches no schedule, and ends after three minutes.
Docker then starts it again, with the folder as it is by then. One that loses the folder
while it runs ends within a minute, for the same reason. There is nothing to do but wait; to
not wait, `docker compose restart worker-personal worker-synaption`.

This happened on the night of 2026-12-23. The worker read the empty folder as "switched off",
took away the schedules of the morning, and the owner woke up to no message and no error.

## A port that is taken

The stack publishes one port on `127.0.0.1`, the gateway's. If it is in use, `make up` ends
with `ports are not available: exposing port TCP 127.0.0.1:8000`. Give the stack another one
in `.env`:

| Port | What | Setting |
| --- | --- | --- |
| 8000 | The gateway | `AF_GATEWAY_PORT` |

`make up-debug`, which is for developing and for the tests against the built stack, publishes
four more:

| Port | What | Setting |
| --- | --- | --- |
| 5432 | Postgres | `AF_POSTGRES_PORT` |
| 6379 | Redis | `AF_REDIS_PORT` |
| 7233 | Temporal | `AF_TEMPORAL_PORT` |
| 8080 | Temporal's web page | `AF_TEMPORAL_UI_PORT` |

This only changes where a service can be reached from your machine. Inside the stack nothing
changes. If you move the gateway, tell `af` with `AF_GATEWAY_URL=http://127.0.0.1:<port>`.

## Authorising a mailbox

Create the Google Cloud project as [GOOGLE_OAUTH.md](GOOGLE_OAUTH.md#setting-it-up)
describes, put its client ID and secret into `.env`, and start the stack again. Then:

```sh
export AF_GATEWAY_TOKEN_PERSONAL=$(grep '^AF_GATEWAY_TOKEN_PERSONAL=' .env | cut -d= -f2-)
uv run af --space personal mailboxes
uv run af --space personal mailbox auth personal_gmail --wait 600
```

The first command should list your Google mailboxes as `not authorised`, and an iCloud one
as `no password given`. If it says `this space has no mailboxes`, the worker is not reading
your configuration (see above).

### Authorising from WSL

WSL has no browser of its own, so `af` prints the address and waits. Paste the address into
the browser of Windows and give consent with the account of the mailbox. Google then sends
the browser to `http://127.0.0.1:<port>/...`, which reaches the waiting command inside WSL.
The first time this worked at the first try.

If the browser cannot connect to that address: replace `127.0.0.1` with `localhost` in the
address bar and keep the rest. If that fails too, copy the whole address, open a second WSL
terminal and run `curl '<the address>'`.

The address Google sends you back to holds a code that works once. Do not paste it anywhere
else.

## An iCloud mailbox

It has no consent page. Apple makes a password for this one use, and you give it to the
worker ([MAILBOXES.md](MAILBOXES.md#giving-an-icloud-mailbox-its-password)).

1. At `account.apple.com`, under Sign-In and Security, App-Specific Passwords: generate
   one.
2. Open `.env` and fill in the line that is already there, with the password as Apple
   shows it:

   ```sh
   nano .env        # save with Ctrl+O and Enter, leave with Ctrl+X
   ```

   ```
   AF_ICLOUD_APP_PASSWORD_PERSONAL=...
   ```

   **Fill in the line, do not add one.** `make up` adds every setting that is new, empty,
   at the end of an older `.env`, and says so (`added to .env: ...`). The first time, a
   second line was added by hand, and the file then held two, one of them empty. It did no
   harm, and one line is what the file should have.

3. Start the stack again and have the worker log in once:

   ```sh
   make up
   uv run af --space personal mailbox check personal_icloud
   ```

The check says in words what the mail server answered and what to do about it. The two
things most likely to be wrong the first time:

- **The name.** The worker logs in with the part of the mailbox's address before the @,
  which is what Apple names. If the server refuses a password you know is right, add
  `login:` with the full address to that mailbox in `mailboxes.yaml` and check again. The
  file is read each time, so nothing needs starting again.
- **The folder of sent mail.** If the check says `NO FOLDER FOUND`, it lists the folders.
  Add `sent_folder:` with the right one.

The first time (2026-12-08) neither was needed: Apple took the name and the password at the
first login and marks its folder of sent mail itself.

A password the server refused is not tried again by the sync, so that a wrong one does not
knock on Apple's door every five minutes. Only a check tries it again.

To see whether the password is set without showing it:

```sh
grep -E '^AF_ICLOUD_APP_PASSWORD_PERSONAL=' .env | sed 's/=.\+/=(set)/'
```

It should print one line, ending in `=(set)`. A second line that ends in `=` is the empty
one of a file that has two.

## Watching the first copy

```sh
uv run af --space personal mailboxes
```

```
personal_gmail  gmail  authorised  shadow mode  200 messages  full sync under way  last run 2026-12-08T15:31:26Z: more
```

- `shadow mode` means that no tool changes anything in the mailbox
  ([MAIL_TOOLS.md](MAIL_TOOLS.md#shadow-mode)). Every mailbox starts that way.

- The copy starts at the next 5 minute mark after the authorisation. Until then the line
  still shows the run before it, as `not_authorised`.
- `more` means a run did what one run may do. It is not a problem.
- It is finished when the line says `ok` and no longer `full sync under way`.
- [MAIL_SYNC.md](MAIL_SYNC.md#how-a-run-ends) lists every other word and what to do.

### Reading a mailbox through the mail tools

Once a mailbox has a copy, this reads its newest 10 messages the way an agent would, and
prints how each was read. It prints numbers and nothing out of a message
([MAIL_TOOLS.md](MAIL_TOOLS.md#a-check-the-owner-can-run)):

```sh
docker compose exec worker-personal python -m apps.worker.mail_probe personal_gmail
```

### When the machine sleeps

The brief of the mail, the news and the markets are made up for if the machine wakes within
four hours of their time, and reach the owner late. A fact is not.

**No mail is copied while the machine is suspended.** A sync that was due in that time is
not made up for. It goes on at the next 5 minute mark after waking, from where it stood. If
`last run` shows an old time, compare it with the time the machine woke up before looking
for a fault. To see what Temporal did:

```sh
docker compose run --rm --entrypoint temporal temporal-namespaces \
  schedule describe -n af-personal --schedule-id mail-sync-personal_gmail \
  --address temporal:7233 -o json
```

`missedCatchupWindow` counts the starts that fell into a suspension. `recentActions` lists
the ones that were made, and how each ended.

## What the logs are safe to show

The lines the sync writes hold a mailbox's ID, numbers, an outcome and a time, and nothing
out of a message:

```sh
docker compose logs --since 3h worker-personal | grep -E 'mailbox_synced|mailbox_sync_failed|mailbox_listing_restarted|mailbox_record_refused|mailbox_credential_refused|mailbox_checked|mailboxes_unreadable|sync_schedules_ready|configuration_unusable|configuration_folder_empty|configuration_folder_lost|mail_tool_refused|mail_tool_failed|tool_failed|mcp_connection_failed'
```

After `make up` has replaced a container, its log begins empty: the lines from before went
with the old container. The first line `mailbox_synced` comes with the next start of the
schedule, up to five minutes later.

`.env` holds secrets. Never copy its contents anywhere. To see whether a value is set
without showing it:

```sh
grep -E '^AF_GOOGLE_CLIENT_(ID|SECRET)_PERSONAL=' .env | sed 's/=.\+/=(set)/'
```
