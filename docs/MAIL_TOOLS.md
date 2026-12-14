# Mail tools

How an agent reads mail, files it and drafts a reply (SPEC 5.1, M5a-4 in the plan). Seven
tools exist. Three read. Three change one message: mark it as read, give it labels, take it
out of the inbox. One writes a reply into the mailbox's drafts. None deletes and none sends.
The four that change something leave a mailbox alone while it is in
[shadow mode](#shadow-mode), and every mailbox is in it until its owner switches it off.

Sending is not a tool. How the owner has a draft sent is in
[MAIL_SENDING.md](MAIL_SENDING.md).

What a mailbox is and how it is connected is in [MAILBOXES.md](MAILBOXES.md). How its copy is
kept up to date is in [MAIL_SYNC.md](MAIL_SYNC.md).

| Part | Where |
| --- | --- |
| The tools as this repository defines them | `integrations/mail/tools.py` |
| A message's text out of its parts | `integrations/mail/content.py` |
| Reading one message, and the labels, from a provider | `integrations/mail/gmail.py`, `integrations/mail/imap.py` |
| Changing one message at a provider | `integrations/mail/gmail.py`, `integrations/mail/imap_changes.py` |
| A reply put together by code: who it goes to, its subject, what it answers | `core/mail/reply.py` |
| Writing a draft at a provider | `integrations/mail/gmail.py`, `integrations/mail/imap_changes.py` |
| Finding messages in the copy | `db/mail.py` |
| The record of what the tools did, or would have done | `db/mail.py`, migration `0009` |
| The record of the replies they drafted, or would have drafted | `db/mail.py`, migration `0010` |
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
| `mail.create_draft` | Writes a reply to one message of the copy into the mailbox's drafts. Nothing is sent. | Only outside shadow mode |

The three that read are `read` tools without an external effect, and all three hand back
text that other people wrote. So their output is fenced as untrusted and **a run that calls
one of them is tainted**: it can call no tool that reaches outside the system for the rest
of its life ([RUNTIME.md](RUNTIME.md)).

The other four are `write` tools without an external effect: nothing leaves the mailbox,
and the owner can undo each of them. A draft is undone by deleting it. No approval is asked
for them. Their answer is this system's own words, so it is not fenced and does not taint a
run. A tainted run may still call them
([what that means](#what-a-message-could-talk-an-agent-into)).

**Every tool names its mailbox by ID.** The policy engine lets an agent name only the
mailboxes its space's configuration gives it, under `mailboxes` in `agents.yaml`. A call for
any other mailbox is denied before a tool runs (`arguments.limit`). The tool then checks for
itself that the mailbox exists in its own space's configuration.

No agent uses these tools yet. The email agent, which sorts mail, is given none of them
([MAIL_TRIAGE.md](MAIL_TRIAGE.md)): code will apply its verdicts through them.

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

### `mail.create_draft`

| Argument | |
| --- | --- |
| `mailbox_id`, `message_id` | Required. The message to answer, by the ID `mail.search` gives. |
| `body` | Required. The text of the reply: plain text, 1 to 10,000 characters |

The tool takes a text and nothing else. Everything else about the reply is decided by
code, from the message that is answered (`core/mail/reply.py`):

| Part of the reply | Where it comes from |
| --- | --- |
| Who it goes to | The one address the message came from. `Reply-To` is not looked at: the copy does not even hold it. |
| Who it is from | The mailbox's own address, from the space's configuration |
| Its subject | `Re:` and the subject of the message, on one line, at most 200 characters. A subject that is a reply already is kept as it is. |
| Which message it answers | `In-Reply-To` and `References` name the message's own `Message-ID`, and in Gmail the draft joins its thread |
| Copies, files | None. The tool has no argument for a recipient, a copy, a subject or a file, and a call that names one is not a valid call. |

- **Nothing is sent.** The reply is put into the mailbox's drafts and stays there until the
  owner sends it or deletes it. No tool sends, and none is registered that could. The
  owner can send it from his mail program, or with a command that shows it to him first
  ([MAIL_SENDING.md](MAIL_SENDING.md)).
- **Only a message the mailbox was sent is answered**: one that is in the copy and is not
  mail the owner sent. A draft, spam or an ID that is none is not in the copy.
- **A reply goes to exactly one address.** A message whose sender line holds no address, or
  more than one, or one with characters outside plain ASCII, is not answered. The tool says
  so.
- **Nothing a sender wrote can add a recipient or a header.** A line end in a subject
  becomes a space. A `Message-ID` is written only if it is of the plain kind, a word on
  each side of one `@`. A message with another kind is answered without naming it, and
  that draft stands alone, outside the thread.
- **The text stays text.** Lines that look like headers are part of the reply. Characters
  that are not text, such as an escape character, make the call invalid.
- **The same text in answer to the same message is the same draft.** The answer carries a
  `draft_id` that is made of the two, so asking again makes no second draft, whichever run
  asks. Another text is another draft, and the first one stays.
- **The answer does not repeat the text**: the mailbox's ID, the message's ID, `draft_id`,
  and `"applied": true` or `"applied": false` with the note about shadow mode.

## Shadow mode

SPEC 5.2 asks that the email agent starts by recording what it would do and changing
nothing. That is kept as a property of each mailbox.

- **Every mailbox is in shadow mode.** A tool that would change a message checks that the
  message is in the copy, writes down what it would do, and answers that nothing was
  changed. The provider is asked nothing, not even for its labels.
- **A draft is recorded with its text**, so that the owner can read what would have been
  put into the mailbox. The provider is asked nothing here either.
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

- **The adapter has no method that deletes or bins, and no tool reaches the one that
  sends.** The Google permission this system holds, `gmail.modify`, allows binning and
  sending ([PLAN.md](PLAN.md), G9). So this is kept by the code and its tests, and not by
  Google. The one method that sends is used by the owner's own command and by nothing
  else ([MAIL_SENDING.md](MAIL_SENDING.md)).
- **Gmail's own labels are never given by name.** A label is looked up among the ones
  somebody made, so no name can stand for `TRASH` or `SPAM`. This is a second lock behind
  the shape of a label.
- **A label is matched without regard to case.** A label the owner made as `af/finance` is
  taken for `AF/finance`.
- **The copy learns of a change at the next sync**, within five minutes, as of anything
  else that happens in the mailbox. Until then `mail.search` shows the message as it was.
- **A message that has left the mailbox since the last sync** is answered with `the message
  no longer exists in the mailbox`, and nothing is recorded.

### A draft in a Gmail mailbox outside shadow mode

`mail.create_draft` sends Gmail one request: `users.drafts.create`, with the whole reply as
a message and the thread of the message it answers. The draft then shows in the owner's
drafts, in that conversation.

Gmail cannot be told that a request is the same one made again. A call can be cut off
after Gmail made the draft and before this system knew, and the call is then made again.
So that this does not leave two drafts:

1. Before Gmail is asked, a row says that this draft is to be made
   ([what is recorded](#what-is-recorded)). After Gmail answered, the row gets the ID Gmail
   gave the draft.
2. A call that finds the row with Gmail's ID asks Gmail nothing and answers that the draft
   is there.
3. A call that finds the row without it follows one that was cut off. It first looks for
   the draft in the mailbox, and makes one only if it is not there. If Gmail cannot be
   asked, no draft is made.

How the draft is looked for: the drafts of the mailbox are listed (`users.drafts.list`),
and the ones in the thread of the message that is answered are opened (`users.drafts.get`).
A draft is the reply if it is plain text and nothing else, names the same message in
`In-Reply-To`, and says the same text.

- **A draft is not found by the `Message-ID` it was handed.** The first version looked for
  it that way, and the real mailbox did not find it
  ([what the first real draft showed](#what-the-first-real-draft-showed-2026-12-09)). The
  reply still carries a `Message-ID` made from its `draft_id`, for a mailbox that keeps
  it. Gmail is not asked about it.
- **What is left open**: two calls for the same draft at the same moment can each make it.
  A reply that joined no thread cannot be found again, and neither can a draft whose text
  the owner has changed since. Each of these can leave the same draft twice after a call
  that was cut off. Neither is sent, and the owner deletes one.
- **A mailbox with more than 5,000 drafts, or a thread with more than 20,** is not looked
  through to the end. The tool then makes no draft and answers that the provider did not
  answer, because it cannot know.
- **A draft the owner deleted is not made again** by a call with the same text. The record
  says the mailbox was given it, and a tool does not put back what its owner threw away.
- **The draft is not in the copy.** The copy holds the inbox and sent mail, and a draft is
  neither. `mail.search` does not find it.
- **A message that has left the mailbox since the last sync** has no thread to join. The
  tool answers that the message no longer exists.
- **Drafting sends nothing.** `users.drafts.send` is asked from one place, the owner's
  own send ([MAIL_SENDING.md](MAIL_SENDING.md)), and `users.messages.send` from nowhere.
  The fake Gmail of the tests keeps every message that leaves the mailbox, and the tests
  of drafting say that none did.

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

### A draft in an iCloud mailbox outside shadow mode

`mail.create_draft` hands the server one new message: `APPEND` into the folder for
drafts, with the flags `\Draft` and `\Seen`. That folder is the one the owner named as
`drafts_folder` in the configuration, or else the one the server marks as such (`\Drafts`,
RFC 6154).
The reply is the same one a Gmail mailbox would get, with one header more: the date it was
written, because an IMAP server keeps a message exactly as it was handed over and adds
nothing.

| | Sent to the server |
| --- | --- |
| Writing the draft | `APPEND` |
| Looking for it after a call that was cut off | `EXAMINE` of the drafts' folder, `UID SEARCH HEADER Message-ID` |

- **Nothing is sent, and no message that is there is touched.** One message is added to
  one folder. No folder is opened for writing, and nothing is stored, copied, moved or
  removed.
- **Only the folder for drafts is appended to**, and it is never guessed from a name. If
  the server marks none and the owner named none, there is no draft, and the tool says
  that the mailbox has no folder known to be the one for drafts. No folder is made, also
  not one the owner named and the server does not have.
- **Never the inbox, and never the folder of sent mail**, whoever says so. A reply nobody
  sent would be copied as mail that was received or sent.
- **`af mailbox check` says where drafts go**: the folder marked by the server, the one
  named in the configuration, or none, with the folders the server has
  ([MAILBOXES.md](MAILBOXES.md)).
- **A draft is found again by the `Message-ID` it was given**, which an IMAP server keeps.
  That is the difference to Gmail, which gives a draft one of its own. What is written
  down first and when the mailbox is asked is the same for both
  ([the steps](#a-draft-in-a-gmail-mailbox-outside-shadow-mode)).
- **The ID of a draft** is `drafts`, the folder's UIDVALIDITY and the number the server
  gave the message, as the server says them in its answer (`APPENDUID`, RFC 4315). A
  server that does not say is asked by a search.
- **A reply joins a conversation by naming the message it answers**, as any mail program's
  reply does. There is no thread to name, so a message that has left the mailbox since
  the last sync is still answered.
- **One connection for one draft**, logged in and out again, like for a change.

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
- **The owner sees these rows for the mail the email agent sorted**, under each message in
  `af mail triage` ([MAIL_TRIAGE.md](MAIL_TRIAGE.md)). `af mail shadow` lists all of them, with the text of each drafted reply. The
  record is what the decision to switch shadow mode off will rest on.

A draft, made or only recorded, is one row of `mail_drafts`: the mailbox, the `draft_id`,
the ID of the message it answers, the hash of its text, whether the mailbox was in shadow
mode, when it was first and last asked for, and the ID Gmail gave the draft once the
mailbox holds it.

- **The text is not in the row.** It is in `message_content`, under its hash, where the
  retention job of M7 can delete it without touching the record ([PLAN.md](PLAN.md), G2).
  It is this system's only copy of a text an agent wrote, and it can quote the mail the
  agent read.
- **The same draft asked for again is the same row.** Recorded only and made are two rows.
- **A row of a made draft without Gmail's ID** is a draft that was asked for and is not
  known to be in the mailbox: the call was cut off, Gmail refused, or the message was
  gone. The next call for it looks before it makes anything.
- **A worker adds rows, moves the time and fills in Gmail's ID.** It cannot change what a
  draft answers or says, turn a recorded one into a made one, or delete a row
  ([DATABASE.md](DATABASE.md)).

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

This was decided with the triage (M5b-1): the email agent holds none of these tools. It
answers with a typed verdict, and code applies that to the one message the agent was
given ([MAIL_TRIAGE.md](MAIL_TRIAGE.md#what-a-message-can-and-cannot-do)).

A tainted run may also call `mail.create_draft`. So a message could talk the model into
drafting a reply with any text in it: a link the sender wants passed on, or what the model
read in other messages of the mailbox ([PLAN.md](PLAN.md), G7). What stands in the way of
harm:

- **The reply goes to the sender of the message that is answered, and to nobody else.**
  The model cannot name a recipient, and nothing in a message can.
- **It is a draft.** Nothing sends it. It leaves the mailbox only if the owner sends it,
  and a draft an agent wrote is to be read like a message from a stranger before it is
  sent.
- One draft for each call, only in answer to a message of the copy that the mailbox was
  sent, in the mailboxes the agent was given.
- Every draft is recorded, with its text.
- Shadow mode, until the owner has seen what the agent would write.

This is why sending is not a tool. The owner is shown the recipient and the whole text,
and what is sent is exactly what he was shown ([MAIL_SENDING.md](MAIL_SENDING.md)).

## From a message to text

A message is a tree of parts. `integrations/mail/content.py` picks what a person would
read, which is what his mail program shows him.

| | |
| --- | --- |
| Plain text and a web page of the same message | The web page is taken, because that is the one a mail program shows. A plain text that says something else than the page is read by nobody |
| Only a web page | It is turned into text: what is shown, one block per line |
| A web page that shows no text | The plain text is taken |
| What a page hides from its reader | Left out: an element marked `hidden`, or styled so that it is not laid out, not painted, of no size or moved off the page (`display:none`, `visibility:hidden`, `opacity:0`, a font size of nothing, a height or width of nothing, a position far outside), by its own style or by a rule of the page's style sheet. Everything inside such an element goes with it |
| Scripts, styles, the page's title | Left out |
| A link | Its words. If they do not name the host it leads to, the host follows in brackets: `paypal.com [evil.example]` |
| A file, a message that was attached | Named, with kind and size. Its content is never fetched. |
| A picture shown inside the text, such as a logo | Left out |
| Characters nobody sees | Taken out (`core.untrusted.strip_unseen`): control characters, the zero width space, the soft hyphen, the word joiner and the invisible operators, the Unicode tag letters and the variation selectors (either can carry a whole hidden text), fillers that show as nothing, and the marks that turn the direction of text around. The two joiners some scripts and emoji are written with stay |
| The sender | Never shown as it was written. The address the message came from is worked out by code and comes first and whole, then the name the sender chose, shortened: `someone@elsewhere.example (name shown: "Northbank Security...")`. A name that holds another address is marked, and the model is told so outside the fence (`core.mail.sender`) |
| A text part over 1 MB, a text over 100,000 characters | Cut, and said to be |
| More than 200 parts, or parts nested deeper than 20 | Not followed further |

- **Leaving out what is hidden is a measure, not a guarantee.** It removes the usual
  ways of hiding text from the owner while showing it to a model. One it does not
  recognise is text in the colour of its background: telling that would need the whole
  style of the page. The attacks in `evals/mail/attacks.yaml` hold code to what it is
  meant to stop ([SECURITY.md](SECURITY.md#1-a-message-that-gives-instructions-prompt-injection)). What protects the system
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
| `the mailbox has no folder that is known to be the one for drafts; its owner has to name one in the configuration` | A draft for an iCloud mailbox whose server marks no folder for drafts, and whose owner named none |
| `the message was sent from this mailbox; a reply is written to a message the mailbox was sent` | A draft was asked for in answer to sent mail |
| `the message has no address a reply can go to` | Its sender line does not hold exactly one plain address, written as a name and the address in angle brackets or as the address alone |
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
- **A draft is kept in `mail_drafts`, and its text in `message_content`.** The tool's
  answer, the worker's log, the audit log and the run's rows hold none of the text: a
  step keeps the hash of a call's arguments. The text does travel through Temporal's
  history of the run, as every model request and tool call does
  ([ORCHESTRATION.md](ORCHESTRATION.md)).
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

### Trying the tool that writes a draft

With `--draft` the command writes one reply into the drafts, in answer to the same kind of
message, and sends nothing. It works for a Gmail mailbox and for an iCloud one:

1. Send the mailbox a message whose subject is exactly `agent-factory check`, and wait for
   the next sync. A message that `--change` archived is no longer in the inbox, so this
   needs one that is.
2. Run:

   ```sh
   docker compose exec worker-personal python -m apps.worker.mail_probe personal_gmail --draft
   ```

```
mail.create_draft: applied
asked again: the same draft
found again in the mailbox: yes
look at the mailbox: its drafts hold a reply to the message, once; nothing was sent, and the draft can be deleted
```

- **The text of the draft is fixed**, like the subject it looks for. It says that the
  check wrote it and that nothing was sent.
- **It asks for the same draft twice**, which is what a call made again does, and then
  looks for the draft among the drafts of the mailbox. That last line is what
  [a call that was cut off](#a-draft-in-a-gmail-mailbox-outside-shadow-mode) relies on,
  and nothing but a real mailbox can show it.
- **`no` on the last line** means the draft was not found the way the code looks for it.
  Run again after looking at the drafts: the draft is not made a second time, and the
  question is asked again. Report what the mailbox shows.
- **Run on a draft that is there already**, the check makes nothing and only looks. So
  it can be run again after an update without sending the mailbox a new message.
- **While the mailbox is in shadow mode** the check prints `recorded only`, and the
  mailbox is asked nothing.
- **Afterwards** the draft can be deleted by hand. Nothing else was made, and the message
  it answers is as it was.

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
- **A message is answered while the copy holds it.** An archived Gmail message stays in
  the copy and can still be answered. The copy of an iCloud mailbox lets go of an archived
  message at the next sync, and the tools no longer find it. A triage that archives and
  drafts has to draft first. Recorded in the plan for M5b.
- **A mailbox whose own address is not plain ASCII writes no reply.** The tool fails, and
  the worker's log says where. Addresses at Gmail and iCloud are plain.
- **The same text in answer to the same message is one draft for good.** A second run
  that writes the same words gets the first run's draft, also after the owner deleted it.
  A changed word makes a new draft and leaves the old one in the mailbox: no tool deletes
  a draft or changes one.
- **A reply's subject is cut at 200 characters.** Gmail puts a draft into a conversation
  by its thread and its subject, so a reply to a message with a longer subject may show
  apart from it. Not seen on a real mailbox.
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
- **The copy let go of the archived iCloud message at the next sync.** The first sync
  after the check, at 21:00 UTC, said `"gone": 1`. It also fetched and stored one message.
  The line does not say which.

## What the first real draft showed (2026-12-09)

The owner ran [the check that writes one draft](#trying-the-tool-that-writes-a-draft) on
his personal Gmail mailbox, a few minutes after M5a-4d-1 was merged. No real draft had
been written by the tools before. The check then still looked for the draft by the
`Message-ID` it had handed to Gmail.

| | What the check printed |
| --- | --- |
| Before the message was in the copy | `no message with the subject`. Nothing written. |
| In shadow mode | `mail.create_draft: recorded only` |
| With `shadow: false`, three runs in a row | `applied`, `asked again: the same draft`, `found again in the mailbox by its Message-ID: no`, each time |

- **Google took `users.drafts.create` as the code sends it.** `applied` is said only once
  Gmail has answered with the ID of a draft and that ID is written down. So migration
  `0010` was applied too, and the worker's role may write to `mail_drafts`.
- **One request made the draft.** The second call of the first run, and both later runs,
  were answered from the record. Gmail was not asked to make anything again.
- **Gmail did not find the draft by the `Message-ID` it was handed**, in three runs. Google's
  pages do not say what Gmail does with that header. A report from another project says
  that Gmail gives a draft a `Message-ID` of its own each time it is saved
  ([one mailbox, 2026-09-26](https://github.com/rust-works/omni-dev/issues/1966)). Whether that is the cause here, or a search
  that does not reach drafts, the check could not tell.
- **So the draft is looked for another way now**: by its thread, the message it answers
  and its text, which do not depend on that header
  ([how](#a-draft-in-a-gmail-mailbox-outside-shadow-mode)). The fake Gmail of the tests
  now gives a draft a `Message-ID` of its own, so the old way fails there as it did here.
- **Shadow mode is kept for each mailbox apart.** `af mailboxes` showed the Gmail mailbox
  as `LIVE` and the iCloud one in shadow mode.

The same evening, after the way of looking was changed and merged, the owner ran the check
again with `shadow: false`, on the draft that was already there:

```
mail.create_draft: applied
asked again: the same draft
found again in the mailbox: yes
```

- **The draft was found the new way**, by its thread, the message it answers and its
  text. No second draft was made: the tool answered from the record, and the check only
  looked. So Gmail keeps those three as they were handed over, and gives the text of a
  draft inside the answer in `full` format.
- **The mailbox shows the draft once, inside the conversation.** A picture of the mailbox
  from the owner: the drafts folder counts one draft, and the inbox lists the
  conversation of the check's message with two messages, one of them a draft.
- **The mailbox was back in shadow mode afterwards**, by the owner's own two commands
  around the check.
- **Not seen**: who the draft says it is from. The picture does not show it.

## Not verified

- **One real message of each mailbox has been changed, on purpose.** That is all. No run
  has called these tools on real mail, every mailbox is in shadow mode, and no agent
  exists yet.
- **One real draft has been written, by the check, and found again.** No run has drafted
  on real mail. That one draft has a short text in plain ASCII, in a mailbox with one
  draft. Not seen on a real mailbox: a text with other characters or with long lines
  found again, a draft found beyond the first page of a listing, and a call that was
  really cut off.
- **What Gmail does with the `Message-ID` a draft is handed.** Not found by it is all that
  was seen.
- **What Gmail answers when the thread a draft is to join is gone.** The code takes a
  `404` for it, as for a message that is gone. Any other refusal is answered as a provider
  that did not answer, and no draft is made.
- **Whether Gmail shows a draft with the mailbox's own address as its sender.** That it
  joins the conversation of the message it answers was seen once.
- **An archive on iCloud that is cut off between its steps** has been seen only against
  this project's own IMAP server. So has a copy that Apple does not confirm, and a server
  that can move a message.
- **Whether Apple removes a message as soon as it is marked for deletion**, and whether it
  keeps a list of shown folders. The code does not depend on either.
- **What a draft looks like in Apple's mail apps.** A draft was written into the owner's
  iCloud mailbox on 2026-12-10, once its folder for drafts was named: Apple has such a
  folder and does not mark it. The server took the `APPEND`, and a search by
  `Message-ID` found the draft again
  ([MAIL_SENDING.md](MAIL_SENDING.md#what-the-first-real-sends-showed-2026-12-10)).
  Nobody has reported whether Apple's mail apps show it as a draft that can be opened
  and changed.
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
| A reply put together by code: one recipient taken from the message, a subject on one line, a `Message-ID` written exactly or not at all, nothing a sender wrote turned into a header, the same text the same draft | `tests/unit/test_mail_reply.py` |
| Writing a draft over IMAP and finding it again: one message appended to the folder the server marks for drafts, no folder guessed or made, no other message touched, every answer that is not a draft | `tests/unit/test_imap_drafting.py` |
| Writing a draft at Gmail and finding it again by its thread, what it answers and its text: the one request that makes it, a draft of the owner's not taken for it, pages of drafts, every answer that is not a draft, nothing sent | `tests/unit/test_mail_drafting.py` |
| The tools' definitions, what a draft takes and does not take, the MCP server inside the worker, a connection for each call | `tests/unit/test_mail_server.py` |
| Finding messages and labels in the copy, the record of changes and the record of drafts, with the worker's real role | `tests/db/test_mail_store.py` |
| What the tools do, with a real database: every answer and every refusal, both providers, shadow mode and outside it, a draft made once when a call is cut off, and an agent that uses them through the real workflow | `tests/db/workflows/test_mail_tools.py` |
| The `shadow` key of a mailbox | `tests/unit/test_mailboxes.py` |
| The owner's check, that with `--change` it changes the one message sent for it and no other, and that with `--draft` it writes one draft and sends nothing | `tests/db/workflows/test_mail_probe.py` |
| A worker's tools as its settings build them | `tests/unit/test_worker_assembly.py` |
| Each worker of the running stack starts with its seven mail tools, and the check runs in its container | `tests/integration/test_stack.py` |
