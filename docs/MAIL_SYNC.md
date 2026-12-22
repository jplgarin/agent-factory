# Mail sync: a copy of each mailbox, kept up to date

How the system reads a mailbox and keeps a copy of its inbox and sent mail (SPEC 1, 3 and
5.2, ADR 0001 decision 8, ADR 0006). This is the second and third part of M5a: Gmail, and
iCloud Mail over IMAP, behind one interface. The tools an agent reads mail with are in
[MAIL_TOOLS.md](MAIL_TOOLS.md).
[MAILBOXES.md](MAILBOXES.md) describes how a mailbox is configured and authorised.

| Part | Where |
| --- | --- |
| The interface to a mailbox | `core/mail/provider.py` |
| What is kept about a message, and where a sync stands | `core/mail/models.py` |
| The sync itself, the same for every provider | `core/mail/sync.py` |
| Gmail behind that interface | `integrations/mail/gmail.py` |
| iCloud Mail behind that interface, over IMAP | `integrations/mail/imap.py` |
| The stored copy | `db/mail.py`, migrations `0007` and `0008` |
| Access tokens, the iCloud password and one run of the sync, inside the worker | `apps/worker/mail_sync.py` |
| The workflows and the schedules | `apps/worker/mail_workflows.py`, `apps/worker/schedules.py` |
| What the owner is told | `GET /mailboxes`, `af mailboxes`, `af mailbox check` |

## What is kept

One row per message in `mail_messages`: the provider's ID, the thread, the `Message-ID`
header, sender, recipients, subject, a snippet of at most 500 characters, the date, the labels
and the size. **No body.** A body is fetched when a tool needs it, which comes with the mail
tools.

- **Inbox and sent mail**, of the last 30 days when a mailbox is first synced, or of as
  far back as the owner asks ([How far back](#how-far-back)). Drafts, spam and the bin
  are not copied.
- Sender, subject and snippet are text written by other people. They are stored and shown,
  and never followed as instructions (SPEC 2.5). Each is cut to a fixed length, and the
  database refuses a longer one.
- A message that is archived keeps its row, with `in_inbox` false and its new labels. A
  message that was deleted for good, or that a full sync no longer finds, gets `gone_at`.
  Nothing is deleted from the table: removing old rows is the retention job's work in M7.
- What a tool should treat as "in the mailbox now" is `gone_at IS NULL` together with
  `in_inbox` or `in_sent`.
- **An iCloud mailbox is kept a little differently**, because IMAP offers less: a message
  has no thread and no snippet, and its labels are its IMAP flags. See
  [iCloud Mail](#icloud-mail-imap).
- **What the provider found out about the sender**, as one word (`sender_check`). See
  [Who really sent it](#who-really-sent-it).

## How far back

`AF_MAIL_WINDOW_DAYS_PERSONAL` and `AF_MAIL_WINDOW_DAYS_SYNAPTION` in `.env`, 30 days
unless the owner says otherwise, at most ten years. The window is the one thing that
decides what exists for the rest of the system: **what is older than it was never copied,
so no tool, no digest and no job tracker can find it.**

| He does | What happens |
|---|---|
| Raises it and starts the stack again | The mailbox is copied again, once, from the new day on. The rows already there are kept and refreshed, nothing is marked gone, and no message is sorted again: sorting only looks at the last 48 hours ([MAIL_TRIAGE.md](MAIL_TRIAGE.md#which-messages)). The job tracker then goes through what is new to the copy, which costs what it costs ([JOB_TRACKER.md](JOB_TRACKER.md#looking-back)) |
| Lowers it | Nothing. What is copied stays, and nothing is deleted. The next time a mailbox is copied in full it reaches back that far |
| Leaves it | Nothing |

How far back a mailbox has been copied is stored with its sync state
(`mail_sync_state.window_days`, migration `0020`), and `af mailboxes` says it next to the
message count. A state stored before this was a setting carries 30, the only value it
could have had, so raising the window reaches those mailboxes too.

Copying costs nothing in money: no model reads anything here, and no body is stored.
It costs time. One run fetches at most 100 messages and the schedule starts a run every
five minutes, so about 1200 messages an hour for each mailbox, in the background. A year
of a busy mailbox is a night's work.

## Who really sent it

A sender line is what the sender wrote, and anyone can write any address into it. The
server that takes a message in checks it against what the domain of that address
publishes (SPF, DKIM, DMARC) and writes what it found into an `Authentication-Results`
header of its own (RFC 8601). That header is the one thing about a message its sender
does not write. The sync reads it with the other headers and keeps one word:

| `sender_check` | Meaning |
| --- | --- |
| `passed` | The domain of the address vouches for the message (DMARC pass, for the address that is shown). The address was not borrowed. It says nothing about whose address it is: a crook's own domain passes too |
| `failed` | The domain publishes how its mail is recognised, and this message is not recognised (DMARC fail) |
| `silent` | The provider wrote down its checks and none is a verdict on the address: the domain publishes nothing, or the check could not be made |
| empty | Not read: a copy from before this, a message of sent mail, or one the provider wrote no result into |

A sender can put such a header into his own message. Two rules keep his from counting
(`core/mail/sender_check.py`):

- Each header names the server that wrote it. Only the provider's own names count
  (`mx.google.com` for Gmail, names under `icloud.com` for iCloud), and only the headers
  at the very top: the provider's are put above what the message brought, so the first
  header by anyone else ends the reading. A comment or a quoted value inside the
  provider's own header, where it repeats parts of the message, reads as nothing.
- **A pass opens nothing.** If the provider wrote no header at all, a forged one would
  be the topmost. So nothing here treats a message better because its check passed, and
  no agent is told of a pass. A failure is the only word that changes anything
  ([MAIL_TRIAGE.md](MAIL_TRIAGE.md#how-one-message-is-sorted)), and a sender gains nothing
  by forging one.

Nothing of the header is kept but the word. `af mailboxes` says for how many messages
of a mailbox the word was read, and how many of those failed.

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

### Passes, for a mailbox without a record of changes

Gmail keeps a record of what changed. So does Apple's mail server, and an iCloud mailbox
is followed the same way: see
[Following Apple's record of changes](#following-apples-record-of-changes). Plain IMAP
keeps none. A mailbox on a server like that has no incremental phase to speak of. It is
kept up to date by looking at the window again, one pass after the other, every time its
schedule starts it. The passes are also the way out when a server announces a record and
then refuses to be asked for it.

1. Ask the provider how it numbers its messages now, and store that as the cursor. If it
   differs from the cursor of the pass before, every message has a new number: the pass
   copies everything again and says so (`resynced`).
2. List the window, page by page. The listing says, for each message, a short **stamp** of
   its state. A message that is stored with the same stamp is not fetched: it is only
   marked as seen by this pass. A message that is new, or whose stamp differs, is fetched
   and stored.
3. After the last page, mark as gone every stored message this pass did not come across.

A pass can take more than one run. A run that continues one first asks whether the
numbering is still the one the pass began with. If it is not, the pass begins again: where
it stood was a place in the old numbering.

The differences from a full sync of Gmail, and why:

- **Nothing outside the window stays in the copy.** A message that grows older than 30
  days leaves it, marked as gone. With a record of changes such a message is still
  followed. Without one, nothing would ever look at it again, and the copy would go on
  saying what was true the last time it was seen.
- **A pass that changed nothing reads no message.** It costs a listing of flags.
- The phase stored between two passes is `incremental`, which here means "up to date as of
  the last pass". While a pass is under way it is `full`.

Everything below holds for passes as well.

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
| Fetch a message | `users.messages.get` with `format=metadata` and six headers | 20 |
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

## iCloud Mail (IMAP)

Written from RFC 3501 and from Apple's page "iCloud Mail server settings for other email
client apps", read on 2026-12-08: `imap.mail.me.com`, port 993, SSL required. The library
is `imapclient` (ADR 0006). A real iCloud mailbox was first connected on 2026-12-08:
[what that showed](#what-the-first-real-icloud-sync-showed-2026-12-08).

| Step | IMAP command |
| --- | --- |
| Log in | `LOGIN`, over TLS from the first byte, with the server's certificate checked |
| Find the two folders | `LIST "" "*"` |
| How a folder numbers its messages | `EXAMINE`, which answers `UIDVALIDITY` |
| Where a folder stands in the record of changes | `STATUS <folder> (UIDVALIDITY UIDNEXT MESSAGES HIGHESTMODSEQ)` |
| List the window of a folder | `UID SEARCH SINCE <day>`, once per connection |
| The flags of a page of messages, 100 per page | `UID FETCH <uids> (FLAGS)` |
| Fetch a message | `UID FETCH <uid> (FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT MESSAGE-ID AUTHENTICATION-RESULTS)])` |
| What arrived since a UID | `UID SEARCH UID <uid>:*` |
| Whose flags changed since a number of change | `UID SEARCH MODSEQ <number>` |
| Which of the kept messages are still there | `UID SEARCH UID <uids>` |
| Leave | `LOGOUT` |

- **These are all the commands there are.** A folder is opened with `EXAMINE`, which is
  read-only, and never with `SELECT`. A header is read with `BODY.PEEK`, which does not mark
  the message as read. Nothing is stored, flagged, copied, moved, appended or expunged. A
  test runs a sync against an IMAP server that writes down every command, and checks the
  list. The mail tools that change a message use connections of their own, in a module
  the sync does not use ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-a-tool-does-to-an-icloud-mailbox-outside-shadow-mode)).
- **Two folders are copied: `INBOX` and the folder of sent mail.** That one is the folder
  named as `sent_folder` in `mailboxes.yaml`, if there is such a folder, and otherwise the
  folder the server marks as `\Sent`. No name is guessed. If neither exists, nothing is
  copied and every run ends as `unavailable (no sent folder)`: half a copy would look like
  a whole one. `af mailbox check` then lists the folders, so that one can be named.
- **A message's ID** is the folder, the folder's `UIDVALIDITY` and the message's UID, such
  as `inbox.1700000000.4127`. For sent mail the first part carries a short hash of the
  folder's name, so that naming another folder never mixes two folders' numbers.
- **When a server numbers a folder anew** it changes `UIDVALIDITY` (RFC 3501). Every ID of
  that folder is then new: the mailbox is looked at in full again, the rows under the old
  numbers are marked as gone, and the run says `resynced`. That resets the copy to the
  last 30 days, also for a mailbox that is followed: an older row has a name that means
  nothing any more. The `Message-ID` header is what stays the same, and is what later
  parts match messages by (ADR 0006).
- **The stamp of a message is a hash of its flags.** A message on an IMAP server never
  changes apart from them. The `\Recent` flag is left out: a server sets it for one
  session.
- **The window is counted in whole days.** `SEARCH SINCE` goes by the day a message
  arrived, without the time.
- **Each run is one connection**: log in, do the run, log out. During a first copy that is
  a login every 30 seconds for a few minutes, afterwards one every 5 minutes.
- **A header is whatever its sender wrote.** Encoded words are decoded, a header the parser
  fails on is kept as it was sent, and everything is cut to the lengths a row allows.
- Everything that goes wrong in an exchange with the server ends the run as `unavailable`
  with a fixed word of this code, such as `no answer`. What the library's error says is
  dropped, because it can quote the server's answer, and that can quote a message.

### Following Apple's record of changes

Apple's server numbers every change in a folder (`CONDSTORE`, RFC 7162): a message that
arrives, and a message whose flags change, takes the next number. SPEC 3 asks for the sync
to use such a record where a server keeps one. An iCloud mailbox is therefore copied once,
like a Gmail one, and after that asked what changed.

**Where the sync stands** is, for each of the two folders: its `UIDVALIDITY`, the number of
its last change, its next UID and how many messages it holds. All four come from one
`STATUS` per folder, asked right after the login. Together they are the cursor.

**A run that finds the same four numbers again is done.** It has sent the login, the list
of folders and two `STATUS` commands, and nothing else.

**When they differ**, the folder is opened and asked two things:

- **Which messages have a UID at or above the cursor's next UID.** Those are new. Each is
  read and stored.
- **Which messages have a higher number of change than the cursor's.** One that the copy
  holds was flagged or unflagged, and is read again. One that the copy does not hold, an
  old one that somebody touched, is left alone. The copy holds the 30 days before the
  first sync and everything that arrived since, and does not grow backwards.

**A message that left the folder**, deleted or moved elsewhere, has no number that this
search would find. That one left shows in the count: the folder holds fewer messages than
it did, with the new ones counted in. Only then, the server is asked which of the kept
messages are still there, by their UIDs, and the missing ones are marked as gone. This
does not depend on whether a server numbers a removal. A message that leaves during the
seconds a run takes is found by the next run.

What each finding rests on:

| What | How it is found | Needs the record of changes |
| --- | --- | --- |
| A new message | The folder's next UID moved. A search by UID says which arrived. | No |
| A message that left | The folder's count. A search by UID says which is missing. | No |
| A kept message that was flagged or unflagged | Its number of change | Yes |

New mail and mail that left are found with commands every IMAP server has. Only the flags
of a kept message rest on the numbers of change. If Apple's numbers turn out to behave
differently from RFC 7162 in a way that no test here foresaw, the worst is a kept message
that shows old flags.

What this changes compared with the passes:

- **A message that grows older than 30 days stays in the copy**, and the copy goes on
  hearing of what happens to it: read on a phone six weeks later, deleted two months
  later.
- **Changes are reported in pages of 50**, one folder after the other, and the cursor
  moves only when all of them have been stored. A run that is cut off loses nothing.
- **A message that arrives while a long round of changes is being worked through** may be
  read twice. Storing a message twice changes nothing.

When following is used, and when it is not:

| The server | The mailbox is |
| --- | --- |
| announces `CONDSTORE` and answers `STATUS` with a number of change for both folders | followed |
| does not announce `CONDSTORE` | kept up to date by passes |
| announces it, and refuses the `STATUS`, or answers 0 for a folder (RFC 7162: no numbers there) | kept up to date by passes |
| announces it, answers the `STATUS`, and refuses the search for what changed | looked at in full in that same run, by a pass. The worker's log has a line `mailbox_record_refused`. Nothing remembers the refusal: the next run asks again, so the log of such a mailbox says `resynced` at every run that finds a change. |

The last row is there because none of this could be tried against Apple's server while it
was written. Whatever a server answers, the copy stays as right as the passes keep it.
`af mailbox check` says which of the two ways a mailbox is kept. Apple's server turned
out to be of the first row:
[what following showed](#what-following-apples-record-showed-2026-12-08).

**A copy that was made by passes is taken over as it is.** Its cursor is not one of the
record, so the first run looks at the last 30 days once more, by the flags alone: nothing
is read again and nothing is lost. That run says `resynced`. The owner's own copy was
taken over this way.

`QRESYNC`, which Apple's server also announces, would report the messages that left
directly. It is not used: the library has no way to read that answer, and the count
together with a search by UID does the same with commands every IMAP server has.

How a refused login is read. It matters, because a server counts the logins it refuses:

| The server answers `LOGIN` with | It is treated as | What happens |
| --- | --- | --- |
| `NO`, with `[AUTHENTICATIONFAILED]` or any other code, or with none | The name or the password is wrong. | `credential_refused`. Nothing is tried again until a check goes through. |
| `NO [UNAVAILABLE]`, `[INUSE]` or `[SERVERBUG]` (RFC 5530) | The server's own trouble. | `unavailable`. The next run tries again. |
| `BAD`, `BYE`, no answer, a broken connection | Not an answer about the password. | `unavailable`. The next run tries again. |

A refusal without a code is taken at its word. The other way round, a wrong password would
be tried every five minutes for ever.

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

## The iCloud password

An iCloud mailbox has no token. It has an **app-specific password**, which Apple makes for
one app and which can be withdrawn on its own
([MAILBOXES.md](MAILBOXES.md#giving-an-icloud-mailbox-its-password)).

- It is in `.env` as `AF_ICLOUD_APP_PASSWORD_<SPACE>` and reaches that space's worker and
  nobody else. **It is not stored**: not in the database, not in a workflow, not in a log
  (ADR 0005). The worker holds it in memory and sends it to the mail server over TLS.
- A space is given one password, so it can hold one iCloud mailbox. With two, neither is
  synced, and both say `not_configured (one password several mailboxes)`.

### When the mail server refuses the password

1. The refusal is noted (`mail_sync_state.refused_at`), with an entry in the audit log
   (`mailbox_auth`, stage `password_refused`). This happens once.
2. From then on a sync of that mailbox ends as `credential_refused` **without logging in
   again**, also after the worker is started again.
3. `af mailboxes` shows `PASSWORD REFUSED`. What was copied before stays.
4. `af mailbox check <mailbox id>` logs in once, because you ask. If the server takes the
   password, the refusal is lifted and the sync goes on within 5 minutes. If not, nothing
   changes.

So after a refusal: put the right password into `.env`, run `make up`, and run the check.
A server that cannot be reached is not held against the password: such a run ends as
`unavailable`, and the next one tries again.

### What a refused iCloud password looks like (2026-12-22)

Seen for real, and the plan had been waiting for it since the first login was accepted.
The owner changed his Apple ID password, and Apple revoked the app-specific password
along with it: every app-specific password of an account goes when the account's own
password changes. So nothing in the code had broken.

What Apple answers is `AUTHENTICATIONFAILED`, tagged, on the `LOGIN` itself, with no
hint of which of the two is wrong. `af mailbox check` therefore says "the mail server
REFUSES the name or the password", which is as much as the server said, and goes on to
name both things it could be: the password in `.env` and a `login:` that is not the full
address.

What the design above was for happened as written. The sync ended as
`credential_refused` and offered Apple nothing again until the owner asked for a check,
which is what keeps a wrong password from being tried in a loop against an account that
can be locked. The last good sync stayed on record, so how long the mailbox had been
refused could be read off `af mailboxes` at a glance.

One thing to keep in mind from this: the app-specific password is the only part of the
system that something outside it can invalidate without warning. Changing the Apple ID
password means generating a new one.

## Schedules

Each worker sets up one Temporal schedule per mailbox of its space when it starts, named
`mail-sync-<mailbox id>`, in its own namespace.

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
  `not_authorised`, and begins to work within 5 minutes of the authorisation. The same goes
  for an iCloud mailbox whose worker was given no password: `not_configured`.

## How a run ends

Every run ends with one word. It is stored with the time, so the last one is always visible.

| Outcome | Meaning | What to do |
| --- | --- | --- |
| `ok` | The copy is up to date. | |
| `more` | The run did what one run may do. The next continues. | |
| `not_authorised` | No credential is stored for the mailbox. | `af mailbox auth <mailbox id>` |
| `credential_refused` | Google refuses the stored token, or the mail server the iCloud password. | Google: `af mailbox auth <mailbox id>`. iCloud: the right password into `.env`, `make up`, then `af mailbox check <mailbox id>`. |
| `client_refused` | Google refuses the project's client. | Check the client ID and secret in `.env`. |
| `access_refused` | Gmail refused a token Google had just issued. | Nothing. It is tried again. |
| `not_configured` | The worker has no key or no Google client, its key does not open the credential, or its mailboxes file cannot be read. For iCloud: the worker was given no password, or the space has more than one iCloud mailbox. | Check `.env` and the file. |
| `rate_limited` | Gmail asked for fewer requests. | Nothing. It is tried again. |
| `unavailable` | No usable answer. With `accessNotConfigured`: the Gmail API is not enabled in the Google Cloud project. With `no sent folder`: no folder of sent mail was found in an iCloud mailbox. | Enable the API, name the folder, or wait. |
| `timed_out` | The run took longer than 3 minutes. | Nothing. What it stored stays. |
| `failed` | An error nobody foresaw. The worker's log has it. | Look at the log. |
| `unknown_mailbox`, `not_supported` | The mailbox is not in the configuration, or is of a kind that has no sync. | |

## What the owner sees

```sh
af --space personal mailboxes
```

```
personal_gmail  gmail  authorised  shadow mode  412 messages  last run 2026-12-07T12:05:00Z: ok
personal_icloud  icloud  password given  shadow mode  57 messages  last run 2026-12-07T12:05:00Z: ok
```

An iCloud mailbox is not authorised in a browser, so its words are others: `no password
given` while its worker has none, and `password given` when it has.

`shadow mode` means that no tool changes anything in the mailbox. A mailbox whose owner
switched that off shows `LIVE` in its place ([MAIL_TOOLS.md](MAIL_TOOLS.md#shadow-mode)).

A run that went wrong shows its outcome, Google's word for it where there is one, and when
the last good run was:

```
personal_gmail  gmail  authorised  shadow mode  412 messages  last run 2026-12-07T12:10:00Z: unavailable (accessNotConfigured)  last good run 2026-12-07T12:05:00Z
personal_gmail  gmail  NEEDS AUTHORISING AGAIN (af mailbox auth personal_gmail)  shadow mode  412 messages  last run 2026-12-07T12:10:00Z: credential_refused  last good run 2026-12-07T12:05:00Z
personal_icloud  icloud  PASSWORD REFUSED (af mailbox check personal_icloud)  shadow mode  57 messages  last run 2026-12-07T12:10:00Z: credential_refused (AUTHENTICATIONFAILED)  last good run 2026-12-07T12:05:00Z
```

`af mailbox check` logs in to an iCloud mailbox's server once and says what it answered:

```sh
af --space personal mailbox check personal_icloud
```

```
personal_icloud: the mail server accepts the password
sent mail: the folder marked by the server
Its sync starts with the next run, within five minutes.
changes: the server keeps a record of them, and the sync follows it
the server says it can: IMAP4REV1 UIDPLUS ...
```

It ends with an error code when the password is refused, when the server was not reached,
or when no folder of sent mail was found. The last line is what the server says it can do
after the login, which decides how later parts archive and label on iCloud (ADR 0006).

The gateway does not know any of this itself. `GET /mailboxes` and
`POST /mailboxes/{mailbox_id}/check` ask the space's worker through a short workflow, like
the authorisation does. The answers name a mailbox by its ID and hold no address and
nothing out of a message. A check that finds no folder of sent mail lists the names of the
mailbox's folders, and nothing else of it.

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
| The space's worker | The access token and the iCloud password, in memory. Headers and snippets of the messages it syncs. | A body, during a sync. |
| The database | Headers, snippets and labels. The refresh token as ciphertext. | An access token, the iCloud password, a body. |
| Temporal's history | The mailbox ID, counts and the outcome. | Any token or password, any address, anything out of a message. |
| The gateway | The status of each mailbox, when the owner asks. | Any token or password, any address, any message. |
| The log | The mailbox ID, counts and the outcome. | The same as Temporal. |

Tests read the workflows' histories back from Temporal, and capture the log of a sync, and
check that no token, password, address, subject or sender is in them.

The IMAP library can write down every line it sends and receives. It does so at the
`DEBUG` level of the log, and those lines are the mailbox itself. Its log is therefore
never taken below warnings, whatever level the worker is run at.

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
- **Labels are Gmail's label IDs**, such as `INBOX` or `Label_12`. `mail.list_labels` gives
  their names ([MAIL_TOOLS.md](MAIL_TOOLS.md)).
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
- **On a server without a record of changes, a message older than 30 days is marked as
  gone although it may still be in the inbox.** For such a mailbox `gone_at` also means "no
  longer watched". Apple's server keeps a record, so this does not apply to iCloud while
  it is followed.
- **A message that moves between two IMAP folders is a new message there**, with a new ID.
  One that is moved out of the inbox into another folder is marked as gone, where Gmail's
  archived message keeps its row.
- **A clock that is set back between two passes makes the passes skip until it has caught
  up.** What a pass has seen is told apart by time. Nothing is lost or marked wrongly: the
  copy is only not refreshed during that time.
- **Updating the stack in the middle of a run cuts that run off.** `make up` replaces the
  worker. Until the schedule starts the next run, `af mailboxes` shows the run before as
  the last one, with `full sync under way` if a pass was cut, and the new worker's log has
  no line of a sync. The next run goes on from where the cut one stood. Seen on
  2026-12-08.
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
- **No request was refused for rate.** A run of 100 messages took about half a minute.
- **Six runs took 5 minutes and 6 seconds**, so the first start ran into the second, which
  the schedule left out. The pace was half of what this page said. A start is now bounded
  by time as well as by a number of runs (see Schedules).
- **The machine was suspended in the middle of the first sync**, for almost two hours.
  Temporal counted the starts that fell into that time as missed and dropped them, the
  sync went on at the next 5 minute mark, and nothing was lost. The stored page token was
  still taken after that time.
- **The first copy ended with 1698 messages, and the sync went on to follow changes.** The
  run of 18:05 UTC ended as `ok` within about a second, with the full sync over. For a run
  to end that way `history.list` has to answer, so the fourth method of the fake agrees
  with the real one at least that far.

## What the first real iCloud sync showed (2026-12-08)

A personal iCloud mailbox was given its app-specific password and checked on the owner's own
machine, a few minutes after M5a-3 was merged. Nothing of this part had met Apple's server
before.

- **Apple took the name and the password at the first login.** The name was the default:
  the part of the address before the @, as Apple's page says.
- **Apple marks its folder of sent mail.** The check found it by the server's mark, with no
  `sent_folder` in the configuration. The capabilities below do not list `SPECIAL-USE`, so
  the mark comes without that being announced.
- **What the server says it can do after a login**, which ADR 0006 asked to be measured:

  `XAPPLEPUSHSERVICE IMAP4 IMAP4rev1 CONDSTORE ENABLE QRESYNC QUOTA XAPPLELITERAL NAMESPACE UIDPLUS UNSELECT SORT ESEARCH ESORT CONTEXT=SORT WITHIN SASL-IR ID IDLE X-APPLE-REMOTE-LINKS LIST-STATUS`

  It has `UIDPLUS` and no `MOVE`, so archiving on iCloud will copy a message and then
  remove exactly that one (ADR 0006 item 3), and a plain `EXPUNGE` is never needed. It has
  `CONDSTORE` and `QRESYNC`, so Apple does keep a record of changes. The owner decided the
  same day to build on it:
  [Following Apple's record of changes](#following-apples-record-of-changes).
- **The first copy began against the real server and went as planned.** When the owner
  looked, some four minutes after its first start, 400 messages had been copied and the
  last run had ended as `more`: four runs of 100, about half a minute each. So Apple's
  server answers the commands of the table above the way the project's own IMAP server
  does: the search by day, the flags of a page, and a message's headers.
- **The first copy ended with 678 messages**, and the pass after it, at 19:55 UTC, ended as
  `ok` five seconds after its start. So a pass over a mailbox in which little or nothing
  changed is quick against the real server too.
- **In the same hours the Gmail copy grew from 1698 to 1701 messages** while it was only
  following changes. So new mail arrives through Google's record of changes.

## What following Apple's record showed (2026-12-08)

M5a-3b was merged the same evening and installed on the owner's machine at about 21:25 UTC.
Nothing of it had met Apple's server before. The figures are from `af mailboxes` and from
the worker's lines `mailbox_synced`.

- **Apple says where a folder stands, with a number of change.** `af mailbox check` said
  `changes: the server keeps a record of them, and the sync follows it`. It says so only
  when `STATUS` answered a number of change above 0 for both folders.
- **The copy made by passes was taken over without reading a message again.** The run of
  21:30 ended as `ok` six seconds after its start, with `resynced` set, 0 fetched, 0 stored
  and 0 gone. The copy held 679 messages before and after.
- **The update fell into a run.** `make up` replaced the worker at about 21:25:00, when the
  schedule had just started a pass. Four minutes later `af mailboxes` still showed the run
  of 21:20 as the last one, with `full sync under way`, and the new worker's log had no
  line of a sync. That is what a pass cut off by the restart leaves behind. The run of
  21:30 went on from there and took the copy over, within the six seconds above.
- **Apple answers the search for what changed, and new mail and mail that left are found.**
  The owner sent a message to the mailbox and deleted another one from its inbox. The run
  of 21:45 ended as `ok` with 1 fetched, 1 stored and 1 gone, `resynced` not set, and the
  log has no line `mailbox_record_refused`. The copy stayed at 679: one more and one less.
  So Apple's next UID moves when a message arrives, and its count of a folder falls when
  one leaves.
- **A run that finds nothing changed is over two to four seconds after the schedule starts
  it**, the login included. The five such runs between 21:35 and 22:00 fetched nothing.
- **Not seen: a kept message read again because its flags changed.** No run of that
  evening read a message the copy already held. Whether one was flagged or unflagged
  during that time is not known for certain, so this says nothing either way. It is the
  one finding that rests on Apple's numbers of change.
- **Gmail reads a copied message again when its record of changes names it.** The Gmail
  run of 21:45 fetched and stored 13 messages, and the copy grew by one, from 1703 to
  1704. So twelve of them were already in the copy. What had changed about them was not
  looked at.

## Not verified

- **What a real record of changes holds, beyond new mail and changed messages.** New
  messages have arrived through `history.list`, and twelve copied messages were read again
  in one run because the record named them, as said above. What had changed about them
  was not looked at, and a deleted message has not been seen to be marked as gone with a
  real mailbox.
- **The fake Gmail was written from Google's reference**, not recorded from a mailbox. The
  first real sync agrees with it as far as said above.
- **The quota figures and the 404 for an old `historyId`** are from Google's pages, read on
  2026-12-07. Neither has been provoked against the real API.
- **Whether a page token can stop working.** Google does not say. One survived a suspension
  of almost two hours. The rule for a refused one has only been tried against the fake.

- **How the providers write their results.** Gmail's name, `mx.google.com`, and the
  shape of its header are as its delivered mail shows them and as Google's help page on
  checking a message's authentication shows them. **For iCloud nothing of Apple's says
  it**: its postmaster page says that it checks SPF, DKIM and DMARC, not how it reports
  them. The names under `icloud.com` (`dmarc.icloud.com` and others, one header for each
  check) are how its delivered mail has been seen to carry them, and have not been read
  off the owner's mailbox by this code. If they are other names, an iCloud message gets
  no word, which changes nothing about how it is handled, and `af mailboxes` shows a
  count of 0 for that mailbox while new mail comes in. Whether either provider removes a
  forged header in its own name from an incoming message, as RFC 8601 asks, is not
  known, and nothing here depends on it.

For iCloud, the first login, the first copy, the first passes and the first evening of
following changes have been seen, as said above: new mail arrives, and a deleted message
is marked as gone. Still open:

- **That a kept message is read again when its flags change**, such as one read on a
  phone. It rests on Apple's numbers of change. The search by them answered without
  refusing, and has not yet been seen to name a message. Against the project's own IMAP
  server it works. To see it: mark a message of the last weeks as unread in the mailbox,
  and the next run's line `mailbox_synced` has 1 fetched.
- **What Apple answers to a wrong password**, and whether it carries a code. The first
  login was accepted, so no refusal has been seen.
- **Whether custom keywords can be kept** (`PERMANENTFLAGS`, ADR 0006 item 2). Never
  measured, and no longer needed: the mail tools set no keyword (ADR 0006, amendment of
  2026-12-09).
- **How Apple takes a login every 5 minutes** over days. Mail programs that check on a
  timer do the same.
- **That the project's own IMAP server behaves like Apple's everywhere.** It was written
  from the RFC, not recorded. It now announces what Apple announces, and the first copy
  and the first evening of following agree with it for the commands a sync uses. Odd
  headers, a broken connection and a folder numbered anew have not been met for real.

## Tests

| What | Where |
| --- | --- |
| What the provider found out about a sender: whose header counts, what a sender can get into it, a pass for another domain, limits | `tests/unit/test_sender_check.py` |
| The word as Gmail and iCloud give it, through a sync, into the copy and the mailbox listing | `tests/unit/test_gmail_provider.py`, `tests/unit/test_imap_provider.py`, `tests/db/workflows/test_icloud_sync.py`, `tests/db/test_mail_store.py` |
| A message that fails the check through sorting: told to the agent, left for the owner, no rule and no reply | `tests/db/workflows/test_mail_triage.py` |
| The sync in memory: first sync, bounded runs, resuming, idempotence, following changes, the safe resync, a clock set back | `tests/unit/test_mail_sync.py` |
| Passes: nothing fetched when nothing changed, flags, deletions, leaving the window, a new numbering | `tests/unit/test_mail_sync.py` |
| Gmail: reading a message, the listing, the history, every refusal, the sync through the adapter, the quota | `tests/unit/test_gmail_provider.py` |
| IMAP against a server on a local socket: only reading commands, headers, the sent folder, a refused login against a broken connection, closing | `tests/unit/test_imap_provider.py`, `tests/fixtures/imap_fake.py` |
| Following a server's record of changes over IMAP: what is read and what is left alone, a message that left, new mail and mail that left found without the record, pages, a folder numbered anew, taking over a copy made by passes, a server that refuses the question | `tests/unit/test_imap_follow.py` |
| Refreshing a token | `tests/unit/test_google_oauth.py` |
| What the database guarantees, and the sync writing through the real store | `tests/db/test_mail_store.py` |
| A run inside the worker: every outcome, the refused token, access tokens, what is logged | `tests/db/workflows/test_mail_sync.py` |
| An iCloud mailbox inside the worker: the copy, a refused password noted once, the check that lifts it, a server in trouble, time limits | `tests/db/workflows/test_icloud_sync.py` |
| Schedules, the workflow, replay, the status and the check through the gateway, what Temporal keeps | `tests/db/workflows/test_mail_sync_workflow.py` |
| `GET /mailboxes`, the check route, `af mailboxes` and `af mailbox check` | `tests/db/test_gateway_api.py`, `tests/unit/test_cli.py` |
| The stack: each worker's schedules and its first sync | `tests/integration/test_stack.py` |
