# ADR 0006: IMAP library and iCloud behaviour

Status: accepted (2026-11-23), including the deviation from the SPEC 3 wording "async-capable".

## Context

SPEC 3 asks for "a maintained async-capable IMAP library" for iCloud, with `UIDVALIDITY`/`UID` sync and `CONDSTORE`/`MODSEQ` if supported, and categories mapped to folders under `AF/`. Measured 2026-11-23: iCloud advertises before login only `XAPPLEPUSHSERVICE IMAP4 IMAP4rev1 SASL-IR AUTH=ATOKEN AUTH=PLAIN AUTH=ATOKEN2 AUTH=XOAUTH2`; post-login capabilities are unverified.

Candidates (PyPI, 2026-11-23): `aioimaplib` 2.0.3 (async, released 2026-10-13), `imapclient` 4.3.0 (synchronous, released 2026-11-17), `imap-tools` 1.16.0 (synchronous, 2026-10-14).

## Decision

Use **`imapclient`**, called from synchronous Temporal activities that run in the worker's thread pool. The worker stays asyncio-based; only the IMAP activity blocks a thread.

Why: `imapclient` parses IMAP responses (FETCH, flags, UIDs, folder listings) into Python types; `aioimaplib` returns raw protocol lines, so we would write and maintain our own response parser for a security-sensitive path. Temporal's Python SDK runs synchronous activities in a thread pool executor, so non-async I/O does not block other work. The deviation from "async-capable" was approved on 2026-11-23; the rejected alternative was `aioimaplib` with a parser we own.

## iCloud behaviour that follows from IMAP semantics

1. **Sync** per folder (INBOX and the sent folder, found by `SPECIAL-USE \Sent` if advertised, else by name from config): store `UIDVALIDITY` and the highest seen UID. If `UIDVALIDITY` changes, resync the folder and re-match messages by `Message-ID` header. Without `CONDSTORE`, flag changes are detected by fetching flags for a recent window each sync.
2. **Classification is stored in our DB.** `apply_labels` sets an IMAP keyword only if post-login `PERMANENTFLAGS` allows custom keywords; otherwise it changes nothing on the server.
3. **Archive moves** the message to `AF/<category>`, using `MOVE` if advertised, else `COPY` plus `\Deleted` plus `UID EXPUNGE` (needs `UIDPLUS`).
4. **Never a plain `EXPUNGE`.** Without `UIDPLUS`, `EXPUNGE` permanently removes every message flagged `\Deleted` in the folder, including messages flagged by your other mail clients. That would be a delete, which SPEC 5.1 forbids. If neither `MOVE` nor `UIDPLUS` is available after login, `archive` on iCloud is recorded only and does nothing on the server.
5. Messages are referenced by `Message-ID` plus folder, because a move changes the UID.

## Consequences

- iCloud gets fewer server-side effects than Gmail; the digest and the tracker read our DB, so behaviour is consistent across providers.
- Post-login capabilities decide items 2 to 4; they are measured in M5a and recorded in the M5a PR.

## How it will be verified

- Adapter tests against an in-process fake IMAP server and recorded fixtures, covering `UIDVALIDITY` change, missing `MOVE`, and missing `UIDPLUS`.
- A test asserting the adapter never sends a bare `EXPUNGE`.

## Amendment 2026-12-08: what M5a-3 built

M5a-3 built the reading half: the sync of an iCloud mailbox. Labelling, archiving and
everything else that writes come with the mail tools. Where the code differs from the text
above:

- **The activity is asynchronous and the library runs in a thread.** The sync activity is
  the same one for every provider, so it is not a synchronous one. Each exchange with the
  server runs in a worker thread (`asyncio.to_thread`). The effect is the one decided: the
  worker stays asyncio-based and only the IMAP exchange blocks a thread.
- **The highest seen UID is not stored.** A sync is a pass over the last 30 days: the
  server lists the messages of that window with their flags, and a message that is not
  stored is a new one. That covers new mail and changed flags in one step, the way item 1
  says for flags. `UIDVALIDITY` of both folders is the cursor, and part of each message's
  ID, so a change copies the folder again and leaves the rows under the old numbers marked
  as gone. Matching by `Message-ID` is for the parts that refer to a message, which do not
  exist yet.
- **A folder named in the configuration counts for more than the server's mark.** Item 1
  takes the mark first. The owner's own word is taken first here, so that a wrong mark can
  be corrected. No name is guessed. Without either, nothing is copied.
- **Nothing in this part writes**, so item 4 holds trivially: there is no `STORE`, `COPY`,
  `MOVE` or `EXPUNGE` in the code. A folder is opened with `EXAMINE`. A test checks the
  commands a sync sends against a list of the ones that read.
- **The fixtures are not recorded.** The tests use an IMAP server of this project's own on
  a local socket, written from RFC 3501. No real iCloud mailbox had been connected.
- **The post-login capabilities are not measured yet.** `af mailbox check` prints them at
  the first login with a real password. They are to be recorded here and in
  [MAIL_SYNC.md](../MAIL_SYNC.md#not-verified). `PERMANENTFLAGS` is not among them: a
  server answers it for a folder opened for writing, which the sync never does.

## Amendment 2026-12-08: what Apple's server can do

Measured at the first real login, with `af mailbox check`. After a login the server
announces:

`XAPPLEPUSHSERVICE IMAP4 IMAP4rev1 CONDSTORE ENABLE QRESYNC QUOTA XAPPLELITERAL NAMESPACE UIDPLUS UNSELECT SORT ESEARCH ESORT CONTEXT=SORT WITHIN SASL-IR ID IDLE X-APPLE-REMOTE-LINKS LIST-STATUS`

What follows for the items above:

- **Item 3, archive.** There is no `MOVE`. There is `UIDPLUS`. So `archive` on iCloud is
  `COPY`, then `\Deleted` on that message, then `UID EXPUNGE` of that one UID.
- **Item 4.** With `UIDPLUS` a plain `EXPUNGE` is never needed, and the fallback of
  recording an archive without doing it is not needed either.
- **Item 2, keywords.** Still open. `PERMANENTFLAGS` is answered for a folder opened for
  writing, which the sync never does. It is measured when the tools that change an iCloud
  mailbox are built (M5a-4c). The tools that read, of M5a-4a, open a folder with `EXAMINE`
  as the sync does, and the tools of M5a-4b change a Gmail mailbox only.
- **Item 1, sync.** The server has `CONDSTORE` and `QRESYNC`, so it keeps a record of
  changes. M5a-3 was built before that was known and does not use it: it looks at the
  last 30 days again at each sync. Whether to build on the server's record is in
  [PLAN.md](../PLAN.md) as a decision for the owner.
- The folder of sent mail carries the `\Sent` mark in a plain `LIST`, although
  `SPECIAL-USE` is not among the capabilities.

## Amendment 2026-12-08: following the server's record of changes

The owner decided to build on `CONDSTORE`, as SPEC 3 asks where a server has it. Item 1
now reads, for such a server: store, per folder, `UIDVALIDITY`, the number of the last
change (`HIGHESTMODSEQ`), the next UID and the count of messages, and ask for what has a
higher number of change (`UID SEARCH MODSEQ`). Flag changes come from there, and not
from fetching flags for a window.

- **A new message** is asked for by its UID (`UID SEARCH UID <next>:*`), although it has
  a number of change too. Finding new mail then needs nothing beyond RFC 3501.
- **A message that left** has no number such a search finds. It is found by the folder's
  count, and then by asking which of the kept UIDs still exist (`UID SEARCH UID`).
  `QRESYNC` would report it directly (`VANISHED`). It is not used: `imapclient` has no
  way to read that answer short of reaching into its internals, and the count needs no
  extension at all.
- **The passes of the first amendment stay**, for a server without `CONDSTORE`, for a
  folder without numbers of change, and for a server that announces the record and
  refuses to be asked for it.
- **A changed `UIDVALIDITY` resets the copy to the last 30 days**, whichever way the
  mailbox is kept. Matching the old rows to the new ones by `Message-ID` is left to the
  parts that refer to a message.
- Not tried against Apple's server when it was written. Tried the same evening on the
  owner's machine: Apple answers the `STATUS` and the search, a copy made by passes was
  taken over, and new mail and mail that left were found. A kept message read again
  because its flags changed has not been seen yet
  ([MAIL_SYNC.md](../MAIL_SYNC.md#what-following-apples-record-showed-2026-12-08)).
