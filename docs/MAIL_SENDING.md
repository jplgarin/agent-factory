# Sending a draft

How a reply an agent drafted leaves a mailbox (SPEC 5.1, M5a-4d-3 in the plan). An agent
cannot send. The owner sends, one draft at a time, with a command that first shows him who
the draft goes to and all of what it says.

What a draft is and how an agent writes one is in
[MAIL_TOOLS.md](MAIL_TOOLS.md#mailcreate_draft).

| Part | Where |
| --- | --- |
| The seal of a reply, and whether a mailbox still holds it as written | `core/mail/reply.py` |
| What a provider must be able to do to send | `core/mail/provider.py` (`MailSender`) |
| Asking Gmail | `integrations/mail/gmail.py` |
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

## An iCloud mailbox

Nothing sends from an iCloud mailbox yet. A draft of one is listed and shown, and
`af mail send` answers that nothing sends from this kind of mailbox. Sending there needs
SMTP, which is the next part (M5a-4d-4).

## Every way a send can end

`af mail send` ends with one line. It succeeds only for `sent`.

| Outcome | What the command says | What was done |
| --- | --- | --- |
| `sent` | `sent` | The provider took the message |
| `shadow_mode` | The mailbox is in shadow mode | Nothing. The mailbox was not asked. |
| `sending_off` | Sending is switched off for the mailbox | Nothing. The mailbox was not asked. |
| `not_as_shown` | What would be sent is no longer what you were shown | Nothing. The mailbox was not asked. |
| `already_sent` | This draft was already sent | Nothing |
| `earlier_unknown` | An earlier send was cut off. Look in sent mail. | Nothing |
| `not_kept` | The draft can no longer be shown in full | Nothing |
| `unknown_mailbox` | The draft's mailbox is no longer in the configuration | Nothing |
| `not_supported` | Nothing sends from this kind of mailbox yet | Nothing |
| `no_access` | The mailbox cannot be reached with the access this system holds | Nothing was sent |
| `no_answer` | The provider did not answer | It was asked about the draft only. Nothing was sent. |
| `draft_changed` | The mailbox no longer holds the draft as it was written | Nothing was sent |
| `not_sent` | The provider refused it | Nothing was sent. It can be asked for again. |
| `unknown` | The send was cut off. Look in sent mail. | Not known. This draft is not sent again from here. |

A draft that is not found is answered with `404`, and the beginning of an ID that fits
several drafts with `409`.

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

## Not verified

**Nothing has been sent from a real mailbox.** What is asked of Gmail is written from
Google's reference and tested against this project's own fake of the API. Not seen at
Google:

- **Whether Gmail hands a draft back with the headers it was given.** The look before a
  send needs the one recipient, the sender and the subject to read as they were written.
  The first real draft showed that Gmail replaces the `Message-ID`
  ([MAIL_TOOLS.md](MAIL_TOOLS.md#what-the-first-real-draft-showed-2026-12-09)), which
  the look does not depend on. If Gmail changes more, the send answers `draft_changed`
  and nothing goes out.
- **What Gmail answers to `users.drafts.send`**, and that the message then is in sent
  mail and in the conversation.
- **What the recipient sees as the sender.**
- **A send that is really cut off.** It is tested with a provider that sends and never
  answers.

## Tests

| What | Where |
| --- | --- |
| The seal, and telling a draft that was changed from one that was not | `tests/unit/test_mail_reply.py` |
| What Gmail is asked, and telling a refusal from no answer | `tests/unit/test_gmail_sending.py` |
| The switch in the configuration | `tests/unit/test_mailboxes.py` |
| The two commands: what is shown, what is asked, what each ending says | `tests/unit/test_cli_mail_send.py` |
| The table of sends: one beginner, the steps a row may take, what a worker may not do | `tests/db/test_mail_sends.py` |
| The send inside a worker: what stops it, what is recorded, never twice | `tests/db/workflows/test_mail_sending.py` |
| The gateway's routes | `tests/db/test_gateway_api.py`, `tests/unit/test_gateway_runs.py` |
| The commands against the running stack | `tests/integration/test_stack.py` |
