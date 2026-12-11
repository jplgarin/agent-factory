# Checking the audit log

The audit log of each space is a chain: every entry holds the hash of the one before it,
and the database refuses to change or delete an entry ([DATABASE.md](DATABASE.md)). This
page is about the two checks the owner can run on it, and what each can and cannot tell
(PLAN G3, M7).

```
make audit-check
```

runs both, for both spaces.

## Recomputing the log

```
af --space personal audit verify
```

The gateway reads the whole log of the space and recomputes it entry by entry
(`GET /audit/verify`). It says whether every entry follows from the one before and the
log ends where the database says it ends, and if not, at which entry it stops adding up.
The command ends with an error when the log is not intact.

This catches an entry that was edited, removed or put in another place by somebody who
did not recompute everything after it.

It cannot catch somebody who did. Whoever has the rights of the tables' owner, or of the
Postgres superuser, can switch the triggers off, change an old entry, and recompute
every hash after it and the end of the log. The result is a perfect chain, and nothing
inside the database can tell it from the real one. A test does exactly that and shows
this check passing on the forged log.

## Anchors outside the database

So the end of each log is written down somewhere the database cannot reach. Every backup
(`make backup`, [BACKUP.md](BACKUP.md)) adds one line for each space to
`audit-anchors.log` in the backup folder:

```
20261211T223737Z personal 412 9f2c...e1
```

the time, the space, the number of the last entry and its hash. A line is added and no
line is ever changed.

```
bash scripts/backup.sh anchors
```

goes through every line and asks the database for that entry of that space. If the hash
is not the one written down, or the entry is gone, it stops with

```
THE AUDIT LOG WAS CHANGED: entry 412 of personal is not what was written down on ...
```

A log rewritten from end to end has other hashes from the changed entry on, so every
anchor written after that entry no longer matches. The same test that fools the first
check is caught by this one, and so is a log with its end cut off.

## What this does not protect against

- **Somebody who controls the whole machine.** The anchor file is a plain file in the
  backup folder. Whoever can rewrite the database as its owner and also edit that file
  can make them agree. The file is only as far out of reach as the folder is: a folder a
  cloud drive syncs, with the drive keeping earlier versions of a file, is out of reach
  of somebody who only has the database. A folder on the same disk is not much.
- **What happened since the last backup.** Entries after the last anchor are covered by
  the first check only. A backup every night makes that a day.
- **Changes before the first anchor.** An anchor says the log has not changed since it
  was written, not that it was right then.

Sending the end of the log off the machine by another way, such as in the daily digest
once there is a channel to send it over, would close most of the first gap. That is not
built.

## Tests

| What | Where |
|---|---|
| An edited, removed, moved or cut entry is found by recomputing | `tests/unit/test_audit_chain.py`, `tests/db/test_audit_chain.py` |
| The route and the command, and the error when the log is not intact | `tests/db/test_gateway_api.py`, `tests/unit/test_cli_jobs.py` |
| A log rewritten from end to end as the superuser passes the recomputing and is caught by the anchors; so is a log cut short; a line in the anchor file that is no anchor is refused and never run | `tests/db/test_backup_script.py` |
| Both checks against the built stack | `tests/integration/test_stack.py` |
