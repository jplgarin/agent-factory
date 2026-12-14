# Sending a draft

How a reply an agent drafted leaves a mailbox (SPEC 5.1, M5a-4d-3 in the plan). An agent
cannot send. The owner sends, one draft at a time, with a command that first shows him who
the draft goes to and all of what it says. It works for a Gmail mailbox and for an iCloud
one.

What a draft is and how an agent writes one is in
[MAIL_TOOLS.md](MAIL_TOOLS.md#mailcreate_draft).

| Part | Where |
| --- | --- |
| The seal of a reply, and whether a mailbox still holds it as written | `core/mail/reply.py` |
| What a provider must be able to do to send | `core/mail/provider.py` (`MailSender`) |
| Asking Gmail | `integrations/mail/gmail.py` |
| Handing a message to a mail server (SMTP) | `integrations/mail/smtp.py` |
| Around a send in an iCloud mailbox: the look before, the filing after | `integrations/mail/imap_changes.py` |
| The record of sends | `db/mail.py`, migration `0011` |
| Showing the drafts and sending one, inside a space's worker | `apps/worker/mail_sending.py` |
| The workflows the gateway asks through | `apps/worker/mail_send_workflows.py` |
| The gateway's routes | `apps/gateway/api.py` |
| The owner's commands | `apps/cli/__main__.py` |

## Who sends

The owner, and nobody else.

- **Sending is not a tool.** No agent is given it, under any name, and the tool servers
  of a worker do not hold it. A model cannot ask for a send, and nothing a message says
  can set one off.
- **A send is one request to the gateway**, which needs the token of the space. No agent
  holds that token.
- **The worker sends on the gateway's word, written in the database, and on nothing
  else.** For a request with the space's token the gateway first writes the owner's
  order into `mail_send_orders`: this draft, under this seal. Only the gateway's role
  of the space can write there. The worker looks for that order before anything else,
  uses it in the same step in which it notes that the send has begun, and sends nothing
  without one. An order stands for five minutes and is used once. Who asked, in the
  record and in the audit log, is who the order names.

  Why: a worker is asked through Temporal, and Temporal asks nobody who they are.
  Anything that reaches it can start the workflow that sends, and can have the worker
  show it the draft with its seal first. So the seal says what is sent, and proves
  nothing about who asks. Until 2026-12-14 the worker went by the seal alone
  ([SECURITY.md](SECURITY.md#6-someone-reaches-the-stack-from-the-same-machine)).
- **The owner decides for each draft**, after reading it. There is no setting that sends
  drafts by themselves.

The specification asked for a tool, `mail.send_draft`, that needs an approval each time.
This is stricter. The owner decided it on 2026-12-10: an agent drafts, and he sends. A run
that read mail could never have called such a tool anyway, because a run that has read
what somebody else wrote is refused every tool with an effect outside
([PLAN.md](PLAN.md), G7).

## The two commands

```sh
af --space personal mail drafts
af --space personal mail send 3fa9c2d1e0b4
```

`af mail drafts` lists the drafts the mailboxes of the space were given, newest first:

```
3fa9c2d1e0b4  personal_gmail  2026-12-09T21:14:03Z  to sam@example.com  "Re: Lunch on Friday?"  not sent
```

The first word is the beginning of the draft's ID. It is enough to name the draft, as long
as no other begins the same way.

`af mail send` shows one draft as its recipient would get it, and asks:

```
draft 3fa9c2d1e0b4 in personal_gmail
from:     alex.example@example.com
to:       sam@example.com
subject:  Re: Lunch on Friday?
------------------------------------------------------------
Friday works for me.
See you at one.
------------------------------------------------------------
Type send to send this to sam@example.com:
```

Only the word `send` sends. Anything else leaves the draft where it is.

- **Everything that is sent is shown.** A character that would not show on a terminal, or
  that a terminal would act on, is written out as its number, such as `\u202e`. So a text
  cannot hold something the owner does not see.
- **Only drafts that are in a mailbox are listed.** A draft that was only recorded in
  shadow mode is not in any mailbox, and there is nothing to send.
- **Approving is done here, in a terminal on the owner's machine.** The gateway is
  reachable from nowhere else ([ADR 0007](adr/0007-private-network-and-oauth.md)). A
  channel such as WhatsApp is not built. It would carry the same two steps: show a draft
  under its seal, and ask for the send under that seal.

## Switching it on

Sending is off for every mailbox. The owner switches it on for one mailbox with a line in
`spaces/<space>/mailboxes.yaml`:

```yaml
  - id: personal_gmail
    provider: gmail
    address: alex.example@example.com
    shadow: false
    sending: true
```

- **Both lines are needed.** A mailbox in shadow mode sends nothing, whatever `sending`
  says: shadow mode means that nothing in the mailbox is changed.
- **Only a plain `true` switches it on.** A number or a word in quotes is refused.
- **The file is read at each request**, so the change needs no restart.
- `af mailboxes` says `SENDING ON` for a mailbox that may send.

## What keeps a send to what the owner approved

- **The draft is shown from the record, under a seal.** The seal is one word that stands
  for everything a recipient gets: who the reply is from and to, its subject, the message
  it answers and its text (`core.mail.reply.seal`). The send is asked for under that
  seal. If what would be sent has another seal by then, nothing is sent.
- **The request to send carries the seal and nothing else.** There is no way to hand
  over a recipient or a text with it.
- **Who it goes to was never the model's choice.** The recipient is the one address the
  answered message came from, and the subject is that message's
  ([MAIL_TOOLS.md](MAIL_TOOLS.md#mailcreate_draft)). They are built again from the copy
  of the mailbox when the draft is shown, the same way as when it was written.
- **The mailbox has to hold the draft still exactly as it was written.** Before the send,
  the whole draft is read from the mailbox and compared: plain text, from the mailbox's
  own address, to that one address, no copy to anybody, no other address for answers,
  the same subject and the same text. A draft somebody changed in a mail program is not sent from here. The owner can
  send that one from his mail program.
- **A draft that can no longer be shown is not sent.** That is the case once the message
  it answers has left the copy of the mailbox, or once retention has deleted the draft's
  text.

## What keeps a message from going out twice

A send cannot be taken back, and a second copy to the same person is the one mistake this
part must not make. So it would rather not send than send twice.

1. Before the mailbox is asked to send, the send is written down as `asked`, in one step
   with an entry in the audit log. Of two requests for the same draft, only one gets to
   write that.
2. Then the mailbox is asked, once. Nothing tries again by itself: the workflow runs the
   step a single time.
3. How it ended is written down: `sent`, or `not_sent`.

| The record says | Meaning | A new request |
| --- | --- | --- |
| nothing | Nobody asked for this draft to be sent | Goes ahead |
| `sent` | The provider took the message | Refused: already sent |
| `not_sent` | The provider said no before it took the message. Certain. | Goes ahead |
| `asked` | The send was begun and was cut off. Nobody knows whether the message went out. | Refused, every time |

- **Only a refusal counts as certain.** Gmail answers a refusal before it does anything.
  No answer, a connection that broke or an error of Gmail's own leaves the record at
  `asked`.
- **After `asked`, the owner has to look.** The command tells him to look in the
  mailbox's sent mail. If the message is not there, he sends the draft from his mail
  program. Nothing here sends it again.
- **The database keeps these steps itself.** A trigger refuses every other change of a
  row, such as from `sent` back to `asked`, whatever the code asks for
  ([DATABASE.md](DATABASE.md)).

## What Gmail is asked

| Step | Request |
| --- | --- |
| Is the draft still as it was written | `users.drafts.get` with `format=raw`: the whole message as Gmail keeps it |
| Send it | `users.drafts.send` with the draft's ID and nothing else |

- **Gmail sends the draft as it is in the mailbox**, to whoever its headers name. That is
  why the whole draft is read and compared first. A recipient somebody added would
  otherwise go out with it.
- **Gmail files the message itself**: the draft leaves the drafts and the message is in
  sent mail, in the conversation it answers.
- **No new permission is needed.** `users.drafts.send` is allowed with `gmail.modify`,
  which is what this system holds (Google's reference of the method).
- Between the look and the send there is a moment in which a draft could still be
  changed. Gmail has no request that sends a draft only if it is unchanged.

## What an iCloud mailbox is asked

An IMAP server does not send. A draft of an iCloud mailbox leaves over SMTP, through the
server Apple names for it, `smtp.mail.me.com` on port 587, with the app-specific
password the worker already holds for reading
([ADR 0006](adr/0006-imap-library.md)). Around that, this does what a mail program does.

| Step | Sent to the server |
| --- | --- |
| Is the draft still as it was written | IMAP: the drafts' folder opened read-only, a search for the draft's `Message-ID`, and each message found read whole with `BODY.PEEK` and compared |
| Send it | SMTP: `STARTTLS`, `AUTH`, `MAIL FROM`, one `RCPT TO`, `DATA` |
| Keep it as sent mail | IMAP: a search of the folder of sent mail for the `Message-ID`, and an `APPEND` of what went out if it is not there |
| Take the draft out | IMAP: the drafts' folder opened for writing, `\Deleted` set on the one draft, `UID EXPUNGE` of that one |

- **What goes out is the reply as it was shown**, written anew with the moment it is
  sent. It is not read from the mailbox. The mailbox is only asked whether it still
  holds the same.
- **One recipient, named in the conversation with the server**: the one address the
  reply goes to. The headers of a message decide nothing about where an SMTP server
  delivers it.
- **Nothing is said on the connection before it is encrypted**, and the server's
  certificate is checked against its name. A server that offers no encryption is not
  given the password.
- **The name to log in with for sending is the mailbox's whole address**, which is what
  Apple asks for. A `login:` that is a whole address is used for both
  ([MAILBOXES.md](MAILBOXES.md)).
- **A refusal is certain up to the last moment.** The server says no to the login, the
  sender, the recipient or the message, each with its number, and nothing went out.
  Only when the whole message was handed over and no answer came is the send `unknown`.
- **The draft is moved, and never only removed.** It is taken out of the drafts only
  once the message is in the folder of sent mail, and by its own number. A server
  without `UID EXPUNGE` keeps the draft: the other way to remove a message would take
  every message with it that another mail program marked for deletion.
- **Tidying cannot undo a send.** If the copy cannot be written or the draft not taken
  out, the send is still recorded as `sent`, and the command says that the draft may
  still be among the drafts and must not be sent again.
- **A draft changed in a mail program is not sent.** A mail program may save a changed
  draft under the same `Message-ID`, so finding the name is not enough: what is found is
  read and compared.

## Every way a send can end

`af mail send` ends with one line. It succeeds only for `sent`.

| Outcome | What the command says | What was done |
| --- | --- | --- |
| `sent` | `sent` | The provider took the message |
| `sent`, not filed | The message went out, but the mailbox could not be tidied. Do not send the draft again. | The provider took the message. The draft may still be among the drafts. The command succeeds. |
| `not_ordered` | The worker found no order of yours for this draft | Nothing. Seen only by a request that did not come through the gateway, or one that waited more than five minutes for the worker. |
| `shadow_mode` | The mailbox is in shadow mode | Nothing. The mailbox was not asked. |
| `sending_off` | Sending is switched off for the mailbox | Nothing. The mailbox was not asked. |
| `not_as_shown` | What would be sent is no longer what you were shown | Nothing. The mailbox was not asked. |
| `already_sent` | This draft was already sent | Nothing |
| `earlier_unknown` | An earlier send was cut off. Look in sent mail. | Nothing |
| `not_kept` | The draft can no longer be shown in full | Nothing |
| `unknown_mailbox` | The draft's mailbox is no longer in the configuration | Nothing |
| `not_supported` | The mailbox's server has no safe way to do this | Nothing |
| `no_access` | The mailbox cannot be reached with the access this system holds | Nothing was sent |
| `no_answer` | The provider did not answer | It was asked about the draft only. Nothing was sent. |
| `draft_changed` | The mailbox no longer holds the draft as it was written, and in a word what differs | Nothing was sent |
| `not_sent` | The provider refused it | Nothing was sent. It can be asked for again. |
| `unknown` | The send was cut off. Look in sent mail. | Not known. This draft is not sent again from here. |

A draft that is not found is answered with `404`, and the beginning of an ID that fits
several drafts with `409`.

With `draft_changed` the command says in brackets what about the draft is not as it was
written. It is the first thing found, as one of a few fixed words, so nothing of the
draft is in it:

| Word | The draft in the mailbox |
| --- | --- |
| `gone` | is not there: sent or thrown away |
| `not plain text` | has a file, or is written as a web page |
| `other headers` | has a copy, a blind copy, another address for answers or another sender |
| `recipient` | does not go to the one address, or goes to more |
| `sender` | is not from the mailbox's own address |
| `subject` | is called something else |
| `message answered` | answers another message, or none |
| `text` | says something else |
| `unreadable` | cannot be read as a message |

## What is recorded

- **`mail_sends`**: one row for each draft a send was asked for, with the seal, who
  asked, how far it got and, once sent, what the provider calls the message. No address
  and no text.
- **The audit log**: an entry `mail_send` when a send is begun, and one when it ends as
  `sent`, `not_sent` or `unknown`. Each names the mailbox, the draft and the seal, and
  the owner as the one who asked. No address and no text.
- **The log** of the worker: one line `mail_send` for each request, with the mailbox,
  the first characters of the draft's ID and the outcome.
- **Temporal's history** of the space holds what the owner was shown: the recipient, the
  subject and the text. It is the space's own namespace, where the text of a draft
  already is from the call that wrote it.

## Trying it

With a draft in a Gmail mailbox, such as the one
[the check with `--draft`](MAIL_TOOLS.md#trying-the-tool-that-writes-a-draft) writes in
answer to a message the owner sent himself:

1. Switch shadow mode off and sending on for the mailbox in `mailboxes.yaml`.
2. `af --space personal mailboxes` shows `LIVE  SENDING ON` for it.
3. `af --space personal mail drafts` lists the draft.
4. `af --space personal mail send <id>` shows it. Type `send`.
5. Look in the mailbox: the reply is in sent mail and no longer in the drafts.
6. `af --space personal mail send <id>` again answers that the draft was already sent.
7. Take both lines out of `mailboxes.yaml` again.

The reply of that check goes to the owner's own address, because the message it answers
came from there.

For an iCloud mailbox the steps are the same. In step 5, look also whether the draft is
gone from the drafts in Apple's Mail.

## What the first real sends showed (2026-12-10)

The owner ran the check on his own two mailboxes, with drafts that answer messages he
had sent himself from one mailbox to the other.

- **An iCloud mailbox has a folder for drafts that the server does not mark as such.**
  It marks the folder of sent mail. So the folder has to be named once with
  `drafts_folder` ([MAILBOXES.md](MAILBOXES.md)). After that the draft was written,
  found again, and reported once.
- **The first reply to a message from Gmail was refused by this system's own check**,
  and nothing was written. A Message-ID of Gmail's is 68 characters long, and with the
  header's name before it the header is folded over two lines. The check that a reply
  names exactly the message it answers did not read a folded header. It was corrected
  the same evening, and every length is tested now.
- **Apple's server took the send**: the login with the mailbox's whole address and the
  app-specific password, the mailbox's address as the sender, and the message. The
  command answered `sent`, which says that the copy for sent mail and the removal of
  the draft went through. The message arrived at the Gmail mailbox.
- **Gmail took the send**: the look before it found the draft as it was written, so
  Gmail hands a draft back with the recipient, the sender and the subject it was given.
  `users.drafts.send` answered yes, and the message arrived at the iCloud mailbox.
- **A draft that had been sent was not sent again.** The command answered that it was
  already sent.
- **A draft that was no longer in the Gmail mailbox was not sent**, and the command
  said `gone`. The record still lists such a draft as not sent: it does not learn that
  a draft was thrown away in the mailbox.

## Not verified

- **What Gmail's own pages show after a send.** For the iCloud mailbox the owner looked
  in Apple's Mail on 2026-12-10: the reply had left the drafts and was in sent mail. For
  the Gmail mailbox the server answered that the draft was sent, and nobody has reported
  looking at its drafts afterwards. The draft that was `gone` on the first try was one
  the owner had deleted himself.
- **What the recipient sees as the sender**, beyond that the message arrived.
- **Whether Apple keeps a copy of what it sends by itself.** If it does, no second one
  is written.
- **An address that is an alias of the iCloud account as the sender.**
- **Whether a draft that Apple's Mail saved again keeps its `Message-ID`.** If it does
  not, a changed draft is simply not found, and nothing is sent either way.
- **A send that is really cut off.** It is tested with a provider that sends and never
  answers.
- **A reply with letters outside ASCII, or to anybody but the owner himself.**

## Tests

| What | Where |
| --- | --- |
| The seal, and telling a draft that was changed from one that was not | `tests/unit/test_mail_reply.py` |
| What Gmail is asked, and telling a refusal from no answer | `tests/unit/test_gmail_sending.py` |
| Handing a message over by SMTP: taken, certainly not, or not known | `tests/unit/test_smtp_sending.py` |
| Around a send in an IMAP mailbox: the look, the copy in sent mail, the draft taken out and no other message | `tests/unit/test_imap_sending.py` |
| The switch in the configuration | `tests/unit/test_mailboxes.py` |
| The two commands: what is shown, what is asked, what each ending says | `tests/unit/test_cli_mail_send.py` |
| The table of sends: one beginner, the steps a row may take, what a worker may not do | `tests/db/test_mail_sends.py` |
| The send inside a worker: what stops it, what is recorded, never twice | `tests/db/workflows/test_mail_sending.py` |
| The gateway's routes | `tests/db/test_gateway_api.py`, `tests/unit/test_gateway_runs.py` |
| The commands against the running stack | `tests/integration/test_stack.py` |
