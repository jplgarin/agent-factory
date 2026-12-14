# Backups

What is backed up, how it is sealed, how to get it back, and what a backup does not hold
(PLAN M7). The short of it: `make backup` writes two sealed files into a folder of the
owner's, `make backup-drill` proves the latest one can be restored, and one passphrase
that the owner keeps somewhere else opens them.

## What a backup holds

| File | What is in it |
|---|---|
| `agent-factory-<time>-db.afbk` | A dump of the `agent_factory` database: the copy of the mailboxes, what was sorted and drafted, the job applications, the audit log, the stored mailbox tokens (which are themselves sealed with the space's key) |
| `agent-factory-<time>-config.afbk` | `.env` and the private configuration folder, without its `.git` |

`.env` is in it because it holds the keys that open the stored mailbox tokens
(`AF_KEK_*`). A restored database without those keys cannot read a mailbox again, and
each mailbox would have to be authorised anew.

Each backup also adds a line for each space to `audit-anchors.log` in the same folder:
where that space's audit log ends at that moment ([AUDIT.md](AUDIT.md)). That file is
not sealed. It holds numbers and hashes and nothing of any message.

Not in it:

- **Temporal's own databases.** The schedules are created again when a worker starts. A
  run that was under way when the backup was made is lost with them.
- **The Excel report**, which is written again from the database.
- **The passphrase.** See below.

## The passphrase

`make env` writes `AF_BACKUP_PASSWORD` into `.env`. Every backup file is sealed with it.

**Copy it into a password manager, or onto paper, the day it is made.** It is the one
thing a backup cannot hold: the backup of `.env` is sealed with it too. If the machine
is lost and the passphrase with it, no backup opens, and nobody can help.

## How a file is sealed

By this project's own code (`integrations/crypto/sealed_stream.py`), with standard parts:
a key made from the passphrase with scrypt, and AES-256-GCM over the file in pieces of
one megabyte, each piece bound to its place and to the file it belongs to. A file that
was changed anywhere, cut short, put together from pieces of others, or opened with
another passphrase does not open, and says so.

Why not an existing backup tool: the first plan named restic. It would have run from an
image this project does not build and could not pin by its digest from where this was
written, with the dump and `.env` in its hands. The sealing is about a hundred lines,
uses the library the project already uses for the mailbox tokens, and every property
above has a test. What is lost is what restic does beyond sealing: no deduplication, so
each backup is the full size.

The dump never touches a disk unsealed: it goes from Postgres through the sealing
command into the file. That command runs in a container of the app's image with no
network, nothing mounted and nothing writable, and reads the passphrase from its
environment, never from a command line. A file gets its name only after it was read back
whole; a backup that fails halfway leaves nothing behind.

The script runs on the owner's machine and not in a container. What makes a dump is the
Postgres superuser, and no container of the app holds that password. A backup container
would need it, or the Docker socket, which is worth more.

## For the owner

Once:

1. Choose a folder that leaves the machine, such as one a cloud drive syncs. The files
   in it are sealed, so the drive's provider can read none of them.
2. Put its full path into `.env` as `AF_BACKUP_DIR_HOST`.
3. Copy `AF_BACKUP_PASSWORD` from `.env` into a password manager.

Then:

```
make backup          # a backup now
make backup-list     # what is in the folder
make backup-drill    # restore the latest into a scratch database, check it, drop it
```

A backup is not made by itself. To have one every night, have the machine's own
scheduler run `make backup` in the repository's folder. The stack has to be running.

Backups older than 30 days are deleted when a new one is made. That is the same 30 days
as [retention](RETENTION.md): a backup would otherwise keep, for as long as it exists,
the text the database has cleared. So text that came from mail is gone from the database
after 30 days and from every backup at most 30 days after that.

## The drill

`make backup-drill` takes the latest dump and:

1. opens all of it, which fails if it was changed or the passphrase is wrong, before a
   byte reaches Postgres;
2. restores it into a scratch database, `af_restore_drill`, next to the running one;
3. checks that it has the same migrations as the running system;
4. checks the audit log: it only ever grows, so the last entry of each space in the
   restored database has to be an entry of the running one, with the same hash;
5. prints how many rows of the main tables were restored, and drops the scratch database.

It changes nothing of the running system. Run it after the first backup, and now and
then after that: a backup nobody has restored is a hope.

## Getting it back

On the same machine, with the stack up:

```
bash scripts/backup.sh restore /path/to/agent-factory-<time>-db.afbk --replace-the-database
make up
```

The script opens all of the file first, stops the app's containers, and replaces the
database in one transaction: a restore that fails leaves the database as it was.

On a new machine: clone the repository, open the `-config.afbk` of the same time to get
`.env` and the configuration back, then `make up`, then the restore above.

```
export AF_BACKUP_PASSWORD='the passphrase'
docker run --rm -i --network none -e AF_BACKUP_PASSWORD agent-factory:dev \
  python -m apps.backup open < agent-factory-<time>-config.afbk | tar -xf -
```

That needs the app's image, which `make up` builds, and `make up` needs an `.env`: run
`make env` first to get a temporary one, open the backup, and put the restored `.env` in
its place before starting again.

After a restore, runs that were under way when the backup was made are shown as running.
The worker closes them as `workflow_lost` within about ten minutes of starting
([DURABILITY.md](DURABILITY.md#runs-whose-workflow-is-gone)).

## What the drill refuses

- A dump whose migration is not the one the database is running. A backup made before an
  update has the schema of before it. Make a fresh one after the update and drill that;
  the older file still restores, with the migrations applied after it.
- A database that cannot be copied because the Postgres image changed the library that
  sorts text ([RUNBOOK.md](RUNBOOK.md#after-the-database-image-changes)).

## Not verified

- **A restore on a new machine**, from nothing. The steps above were not walked through.
- **A restore in place against the built stack.** It was run against a real Postgres
  server with the safeguards checked afterwards (row-level security, the roles' rights),
  and not with the app's containers running around it. The drill, which restores the
  same dump into a scratch database, runs against the built stack in CI.
- **The owner's machine**: a backup folder on Windows through Docker Desktop, and a
  scheduled run.
- **Size and time on a database of months.** The dump is not compressed.
- **The sealing was not reviewed by anybody else.** It is a standard construction made
  of a vetted library's parts, and it is tested, but it is this project's own code.

## Tests

| What | Where |
|---|---|
| What was sealed comes back whole; a changed bit anywhere, a cut at any length, pieces moved, repeated, left out or taken from another file, anything after the end, another passphrase: all refused | `tests/unit/test_sealed_stream.py` |
| The command reads the passphrase from the environment only and prints a reason, never content | `tests/unit/test_backup_command.py` |
| The script against a real Postgres: two sealed files readable by the owner alone, nothing kept when the dump fails, the drill, a drill that stops before it restores when the file does not open, the restore in place with the safeguards intact | `tests/db/test_backup_script.py` |
| A backup and a drill against the built stack, with real Docker | `tests/integration/test_stack.py` |
