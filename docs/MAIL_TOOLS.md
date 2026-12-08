# Mail tools

How an agent reads mail (SPEC 5.1, M5a-4a in the plan). Three tools exist, and all three
only read. The tools that change a mailbox come next, behind shadow mode.

What a mailbox is and how it is connected is in [MAILBOXES.md](MAILBOXES.md). How its copy is
kept up to date is in [MAIL_SYNC.md](MAIL_SYNC.md).

| Part | Where |
| --- | --- |
| The tools as this repository defines them | `integrations/mail/tools.py` |
| A message's text out of its parts | `integrations/mail/content.py` |
| Reading one message, and the labels, from a provider | `integrations/mail/gmail.py`, `integrations/mail/imap.py` |
| Finding messages in the copy | `db/mail.py` |
| The MCP server | `integrations/mail/server.py` |
| What the tools do, inside a space's worker | `apps/worker/mail_tools.py` |
| A check the owner can run | `apps/worker/mail_probe.py` |

## The tools

| Tool | What it does | Asks the provider |
| --- | --- | --- |
| `mail.search` | Finds messages of a mailbox's inbox and sent mail in the copy | No |
| `mail.get_message` | Reads one message of the copy: who, when, what about, and its text | Yes, for that one message |
| `mail.list_labels` | Lists a mailbox's labels: the ID messages carry and the name the owner sees | Gmail: yes. iCloud: no |

All three are `read` tools without an external effect, and all three hand back text that
other people wrote. So their output is fenced as untrusted and **a run that calls one of
them is tainted**: it can call no tool that reaches outside the system for the rest of its
life ([RUNTIME.md](RUNTIME.md)).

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
- **The worker's log** holds `mail_tool_refused` with the tool, the mailbox's ID and the
  sentence above, and `mail_tool_failed` with the kind of error and where it was raised.
  `tool_failed` and `mcp_connection_failed` are the server's and the client's own last
  resorts, and carry the kind of error only. None of these lines holds what an error said:
  an error raised while a message is handled can quote that message.

## A check the owner can run

No agent uses the tools yet, so this is how to see them work on a real mailbox:

```sh
docker compose exec worker-personal python -m apps.worker.mail_probe personal_gmail
```

It searches the mailbox's copy, reads the newest 10 messages through the tools and lists
the labels. `--count` takes 1 to 50. It prints numbers and nothing out of a message:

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

- **The tools read whatever the copy holds**, of the mailboxes an agent was given. There is
  no finer limit, such as by sender or by label.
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
- **The worker started with its three mail tools** and stayed healthy, with the mail server
  inside it.
- **Ten iCloud messages were read over ten logins in a row**, and Apple took them.
- **The newest message of each mailbox has 6 characters of text.** The owner had sent a
  message from the Gmail mailbox to the iCloud one that evening, so this is probably the
  same message read through both providers. That was not confirmed.
- **None of the sixty messages had a file, as far as the tools said.** Whether that is so
  in the mailboxes was not checked. So a real message with a file is still to be seen.

## Not verified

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
| The tools' definitions, the MCP server inside the worker, a connection for each call | `tests/unit/test_mail_server.py` |
| Finding messages and labels in the copy, with the worker's real role | `tests/db/test_mail_store.py` |
| What the tools do, with a real database: every answer and every refusal, both providers, and an agent that uses them through the real workflow | `tests/db/workflows/test_mail_tools.py` |
| The owner's check | `tests/db/workflows/test_mail_probe.py` |
| A worker's tools as its settings build them | `tests/unit/test_worker_assembly.py` |
| Each worker of the running stack starts with its mail tools, and the check runs in its container | `tests/integration/test_stack.py` |
