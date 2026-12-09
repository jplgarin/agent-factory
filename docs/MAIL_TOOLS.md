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
| Changing one message at a provider | `integrations/mail/gmail.py` |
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
- **Only a Gmail mailbox can leave shadow mode so far.** A file that says `shadow: false`
  for an iCloud mailbox is refused, because changing an iCloud mailbox is not built yet.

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
| `changing a mailbox of this kind is not built yet` | An iCloud mailbox outside shadow mode. The configuration refuses that already, so this is a second lock. |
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
the labels. It calls none of the tools that change a message. `--count` takes 1 to 50. It
prints numbers and nothing out of a message:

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

## Things to know

- **The tools read whatever the copy holds**, of the mailboxes an agent was given, and can
  change any message of it. There is no finer limit, such as by sender or by label.
- **`label_prefixes` are beginnings and not whole names.** `AF/finance` also allows
  `AF/finance_old`. `AF/` allows every label of this system, and outside shadow mode a tool
  makes a label that is missing.
- **A message archived outside shadow mode stays in the copy**, marked as out of the inbox,
  for as long as the copy follows the mailbox's changes. A copy that is made again from the
  start holds the inbox and sent mail only ([MAIL_SYNC.md](MAIL_SYNC.md)).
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

## Not verified

- **No real mailbox has been changed by these tools.** Every mailbox is in shadow mode, and
  no agent calls the tools yet. `users.messages.modify` and `users.labels.create` are
  written from Google's reference, read on 2026-12-08, and tested against the fake. A first
  real change, made on purpose and looked at, is in the plan for before shadow mode is
  switched off for a mailbox.
- **What Gmail answers when a label of that name is already there.** Its reference does not
  say. The adapter does not depend on it: after any refusal it looks whether the label is
  there, and takes it.
- **How Gmail shows a label such as `AF/finance`.** The reference does not describe what a
  `/` in a name does.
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
| The tools' definitions, the MCP server inside the worker, a connection for each call | `tests/unit/test_mail_server.py` |
| Finding messages and labels in the copy, and the record of changes, with the worker's real role | `tests/db/test_mail_store.py` |
| What the tools do, with a real database: every answer and every refusal, both providers, shadow mode and outside it, and an agent that uses them through the real workflow | `tests/db/workflows/test_mail_tools.py` |
| The `shadow` key of a mailbox | `tests/unit/test_mailboxes.py` |
| The owner's check | `tests/db/workflows/test_mail_probe.py` |
| A worker's tools as its settings build them | `tests/unit/test_worker_assembly.py` |
| Each worker of the running stack starts with its six mail tools, and the check runs in its container | `tests/integration/test_stack.py` |
