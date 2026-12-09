# Mail tools

How an agent reads mail and files it (SPEC 5.1, M5a-4 in the plan). Six tools exist. Three
read. Three change one message: mark it as read, give it labels, take it out of the inbox.
None deletes and none sends. The three that change a message leave a mailbox alone while it
is in [shadow mode](#shadow-mode), and every mailbox is in it until its owner switches it
off.

What a mailbox is and how it is connected is in [MAILBOXES.md](MAILBOXES.md). How its copy is
kept up to date is in [MAIL_SYNC.md](MAIL_SYNC.md).

| Part | Where |
| --- | --- |
| The tools as this repository defines them | `integrations/mail/tools.py` |
| A message's text out of its parts | `integrations/mail/content.py` |
| Reading one message, and the labels, from a provider | `integrations/mail/gmail.py`, `integrations/mail/imap.py` |
| Changing one message at a provider | `integrations/mail/gmail.py`, `integrations/mail/imap_changes.py` |
| Finding messages in the copy | `db/mail.py` |
| The record of what the tools did, or would have done | `db/mail.py`, migration `0009` |
| The MCP server | `integrations/mail/server.py` |
| What the tools do, inside a space's worker | `apps/worker/mail_tools.py` |
| A check the owner can run | `apps/worker/mail_probe.py` |

## The tools

| Tool | What it does | Asks the provider |
| --- | --- | --- |
| `mail.search` | Finds messages of a mailbox's inbox and sent mail in the copy | No |
| `mail.get_message` | Reads one message of the copy: who, when, what about, and its text | Yes, for that one message |
| `mail.list_labels` | Lists a mailbox's labels: the ID messages carry and the name the owner sees | Gmail: yes. iCloud: no |
| `mail.mark_read` | Marks one message of the copy as read | Only outside shadow mode |
| `mail.apply_labels` | Gives one message of the copy labels that begin with `AF/` | Only outside shadow mode |
| `mail.archive` | Takes one message of the copy out of the inbox. The message stays in the mailbox. | Only outside shadow mode |

The three that read are `read` tools without an external effect, and all three hand back
text that other people wrote. So their output is fenced as untrusted and **a run that calls
one of them is tainted**: it can call no tool that reaches outside the system for the rest
of its life ([RUNTIME.md](RUNTIME.md)).

The three that change a message are `write` tools without an external effect: nothing
leaves the mailbox, and the owner can undo each of them. No approval is asked for them.
Their answer is this system's own words, so it is not fenced and does not taint a run. A
tainted run may still call them
([what that means](#what-a-message-could-talk-an-agent-into)).

**Every tool names its mailbox by ID.** The policy engine lets an agent name only the
mailboxes its space's configuration gives it, under `mailboxes` in `agents.yaml`. A call for
any other mailbox is denied before a tool runs (`arguments.limit`). The tool then checks for
itself that the mailbox exists in its own space's configuration.

No agent uses these tools yet. The email agent arrives in M5b.

### `mail.search`

| Argument | |
| --- | --- |
| `mailbox_id` | Required |
| `text` | Words to look for in the sender, the recipients, the subject and the preview. Every word must be found. Case does not count. |
| `sender` | A name or an address, or a part of one |
| `received_after`, `received_before` | A moment with its offset |
| `unread` | `true` or `false` |
| `folder` | `inbox` or `sent` |
| `label` | A label's ID, as `mail.list_labels` gives it |
| `limit` | 1 to 50, 20 if left out. The newest come first. |

- **It looks at the copy and nowhere else.** The copy holds the 30 days before the mailbox
  was connected and everything since. Older mail is not found. Asking the provider itself is
  not built: the agent reaches what is synced, and nothing more.
- **A word is text to look for, not a pattern.** A `%` or a `_` stands for itself.
- **An iCloud message has no preview.** Its sync reads headers only, so `text` finds it by
  sender, recipients and subject.
- **Each field is cut to a size**, because a sender can make any of them long: 200
  characters of the sender, 300 of the subject and of the preview, the first 3 recipients,
  the first 20 labels. The list ends where 30,000 characters do, and `more` says whether
  there was more to show.

### `mail.get_message`

| Argument | |
| --- | --- |
| `mailbox_id`, `message_id` | Required. The ID is the one `mail.search` gives. |
| `max_chars` | How much of the text to hand back: 200 to 30,000, 8,000 if left out |

- **Only a message of the copy can be read.** The ID is looked up in the copy first. A
  draft, spam, a message of another folder or an ID that is none never reaches the provider.
- **The text is read when it is asked for and is not added to the copy.** It becomes the
  output of that tool call, which the run keeps like any other
  ([what is kept](#what-is-kept-of-a-message-that-was-read)).
- **Reading leaves the message as it was.** It is not marked as read. Gmail is asked with a
  plain `GET` in `full` format. An IMAP server is asked with `BODY.PEEK`.
- **Files are named and never opened**: name, kind and size of the first 20. The size is
  left open for a file the reading stopped in.
- **`text_cut` says the text goes on.** `text_from` says whether the sender wrote it as
  plain text or it was taken out of a web page.

### `mail.list_labels`

- **Gmail** is asked for its labels (`users.labels.list`): system labels such as `INBOX`,
  and the owner's own, whose IDs look like `Label_12`.
- **iCloud has no labels.** The tool lists the marks its copied messages carry, such as
  `\Seen`, from the copy. The categories this system will give an iCloud message live in
  its own database and arrive with the tools that write (PLAN G4).

### `mail.mark_read`, `mail.apply_labels`, `mail.archive`

| Argument | |
| --- | --- |
| `mailbox_id`, `message_id` | Required. The ID is the one `mail.search` gives. |
| `labels` | For `mail.apply_labels` only: 1 to 10 labels, each written as `AF/` and a category in lower case, such as `AF/finance` |

- **Only a message of the copy can be changed**, as only one can be read. A draft, spam or
  an ID that is none never reaches the provider.
- **One call changes one message.** There is no call for many at once.
- **A label is this system's own or it is not a valid argument.** A label is `AF/`, then a
  lower-case letter, then up to 39 letters, digits or underscores. `INBOX`, `TRASH`,
  `AF/Finance` and `AF/a/b` are not labels, so a call with one of them is never decided or
  run.
- **An agent gives only the labels it was allowed.** The policy engine lets through a label
  that begins with one of the agent's `label_prefixes` in `agents.yaml`, and denies the call
  if one of its labels does not. An agent without that permission gives no label.
- **Giving labels keeps the ones a message has.** No tool takes a label away.
- **Doing one of them twice leaves the message as doing it once.**
- **The answer says which of the two happened**: `"applied": true`, or `"applied": false`
  with a note that the mailbox is in shadow mode and nothing was changed.

## Shadow mode

SPEC 5.2 asks that the email agent starts by recording what it would do and changing
nothing. That is kept as a property of each mailbox.

- **Every mailbox is in shadow mode.** A tool that would change a message checks that the
  message is in the copy, writes down what it would do, and answers that nothing was
  changed. The provider is asked nothing, not even for its labels.
- **Only the owner switches it off**, with `shadow: false` on the mailbox in the space's
  `mailboxes.yaml` ([MAILBOXES.md](MAILBOXES.md#which-mailboxes-exist)). No tool, agent,
  API route or command can.
- **The file is read at each call.** A change to it counts from the next call, and nothing
  has to be started again. Switching it back on works the same way.
- **`af mailboxes` says which it is** for each mailbox: `shadow mode`, or `LIVE` in
  capitals.
- **A mailbox of either kind can leave shadow mode.** What the tools do then differs,
  because Gmail has labels and iCloud has folders. Both are described below.

### What a tool does to a Gmail mailbox outside shadow mode

| Tool | Request to Gmail | Effect |
| --- | --- | --- |
| `mail.mark_read` | `users.messages.modify`, taking `UNREAD` away | The message is read |
| `mail.archive` | `users.messages.modify`, taking `INBOX` away | The message leaves the inbox. It stays in All Mail with its labels. |
| `mail.apply_labels` | `users.labels.list`, `users.labels.create` for each label that is missing, then `users.messages.modify` adding them | The message carries the labels |

- **The adapter has no method that deletes, bins or sends.** The Google permission this
  system holds, `gmail.modify`, would allow binning and sending ([PLAN.md](PLAN.md), G9). So
  this is kept by the code and its tests, and not by Google.
- **Gmail's own labels are never given by name.** A label is looked up among the ones
  somebody made, so no name can stand for `TRASH` or `SPAM`. This is a second lock behind
  the shape of a label.
- **A label is matched without regard to case.** A label the owner made as `af/finance` is
  taken for `AF/finance`.
- **The copy learns of a change at the next sync**, within five minutes, as of anything
  else that happens in the mailbox. Until then `mail.search` shows the message as it was.
- **A message that has left the mailbox since the last sync** is answered with `the message
  no longer exists in the mailbox`, and nothing is recorded.

### What a tool does to an iCloud mailbox outside shadow mode

An IMAP server has folders and no labels. A message is in one folder, and cannot carry a
label while it stays in the inbox ([PLAN.md](PLAN.md), G4). So a label is kept by this
system, and archiving a message is what files it under its label.

| Tool | What is sent to the server | Effect |
| --- | --- | --- |
| `mail.mark_read` | `SELECT`, `UID FETCH (FLAGS)`, `UID STORE +FLAGS.SILENT (\Seen)` | The message is read |
| `mail.apply_labels` | `EXAMINE`, `UID FETCH (FLAGS)`, to see that the message is there | Nothing at the server. This system keeps the label. |
| `mail.archive` | `SELECT`, `UID FETCH (FLAGS)`, `CREATE` and `SUBSCRIBE` if the folder is missing, `UID COPY`, `UID STORE +FLAGS.SILENT (\Deleted)`, `UID EXPUNGE` | The message moves out of the inbox into the folder named like its label, such as `AF/finance` |

- **The label decides the folder.** A message is filed in the folder of the label it was
  given last. Of several labels given in one call, the first by name. The answer says
  where it went: `"filed_under": "AF/finance"`.
- **A message without a label is not archived.** The tool answers that it needs one
  first. That holds in shadow mode too, where a label that was only recorded counts. Once
  shadow mode is off, only a label given outside it counts.
- **A label shows in the mailbox only once the message is archived.** Until then it is in
  this system's record and nowhere else, and `mail.apply_labels` says so in its answer.
- **No message is lost on the way.** A message leaves the inbox only after the server has
  confirmed its copy (`COPYUID`, RFC 4315). Without that confirmation it stays where it
  is, and the tool answers that the provider did not answer.
- **No other message is touched.** `UID EXPUNGE` removes the one message, by its number.
  `EXPUNGE` and `CLOSE` would remove every message that another mail program marked for
  deletion, and are never sent. A test keeps such a message in the inbox and finds it
  there afterwards.
- **A message marked for deletion is left alone.** Whoever marked it decides what becomes
  of it. The tool answers that the message no longer exists.
- **Nothing but a label of this system names a folder.** So a message cannot be filed
  into the bin, which would be deleting it, or into a folder of the owner's. The tool
  checks the label, and the code that talks to the server checks it again.
- **A folder that is there is used as it is written**: `af/Finance` for `AF/finance`.
  A folder that is missing is made, with whatever the server puts between the parts of a
  folder's name.
- **A server that can move a message is asked to move it** (`UID MOVE`, RFC 6851).
  Apple's cannot. A server that can neither move nor remove one message by its number is
  not asked to move anything.
- **Sent mail is not in the inbox**, so archiving it changes nothing and needs no label.
- **Each change is a connection of its own**, logged in and out again: three for a
  message that is labelled, marked as read and archived. A sync never uses one of these,
  and still opens every folder read-only.
- **The copy lets go of an archived message at the next sync**, because it holds the
  inbox and sent mail. After that the tools no longer find the message.

### What is recorded

Each change, made or only recorded, is one row of `mail_actions`: the mailbox, the
message's ID, which of the three it was, the labels, whether the mailbox was in shadow mode,
and when it was first and last asked for. Nothing out of a message is in it.

- **The same thing on the same message is one row.** Asked for again, only the time of the
  last asking moves. So a call that Temporal makes twice records nothing twice.
- **Recorded only and made are kept apart**, so what was only recorded never reads as made.
- **Outside shadow mode the mailbox is changed first and the row written after.** If the row
  cannot be written the call fails and is made again. That changes nothing more in the
  mailbox, and writes the row.
- **A worker adds rows and moves that one time.** It cannot change a row otherwise, or
  delete one ([DATABASE.md](DATABASE.md)).
- **For an iCloud mailbox the record is also where a label lives.** It is kept under the
  message's ID. If the server numbers a folder anew, every message of it gets a new ID,
  and a label given before has to be given again.
- **Nothing shows the owner these rows yet.** That arrives with the email agent in M5b. The
  record is what the decision to switch shadow mode off will rest on.

## What a message could talk an agent into

A run that has read mail is tainted, and may still call the three tools that change a
message. Filing the mail it has read is what the email agent is for. So a message that
talks the model into it could have other messages of the same mailbox marked as read,
labelled or taken out of the inbox. What stands in the way of more than that:

- Only messages of the copy, in the mailboxes the agent was given, with the labels it was
  allowed.
- One message for each call, and a run has a budget of steps.
- No tool deletes, and none sends. The owner can undo all three changes.
- Every change is recorded, with its time.
- Shadow mode, until the owner has seen what the agent would do.

Whether the email agent calls these tools itself, or code applies the agent's verdict to
the one message it was given, is a decision for M5b. It is recorded in the plan.

## From a message to text

A message is a tree of parts. `integrations/mail/content.py` picks what a person would read.

| | |
| --- | --- |
| Plain text and a web page of the same message | The plain text is taken |
| Only a web page | It is turned into text: what is shown, one block per line |
| Scripts, styles, the page's title | Left out |
| A link | Its words. If they do not name the host it leads to, the host follows in brackets: `paypal.com [evil.example]` |
| A file, a message that was attached | Named, with kind and size. Its content is never fetched. |
| A picture shown inside the text, such as a logo | Left out |
| Characters nobody sees | Taken out: control characters, the zero width space, the Unicode tag letters, the marks that turn the direction of text around |
| A text part over 1 MB, a text over 100,000 characters | Cut, and said to be |
| More than 200 parts, or parts nested deeper than 20 | Not followed further |

- **Taking out unseen characters is a small measure, not a guarantee.** It removes some
  ways of hiding text from the owner while showing it to a model. What protects the system
  is that the text is data and that a tainted run cannot act outside
  ([RUNTIME.md](RUNTIME.md)).
- **Gmail hands over the parts**, with the text inside and a file's content left out. A
  text that Gmail hands out apart, under an attachment ID, is not followed: the answer then
  says that text is missing.
- **From an IMAP server the first 256 KB of the message are read**, in one fetch. The text
  comes before the files in nearly every message. When a message is longer, the answer
  carries a note: text may be missing at the end, and so may files.

## Where the tools run

**Inside the worker of the mailbox's space**, as an MCP server in the same process (ADR
0003, amendment of 2026-12-08, decided by the owner).

- The worker already holds its space's access to its mailboxes, for the sync: the key that
  opens the stored Google token, and the iCloud password. A child process would have needed
  a second copy of both, and of the database login. Now one process holds them, as before.
- **The sync and the tools share one access**: one cache of Google access tokens, one
  holder of the password, and one place that notes a refusal
  (`MailReach` in `apps/worker/mail_sync.py`).
- **A password the server refused is not tried by a tool either**, and a refusal a tool
  meets is noted the same way as in a sync
  ([MAIL_SYNC.md](MAIL_SYNC.md#when-the-mail-server-refuses-the-password)).
- The tools are still reached through the MCP client, as SPEC 3 asks. At its start the
  worker checks the server against this repository's definitions of the tools, and builds
  its tool registry from what passed. A server that does not match stops the worker.
- **Each call gets a connection of its own**, made and ended by the task that calls. So no
  connection is left standing that could end between two calls and stay ended.
- An iCloud message is read over a connection of its own: login, one fetch, logout.

## When a tool cannot do its work

It answers with an error that holds a fixed sentence. None of them holds anything out of a
message, an address or a provider's own words.

| The tool says | Meaning |
| --- | --- |
| `this space has no mailbox with this ID` | Not in the space's `mailboxes.yaml` |
| `the mailboxes of this space cannot be read from its configuration right now` | `mailboxes.yaml` is broken |
| `the mailbox is not connected: ...` | Not authorised, or the worker has no key, no Google client or no password |
| `the provider refuses the access this system holds ...` | The token or the password was refused. `af mailboxes` says what to do. |
| `the provider refused the request; it may work later` | Refused with a fresh token too |
| `the provider asks for fewer requests ...`, `... did not answer ...`, `... took too long ...` | Try again later |
| `the mailbox's copy holds no message with this ID ...` | Not in the copy, or gone from it |
| `the message no longer exists in the mailbox` | Deleted since the last sync |
| `the message has no label yet; this mailbox has folders and no labels, and a message is archived into the folder of its label, so give it one with mail.apply_labels first` | An iCloud message that was given no label is to be archived |
| `the mailbox's server has no safe way to do this` | A server that can neither move a message nor remove one by its number. Apple's can do the second. |
| `the tool failed and gave no result` | Something nobody foresaw. The log has the kind of error and where. |

A tool waits at most 20 seconds for a provider.

## What is kept of a message that was read

- **The copy gets nothing new.** `mail_messages` still holds no body.
- **The output of the tool call is kept with the run**, in `tool_effects.output`, cut to
  what the tool may say. That is the same for every tool. For `mail.get_message` it is the
  message's text. Clearing it after 30 days belongs to the retention job of M7
  ([PLAN.md](PLAN.md)).
- **The audit log holds the tool's name, its outcome and a hash**, and nothing of the
  message. A test reads a message through a real run and looks for its text in the audit
  events.
- **A change is kept in `mail_actions`**, made or only recorded
  ([what is recorded](#what-is-recorded)). The answer of such a tool holds the mailbox's
  ID, the message's ID, the labels and whether it was applied.
- **The worker's log** holds `mail_action` with the mailbox's ID, which change it was and
  whether it was applied. It holds `mail_tool_refused` with the tool, the mailbox's ID and
  the sentence above, and `mail_tool_failed` with the kind of error and where it was raised.
  `tool_failed` and `mcp_connection_failed` are the server's and the client's own last
  resorts, and carry the kind of error only. None of these lines holds what an error said:
  an error raised while a message is handled can quote that message.

## A check the owner can run

No agent uses the tools yet, so this is how to see them work on a real mailbox:

```sh
docker compose exec worker-personal python -m apps.worker.mail_probe personal_gmail
```

It searches the mailbox's copy, reads the newest 10 messages through the tools and lists
the labels. Run like this it calls none of the tools that change a message. `--count`
takes 1 to 50. It prints numbers and nothing out of a message:

```
mail.search: 10 messages, the newest first, and the copy holds more
  1  text from plain     412 characters  0 files
  2  text from html     3017 characters  1 files
  3  NOT READ: the message no longer exists in the mailbox
...
mail.get_message: 9 of 10 read
mail.list_labels: 23 labels
```

- It runs inside the worker's container, with the access that container holds. No agent is
  involved, so no policy is asked: it is the owner's own check.
- It ends with 0 if every call did its work, and with 1 otherwise.
- Reading 10 messages of an iCloud mailbox makes 10 logins, one after the other.

### Trying the tools that change a message

With `--change` the same command tries the three tools that change a message, on one
message that the owner sends to the mailbox for this purpose:

1. Send the mailbox a message whose subject is exactly `agent-factory check`.
2. Wait for the next sync, at most five minutes, so that the copy holds it.
3. Run:

   ```sh
   docker compose exec worker-personal python -m apps.worker.mail_probe personal_gmail --change
   ```

It takes the newest message of the inbox with exactly that subject, gives it the label
`AF/check`, marks it as read and archives it:

```
mail.apply_labels: applied
mail.mark_read: applied
mail.archive: applied, filed under AF/check
look at the mailbox: the message is read, out of the inbox and under AF/check
```

- **While the mailbox is in shadow mode nothing is changed.** Each line then says
  `recorded only`, and the check says how to try it for real: set `shadow: false` for the
  mailbox in `mailboxes.yaml`, run the check again, and set it back.
- **No other message is touched.** The subject and the label are fixed and cannot be
  chosen. A reply to such a message, or a message that only speaks of it, is not taken,
  and neither is one in sent mail.
- **`filed under` is said for a mailbox that has folders**, which is iCloud. In Gmail the
  message carries the label and leaves the inbox.
- **Afterwards**: the message can be deleted by hand, and so can the label or the folder
  `AF/check`. Nothing else was made.
- **The check leaves no `mail_action` line in the worker's log.** It runs as a process of
  its own inside the container and prints errors only. A change made by a run does leave
  that line.
- It was run on both of the owner's mailboxes on 2026-12-09
  ([what it showed](#what-the-first-real-change-showed-2026-12-09)).

## Things to know

- **The tools read whatever the copy holds**, of the mailboxes an agent was given, and can
  change any message of it. There is no finer limit, such as by sender or by label.
- **`label_prefixes` are beginnings and not whole names.** `AF/finance` also allows
  `AF/finance_old`. `AF/` allows every label of this system, and outside shadow mode a tool
  makes a label that is missing.
- **A Gmail message archived outside shadow mode stays in the copy**, marked as out of the
  inbox, for as long as the copy follows the mailbox's changes. A copy that is made again
  from the start holds the inbox and sent mail only ([MAIL_SYNC.md](MAIL_SYNC.md)). An
  iCloud message leaves the copy at the next sync.
- **An archive on iCloud that is cut off between its steps loses nothing, and can leave
  the message twice.** Copied and not yet marked: the call that follows files it again,
  and the folder holds it twice. Marked and not yet removed: the call that follows takes
  it for a message on its way out. Its copy is in the folder, and the one in the inbox
  stays marked for deletion until a mail program removes it.
- **A change that ran into the time limit may have been made all the same**, without
  being recorded. The call that follows finds the message as it is by then.
- **An iCloud message costs a login.** That is fine for an agent that reads a few. The
  triage of M5b will read every new message, and should keep a connection open for a run
  of them. Recorded in the plan.
- **`mail.search` cannot page.** To see more, ask for what was received before the last
  message shown.
- **The MCP library names its in-process connection a facility for tests.** It is used
  here because it keeps the tools behind the same client as every other MCP server, and
  the tests exercise it: several calls at once, a call that takes too long, a connection
  that breaks. An update of the library that changes it would fail those tests.

## What the first real read showed (2026-12-08)

The check was run on the owner's machine a few minutes after M5a-4a was merged, on a
personal Gmail mailbox and a personal iCloud mailbox: first on 10 and 3 messages, then on
50 and 10. Nothing of this part had met a real mailbox before. The figures are what the
second run printed.

| | Gmail | iCloud |
| --- | --- | --- |
| Messages asked for, the newest | 50 | 10 |
| Read | 50 | 10 |
| Text as the sender wrote it | 39 | 9 |
| Text taken out of a web page | 11 | 1 |
| Text cut at the most one call hands over, 30,000 characters | 1 | 0 |
| Shortest and longest text | 6 and over 30,000 characters | 6 and 21,465 characters |
| Read only in part | 0 | 0 |
| Labels listed | 15 | 4 marks |

- **Every message was read.** Gmail's answer in `full` format carried the text of each of
  the fifty inside it, and 256 KB reached the whole of each of the ten iCloud messages.
- **The worker started with its mail tools**, three at the time, and stayed healthy, with
  the mail server inside it.
- **Ten iCloud messages were read over ten logins in a row**, and Apple took them.
- **The newest message of each mailbox has 6 characters of text.** The owner had sent a
  message from the Gmail mailbox to the iCloud one that evening, so this is probably the
  same message read through both providers. That was not confirmed.
- **None of the sixty messages had a file, as far as the tools said.** Whether that is so
  in the mailboxes was not checked. So a real message with a file is still to be seen.

## What the first real change showed (2026-12-09)

The owner ran [the check that changes one message](#trying-the-tools-that-change-a-message)
on his machine a few minutes after M5a-4c was merged, on a personal Gmail mailbox and a
personal iCloud mailbox. No real mailbox had been changed by the tools before. For each
mailbox he sent it a message with the subject of the check.

| | Gmail | iCloud |
| --- | --- | --- |
| In shadow mode | Three times `recorded only`. Run twice. | Not run |
| Before the message was in the copy | | `no message with the subject`, three times. Nothing changed. |
| With `shadow: false` | `applied`, `applied`, `applied` | `applied`, `applied`, `applied, filed under AF/check` |
| What the owner saw in the mailbox | The label, and the message under it | The folder, and the message in it |

- **Both providers made all three changes.** Google took `users.labels.create` and
  `users.messages.modify` as the code sends them. Apple took `SELECT`, `UID STORE`,
  `CREATE`, `UID COPY` and `UID EXPUNGE`.
- **Apple confirms a copy the way RFC 4315 says.** The message was moved, and it is moved
  only after a `COPYUID` that names it. So the confirmation is also where the code reads
  it, on the connection underneath the library.
- **Apple made the folder `AF/check`**, and its mail apps show it. The owner saw the
  folder with the message in it, and the message was gone from the inbox.
- **The record could be written.** `recorded only` is said after the row is in
  `mail_actions`, so migration `0009` was applied and the worker's role may write there.
- **Shadow mode did what it says.** With every mailbox in it, the check changed nothing.
  The owner switched it off for the two mailboxes in his `mailboxes.yaml`, `af mailboxes`
  showed both as `LIVE` without anything being started again, and after he took the lines
  out it showed both in shadow mode.
- **The copy followed the change in Gmail, as far as the numbers say.** The sync that came
  next fetched two messages and stored one, and the copy stayed at the same number of
  messages. That fits the changed message being read again and kept. The line does not
  say which message it was.
- **Not said by the owner**: whether the two messages show as read. The tools answered
  `applied` for it.
- **Not seen yet**: the line of the sync after the iCloud message was archived, which
  should say that one message is gone from the copy. The check was run a few minutes
  before that sync.

## Not verified

- **One real message of each mailbox has been changed, on purpose.** That is all. No run
  has called these tools on real mail, every mailbox is in shadow mode, and no agent
  exists yet.
- **An archive on iCloud that is cut off between its steps** has been seen only against
  this project's own IMAP server. So has a copy that Apple does not confirm, and a server
  that can move a message.
- **Whether Apple removes a message as soon as it is marked for deletion**, and whether it
  keeps a list of shown folders. The code does not depend on either.
- **What Gmail answers when a label of that name is already there.** Its reference does not
  say. The adapter does not depend on it: after any refusal it looks whether the label is
  there, and takes it.
- **How Gmail shows a label such as `AF/finance`.** The reference does not describe what a
  `/` in a name does. The owner saw the label `AF/check` and did not say how it is shown.
- **Sixty real messages have been read, and real mail is more varied than that.** Odd
  character sets, broken pages, parts in an order nobody expects. The fakes answer with the
  shapes of Google's reference and of RFC 3501.
- **A real message with a file**, one read only in part, and one that could not be read.
  The sample held none, so these are seen only against the fakes.
- **That Gmail gives every text part inside the answer.** Its reference says a part's data
  can be handed out apart. How large a text has to be for that is not said. The fifty
  messages read had theirs inside.
- **That 256 KB reach the text of every iCloud message.** A message that carries its files
  before its text would be read without it, and would say that only its beginning was read.

## Tests

| What | Where |
| --- | --- |
| A message's text out of its parts: which text is taken, web pages, links, files, unseen characters, long, cut off and broken messages | `tests/unit/test_mail_content.py` |
| Reading one message and the labels from Gmail and over IMAP, leaving the message as it was | `tests/unit/test_mail_reading.py` |
| Changing one message at Gmail: each of the three changes, a label made once, Gmail's own labels never given by name, nothing deleted | `tests/unit/test_mail_changing.py` |
| Changing one message over IMAP: marking as read, filing under a label, no message lost when a step fails, no other message touched, every command on a short list | `tests/unit/test_imap_changing.py` |
| The tools' definitions, the MCP server inside the worker, a connection for each call | `tests/unit/test_mail_server.py` |
| Finding messages and labels in the copy, and the record of changes, with the worker's real role | `tests/db/test_mail_store.py` |
| What the tools do, with a real database: every answer and every refusal, both providers, shadow mode and outside it, and an agent that uses them through the real workflow | `tests/db/workflows/test_mail_tools.py` |
| The `shadow` key of a mailbox | `tests/unit/test_mailboxes.py` |
| The owner's check, and that with `--change` it changes the one message sent for it and no other | `tests/db/workflows/test_mail_probe.py` |
| A worker's tools as its settings build them | `tests/unit/test_worker_assembly.py` |
| Each worker of the running stack starts with its six mail tools, and the check runs in its container | `tests/integration/test_stack.py` |
