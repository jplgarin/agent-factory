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

## Amendment 2026-12-09: what M5a-4c built

The three tools that change a message now work on an iCloud mailbox
([MAIL_TOOLS.md](../MAIL_TOOLS.md#what-a-tool-does-to-an-icloud-mailbox-outside-shadow-mode)).
Where that departs from the items above, it says so here.

- **Item 2, keywords: none is set, and `PERMANENTFLAGS` is not asked for.** This departs
  from the item. A label has to be kept in the database in any case, for a server that
  keeps no keywords, and whether Apple's keeps them was never measured. A keyword would
  be a second place for the same fact. So `mail.apply_labels` changes nothing at the
  server: it asks whether the message is there, and the label is kept in the record of
  what the tools did (`mail_actions`). If a reason for keywords appears, such as a mail
  program that shows them, this can be taken up again.
- **Item 3, archive, is built as written.** A server with `MOVE` gets `UID MOVE`. Apple's
  gets `UID COPY`, then `\Deleted` on that one message, then `UID EXPUNGE` of that one
  UID. The message is marked only after the server has confirmed the copy with `COPYUID`
  (RFC 4315) naming that message. The library does not hand back that confirmation, so
  it is read from the connection underneath it, after throwing away any older one.
- **Which folder.** The item says `AF/<category>` and not where the category comes from.
  It is the label the message was given last, read from `mail_actions`. A message that
  was given none is not archived, and the tool says that it needs a label first. The
  folder is made if it is missing, and a folder that differs only in its letters is used
  as it is.
- **Item 4 holds, and goes further.** A plain `EXPUNGE` is never sent, and neither is
  `CLOSE`, which does the same to a folder opened for writing. A connection ends with
  `LOGOUT`. For a server with neither `MOVE` nor `UIDPLUS` the item says to record the
  archive and do nothing. Built instead: the tool refuses, and nothing is recorded as
  done. Apple's server has `UIDPLUS`, so this is not its case.
- **A message marked `\Deleted` is not filed.** Its copy would carry the mark, and the
  copy would be what another mail program removes.
- **Item 5, `Message-ID` plus folder, is not built.** A message is still named by its
  folder, the folder's `UIDVALIDITY` and its UID. A label is kept under that name, so a
  folder that is numbered anew forgets the labels of its messages.
- **A module of its own.** What changes a mailbox is in `integrations/mail/imap_changes.py`.
  The sync and the tools that read use `integrations/mail/imap.py`, which still opens every
  folder with `EXAMINE` and sends nothing that changes one.
- **Tested** against the project's IMAP server on a local socket, which now does what
  `EXPUNGE` and `CLOSE` do, so that a test would lose a message if either were sent.
  **Not tried against Apple's server** when it was written. Tried the same evening on the
  owner's iCloud mailbox, on one message sent for it: Apple made the folder, confirmed the
  copy with `COPYUID`, and the message left the inbox
  ([MAIL_TOOLS.md](../MAIL_TOOLS.md#what-the-first-real-change-showed-2026-12-09)).

## Amendment 2026-12-09: a draft is a message appended to the drafts' folder

Decided while building M5a-4d-2. The decision above did not speak of drafts.

- **`mail.create_draft` appends one message** to the folder for drafts, with the flags
  `\Draft` and `\Seen`. `APPEND` is the one command this adds to what the tools may send.
- **The folder is never guessed from a name, and never made.** It is the one the owner
  named as `drafts_folder`, or else the one the server marks. Without either there is no
  draft. The first try on the owner's iCloud mailbox, on 2026-12-10, found no marked
  folder, which is why the owner can name one.
- **A draft is found again by its `Message-ID`**, with a search of that folder opened
  read-only. An IMAP server keeps a message as it was handed over, which Gmail does not
  ([MAIL_TOOLS.md](../MAIL_TOOLS.md#what-the-first-real-draft-showed-2026-12-09)).
- **It is in the same module** as the other things that change a mailbox,
  `integrations/mail/imap_changes.py`, and uses a connection of its own, like they do.
- **Tested** against the project's IMAP server, which now takes an `APPEND` and searches by
  a header. **Not tried against Apple's server.**

## Amendment 2026-12-10: a draft the owner has sent leaves over SMTP

An IMAP server does not send. The owner's send of a draft
([MAIL_SENDING.md](../MAIL_SENDING.md)) hands the reply to Apple's server for sending,
and does around it what a mail program does.

- **SMTP is spoken by `smtplib` of the standard library.** No dependency is added. It
  blocks, like the IMAP library, and runs in a thread. `integrations/mail/smtp.py` is the
  one place that uses it.
- **The server is the one Apple names**: `smtp.mail.me.com`, port 587, encrypted with
  `STARTTLS` before anything else is said, with the mailbox's whole address and the
  app-specific password. Apple's page of server settings was read on 2026-12-10.
- **One connection hands over one message for one recipient.** It says for certain when
  nothing was sent: every refusal comes before the server took the message. Only a
  message that was handed over whole and got no answer is not known.
- **Three more things happen in the mailbox**, all in `imap_changes.py`. Before the send
  the draft is read with `BODY.PEEK` and compared with the reply. After it, what went
  out is appended to the folder of sent mail, unless a search finds it there. Then the
  draft is taken out of the drafts' folder with `UID EXPUNGE` of its own number.
- **`APPEND` to the folder of sent mail is new**, next to the one to the drafts' folder.
  Nothing else is appended to. `EXPUNGE` and `CLOSE` are still never sent, and a server
  without `UID EXPUNGE` keeps the draft.
- **No mail tool reaches any of this.** The tools are handed a connection that can
  change one message or write one draft. Only the owner's send is handed one that can
  also send.

Not verified: everything about Apple's sending server
([MAIL_SENDING.md](../MAIL_SENDING.md#not-verified)).
