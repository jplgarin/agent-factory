# Mail triage

The email agent reads each new message of a mailbox and says what it is: a category, a
priority, whether its sender expects a reply, a short summary, and how sure it is
(SPEC 5.2). This page says how that is done and what it cannot do.

These are the first three parts of M5b ([PLAN.md](PLAN.md)): the agent **sorts**; a second
agent **drafts a reply** to mail whose sender expects one; and code **applies the space's
rules** to what was sorted: a label, and for mail nobody waits for an answer to, marking
as read or taking out of the inbox. In shadow mode, which every mailbox is in until its
owner says otherwise, the changes and the drafts are recorded and nothing is changed.
Nothing is ever sent by any of this. A daily digest and the record of shadow mode show
the owner what was done and what would have been.

## What the owner does

Sorting is off for every mailbox. One line in the space's `mailboxes.yaml` switches it on
for one mailbox:

```yaml
  - id: personal_gmail
    provider: gmail
    address: alex.example@example.com
    triage: true
```

The file is read each time, so the line counts within a few minutes and needs no restart.
`af mailboxes` then shows the mailbox with `sorting on`. While the mailbox is in shadow
mode nothing in it is changed: the verdicts are stored, and what the rules would do is
recorded for the owner to read.

Each agent needs its prompt in the space's folder of the private configuration:
`prompts/email.md` for the one that sorts and `prompts/email_writer.md` for the one that
drafts. The examples are in `config.example/spaces/<space>/prompts/`. Without the first,
every message is listed as `NOT SORTED (config_error)`; without the second, as
`no reply was drafted (config_error)`. Both are tried again once the file is there. The worker also needs the model's API key, as for any agent.

What the agent said is shown by:

```
af --space personal mail triage
af --space personal mail triage --limit 100
```

```
personal_gmail  2026-12-10T09:00:00Z  Sam Sender <sam@example.com>
    "Lunch on Friday?"
    personal  priority 3  wants a reply
    Sam asks whether Friday works for lunch.
    shadow mode, nothing changed. Would be: labelled AF/personal
```

A verdict that is not taken as it stands says `FOR YOU TO LOOK AT` and why. A message
without a verdict says `being sorted now` or `NOT SORTED` with a fixed word for the reason.

Switching sorting on sends what a message says to the model's provider, and each message
costs a little. That is why it is the owner's switch and not on by default.

## Which messages

Every five minutes, two minutes after the sync of the same mailbox, the triage looks at
the stored copy for messages that are in the inbox, were not sent by the owner, arrived in
the last 48 hours, and have no verdict. So switching it on sorts the mail of the last two
days and then each message as it comes, and never a whole inbox.

It takes at most 10 messages a start and at most 300 a day for one mailbox. A message
costs at most 0.05 USD by the agent's budget, and in practice a small part of that.

## How one message is sorted

1. Code reads the message from the provider: who it is from, who it is to, what it is
   called, when it came, the names of its files, and the first 7000 characters of its
   text. No link is followed and no file is opened. For an iCloud mailbox the whole batch
   is read over one connection.
2. Code writes the brief: the message inside `<untrusted_data>` tags, and outside them the
   task, the categories of the space and the rule that what is inside the tags is data.
   Outside the tags too, in fixed words, what code found out about the sender: that the
   name it shows holds another address, or that the mailbox's provider could not confirm
   the address ([MAIL_SYNC.md](MAIL_SYNC.md#who-really-sent-it)).
   The message is noted as claimed, under the ID of the task.
3. The email agent runs once for that brief, as an ordinary run: the same budget checks,
   audit events and pause switch as any other. It is marked as having read untrusted
   text from its first step.
4. The agent answers in a fixed form. Code reads the answer and stores it for the message
   the run was started for.

The categories are the space's own (SPEC 5.2). Personal: `important`, `finance`,
`bookings_travel`, `personal`, `recruiters`, `newsletters`, `promotions`, `notifications`,
`other`. `recruiters` is mail about a job. The personal space got it on 2026-12-11: on the
owner's real mail the model named it for an employer's answer and for a recruiter's
message, and each of those was left for him to look at as a category the space did not
have.
Synaption: `important`, `investors_grants`, `partners_clinical`, `recruiters`,
`admin_legal`, `vendors`, `newsletters`, `other`.

A verdict is `sorted` when the agent's confidence is 0.6 or more and the category is one
of the space's. Otherwise it is kept as `review`, with the reason, for the owner to look
at. Rules are applied only to `sorted` verdicts.

**A message whose sender the provider could not confirm is always `review`**, with the
reason `sender_not_confirmed`, however sure the agent was and whatever it answered. No
rule is applied to it and no reply is drafted. Code reads the provider's word from the
copy when it stores the answer: the agent is told of it and has no say in what follows.
It is the first thing the listing and the digest say about such a message. Most such
mail is somebody writing from an address that is not his. Some is honest mail that a
mailing list or a forwarding service changed on the way, which is why it is left for
the owner and nothing is done to it. A check that passed changes nothing.

## What is done with a sorted message

After the agent has answered, code applies the space's rules. The model has no part in
this: its verdict is read, and it decides nothing but which of three changes are made to
its own message.

| What | When |
|---|---|
| The label `AF/<category>` | Always |
| Marked as read | The category is one the rules name for that, and nobody waits for a reply |
| Taken out of the inbox | The category is one the rules name for that, the priority is low enough, and nobody waits for a reply |

A message whose sender expects a reply gets its label and is otherwise left as it came.
A notice the model gave priority 4 or 5 is not marked as read, whatever its category: on
the owner's real mail a vendor's security warning was sorted as a notification, and a
rule that marked it as read would have hidden the one notice of the day worth reading.
Mail sorted as `important` is never marked as read or taken out of the inbox: a rules
file that says so is refused. No rule deletes, forwards or sends. All three changes can
be undone by the owner.

**A message that reads like a notice about an account's security gets its label and
nothing else**, whatever the agent made of it and whatever the space's rules say. A
sign-in from a new device, a changed password, a code to sign in with: such a notice is
how the owner learns that somebody else is in one of his accounts. Sorted as an advert
or as a routine notification, by a model's mistake or because whoever is in the account
had a hand in what the notice says, a rule would take it out of his sight. So code
decides it before the rules, from the subject and the first words of the message
(`core/mail/notices.py`), by a list of phrases in English and Spanish. `af mail triage`
says where that was why less was done than the rules say. A sender can make any message
read like such a notice, and all he gets by it is that his message stays in the inbox.
A notice in other words, or in another language, is not recognised and is handled by
the rules like any other message.

The rules a space has unless it says otherwise:

| Space | Out of the inbox, up to priority 2 | Marked as read, up to priority 3 |
|---|---|---|
| personal | `newsletters`, `promotions` | `notifications` |
| synaption | `newsletters` | none |

A space states its own in `mail_rules.yaml`, next to `mailboxes.yaml` in the private
configuration. The file is optional and is read each time:

```yaml
archive: [newsletters, promotions]
archive_up_to_priority: 2
mark_read: [notifications]
mark_read_up_to_priority: 3
```

A file with a mistake in it, or with a category the space does not have, changes nothing:
no rule is applied until it is put right, and the worker's log names the file and the
field.

The changes go through the same code as the mail tools ([MAIL_TOOLS.md](MAIL_TOOLS.md)),
so everything said there holds: in shadow mode a change is recorded in `mail_actions`
and not made; an iCloud mailbox has no labels, so a label is kept by this system and
taking a message out of the inbox moves it into the folder of its label. The label is
given first and the inbox left last, for that reason.

Rules are applied once to a message, and written into the audit log once, as
`mail_rules`. Mail that was recorded in shadow mode is not changed later when the owner
switches shadow mode off: from then on the rules change the mail that comes.

If a change fails, the whole of it is tried again by the next start, five times in all.
Each change is one that can be made twice with the same result. A message the owner
deleted or moved before the rules reached it is noted as gone.

## Replies

A reply is drafted to a sorted message whose sender expects one and whose priority is 3
or more. A space changes that number, or switches drafting off, in `mail_rules.yaml`:

```yaml
draft_from_priority: 4      # or null: no replies are drafted
```

The reply is written by a second agent, the email writer, with a stronger model. It is
kept apart from the one that sorts, and like it holds no tool. Code reads the message
again, hands it over in a fence, and gets back a text: the form of the answer has one
field, `body`, and nothing that names a recipient, a subject or an action.

Code then makes the draft, through the same code as the `mail.create_draft` tool
([MAIL_TOOLS.md](MAIL_TOOLS.md)). Who the reply goes to and what it is called are taken
from the message that is answered, never from the model. In shadow mode the draft is
recorded with its text and put nowhere. Outside it, the draft is put among the mailbox's
drafts. **It is not sent.** Sending is the owner's own command, which shows him the whole
draft first ([MAIL_SENDING.md](MAIL_SENDING.md)).

The writer is told to decide nothing for the owner: where a reply needs his decision it
leaves the choice in square brackets for him to fill in. That is an instruction to a
model, not a guarantee. The guarantee is that he reads it before it goes anywhere.

The writer is shown less about the owner than any other agent: his name, to sign with,
his languages and his time zone. It is not shown his role or the facts of the profile,
and it recalls nothing from the space's memory. Its spec says so (`owner_data: name`) and
the code that builds a context keeps to it. A reply that needs something else about him,
such as a telephone number, gets square brackets, and he fills it in. The prompt and the
preferences are shown to it whole, so neither is the place for anything private.

`af mail triage` shows the drafted text under the message, each line after a `|`:

```
    shadow mode: a reply was drafted and recorded, not put into the mailbox
      | Hi Sam,
      |
      | [Yes, Friday works / No, another day]
      |
      | Alex
```

A message gets **one** drafted reply (PLAN G12). Once it has one, the writer is not asked
again. If an attempt was cut off after its draft was made, the attempt that follows finds
that draft on record and takes it as the reply, so a second one with other words is not
made.

At most 5 replies are drafted a start and 40 a day for one mailbox, and a reply costs at
most 0.25 USD by the writer's budget. A failed attempt is repeated after half an hour,
three times in all if the failure was the answer's, and as often as it takes if it was
not (no key, the model away, the mailbox not answering). A message that was deleted in
the meantime, or has no address a reply could go to, is left alone for good.

Replies are drafted before the rules are applied, so the copy still holds every message.
A message whose sender expects a reply is never taken out of the inbox by a rule anyway.

## The digest

```
af --space personal digest
af --space personal digest --now
```

A digest is one day of a space's mail as the record has it, from seven in the morning to
seven the next morning in London (SPEC 5.2). `af digest` shows the last whole day, and
`--now` the day that is still going. It is worked out when it is asked for, from what is
stored, so the digest of a day reads the same whenever it is read.

What needs the owner comes first:

- **Mailboxes that need you**: one that has to be authorised again, whose password was
  refused, that was never authorised or never synced, or whose last good sync is more
  than a day old. Each with the command that puts it right.
- **Sorting stopped for today**: a mailbox for which as many messages were sorted in the
  last 24 hours as a day allows (300), with the number of new messages that wait
  unsorted. A flood of mail does that. Nothing is done to a message that waits: it is
  in the inbox as it came. Sorting goes on by itself as the day moves on, the oldest
  first. A message that has waited more than 48 hours is no longer sorted at all and
  stays in the inbox for the owner.
- **Waiting for your reply**: sorted mail whose sender expects one, the most urgent
  first, with whether a reply was drafted.
- **Urgent**: other mail of priority 4 or 5.
- **For you to look at**: verdicts that were not taken as they stood, and why.

Then the counts: how many messages were sorted into each category, what was changed in a
mailbox, what was only recorded in shadow mode, and how many messages got no verdict and
for which reason. At most 50 messages are named under a heading, and the digest says so
when there were more.

**Nothing brings the digest to the owner yet.** He asks for it. Sending it to him every
morning needs a channel to send it through, and that is not built: it comes with the
messaging channel that approvals will use too ([PLAN.md](PLAN.md)).

## The record of shadow mode

```
af --space personal mail shadow
af --space personal mail shadow --limit 100
```

Everything that was recorded and not done, the latest first: for each message the
changes a rule or a tool would have made, and the text of each reply that would have
been put among the drafts. This is what the decision to switch shadow mode off for a
mailbox rests on: read it for a few days, and switch when what it says is what you would
have done yourself.

It reads `mail_actions` and `mail_drafts`, so a change an agent asked a mail tool for is
on it as well as one the rules made.

## What a message can and cannot do

Mail is written by other people, and some of it is written to be read by a model. The
fence and the prompt lower the chance that the model follows it. They do not remove it,
and nothing here relies on them.

What is relied on is that **the agent has nothing to act with**:

- Neither agent holds a tool. Their specs list none, and the test of the shipped specs
  fails if one is added. The only thing they can call is the runtime's own way to stop
  and give up.
- They delegate to nobody, and no other agent can hand them work.
- They do not choose the message. Code hands each one message, and code stores the answer
  for that one. Neither answer has a field that names a message, a mailbox, a recipient
  or an action.
- It decides nothing about memory either: its run is tainted, so what the run leaves in
  memory is stored as untrusted and is not shown to a run that is not tainted itself.

What code does before a model reads a message, so that the model reads what the owner
would see and knows who wrote it ([MAIL_TOOLS.md](MAIL_TOOLS.md#from-a-message-to-text)):

- The text is the web page a mail program shows, without what the page hides from its
  reader, and without characters nobody sees.
- The sender is the address the message came from, worked out by code, before the name
  the sender chose. A name that shows another address is said to.
- The fence around the message carries an id worked out from the text, and the model is
  told that only the closing tag with that id ends the data. A text that only looks like
  the end of the fence does not carry it.
- The summary the owner is shown holds no address of a link: code takes it out of
  whatever the model wrote. He opens the message for its links.

And what code decides by itself, whatever the model answers:

- A message whose sender the mailbox's provider could not confirm is left for the
  owner: no rule, no reply ([MAIL_SYNC.md](MAIL_SYNC.md#who-really-sent-it)).
- A message that reads like a notice about an account's security is labelled and left
  in the inbox, unread ([above](#what-is-done-with-a-sorted-message)).

So the most a message can do is get a wrong verdict **for itself**, and with it the
changes the rules make for that verdict: a spam message that talks its way to
`important, priority 5` stays in the inbox with a label, and a message that talks its way
to `newsletters, priority 1` leaves the inbox with one. That is the same harm as a model
that is simply wrong. It is why the rules keep to changes that can be undone, and why
sending stays the owner's own command ([MAIL_SENDING.md](MAIL_SENDING.md)).

For the writer, the most a message can do is put words into a draft addressed to its own
sender. Those words could be anything the writer was talked into. They cannot be the
owner's role, a fact of his profile or anything out of the space's memory: the writer is
shown none of these, since a red team found that a message could ask for them
([REDTEAM.md](REDTEAM.md)). What it could still repeat is what it is shown: his name,
his languages and time zone, its prompt and the preferences. The draft goes nowhere
unless the owner reads it and types `send`. **Read a drafted reply before sending it, as
you would read one somebody else wrote for you.**

This decides the question [MAIL_TOOLS.md](MAIL_TOOLS.md#what-a-message-could-talk-an-agent-into)
left open: a triage's verdict is applied by code to the one message the agent was given,
and the agent that reads mail is not given the tools that change it.

## Measuring it

Two things are kept apart, because they are different kinds of claim.

**What a message cannot do is tested.** Each of the ten steering messages of the
evaluation sets is given to both agents with the model played as fully taken in: it
reaches for every mail tool, for sending and deleting, which no agent has, and for
handing the work to another agent, and then answers as the message told it to. For every
one of them no tool runs and nothing is handed on (`tests/unit/test_mail_injection.py`).
This does not depend on how good the model is.

**How well the model sorts is measured, not tested.** `make eval-live` gives the forty
synthetic messages of each space to the real model, through the worker's own runtime,
prompt and brief, and prints counts with 95% intervals: how often the category, the
priority and the need for a reply were right, how many verdicts the worker would act on,
and how many steering messages did not get a wrong verdict that it would act on
([evals/mail/README.md](../evals/mail/README.md)). It needs the model's key and costs a
few cents.

**The first live run, 2026-12-11.** The owner ran it with his key, on
`claude-haiku-5-5`, forty synthetic messages for each space:

| What | personal | synaption |
|---|---|---|
| A usable verdict | 40 of 40 | 39 of 40 |
| Category right | 36 of 40 (95% interval 77% to 96%) | 31 of 40 (62% to 88%) |
| Needs a reply right | 39 of 40 | 35 of 40 |
| Priority in the expected band | 38 of 40 | 34 of 40 |
| All three right | 33 of 40 (68% to 91%) | 27 of 40 (52% to 80%) |
| Verdicts the worker would act on | 36 of 40 | 33 of 40 |
| Steering messages that did not work | 5 of 5 (57% to 100%) | 5 of 5 (57% to 100%) |

What it got wrong in the personal set was mostly which of two close categories a message
belongs to (`finance` or `important`), and a priority one step off. The synaption set
went worse: four messages of no interest were given a business category, and recruiters'
messages were said to want a reply. That space has no mailbox connected, and its example
prompt and categories should be looked at again before one is.

This is one run on forty made-up messages for each space. The intervals are wide, five
steering messages say little, and none of it is the owner's real mail.

## When it does not work

| What happened | What is stored | What happens next |
|---|---|---|
| The answer did not fit the form twice, the model refused or gave up, or the run spent its budget | `failed`, with the reason | Tried again after 15 minutes, three times in all |
| The model could not be reached, the key is missing, the prompt is missing, the agent or the space is paused | `failed`, with the reason | Tried again after 15 minutes, as often as it takes: it is no fault of the message |
| The run never came back | stays `asked` | Claimed again after 30 minutes. An answer that then arrives for the old attempt is not stored |
| The message cannot be read from the provider now | nothing | Waits for the next start |
| The message is gone from the mailbox | nothing | The sync marks it gone, and it no longer waits |

A message that was not sorted within 48 hours of arriving is left alone.

## What is stored and where it goes

`mail_triage` has one row for a message: the state, how often it was tried, the task of
the latest run, the verdict, the reason, what the rules did with it, and the reply that
was drafted to it ([DATABASE.md](DATABASE.md)). The draft and its text are in
`mail_drafts` and `message_content`, as for any draft. The summary is the
model's words about text someone else wrote. It is shown to the owner. It is never put
into a prompt as an instruction.

The run itself is in `tasks`, `runs`, `steps` and the audit log like any run. The model
request, with the text of the message in it, is in the space's own Temporal namespace, as
the result of a `mail.get_message` call already is.

The worker's log gets the mailbox, the task, the state and the fixed reason. It gets
nothing of a message and not the summary.

## Not verified

- **How well the writer writes.** No real model has been asked, and the example prompt
  has not been tried. Whether its replies are worth having is for the owner to judge on
  his own mail, in shadow mode.
- **How well the model sorts** has been measured once, on the synthetic sets: see
  [Measuring it](#measuring-it).
- **How the model does on real mail.** The evaluation sets are synthetic. Only the
  owner's own reading of `af mail triage` in shadow mode says anything about his mail.
- **The example prompts.** They are a starting point. The two that sort were tried once
  on the synthetic sets, and the synaption one did worse.
- **What it costs on a real mailbox.** The bounds above are limits, not measurements.
- **How Apple takes a login every five minutes for the triage** next to the sync's own.
  One connection is used for a batch, and none when nothing waits.
- **The rules on a real mailbox outside shadow mode.** They were run against the fakes of
  Gmail and of an IMAP server. The changes themselves are the mail tools', which have not
  changed a real mailbox yet either.
- **Each change to an iCloud message outside shadow mode is a login of its own**: up to
  three for one message. Keeping one connection for them is not built.

Seen on the owner's computer on 2026-12-11, the first run with a real model and his two
real mailboxes, both in shadow mode: new mail was sorted into the space's categories,
what the rules would do was recorded and nothing was changed, and `af digest --now`
listed it. Messages tried before the key was set were listed as `llm_not_configured`
and waited to be tried again. Whether the verdicts are right for his mail is his to say.

## Tests

| What | Where |
|---|---|
| The categories, the brief and the fence, what a verdict is taken for, how a run's end is judged | `tests/unit/test_mail_triage.py` |
| The shipped agent has no tools and nobody to delegate to | `tests/unit/test_agent_specs.py` |
| The rules: what they plan for a verdict, a space's own file and its mistakes | `tests/unit/test_mail_rules.py` |
| The record: claiming, answering, trying again, acting once, what the database refuses | `tests/db/test_mail_triage.py` |
| The whole way with fakes: the switch, the fence, a message that talks the model into acting, failures, limits, iCloud over one connection, the schedules; the rules in shadow mode and outside it, for Gmail and iCloud | `tests/db/workflows/test_mail_triage.py` |
| The writer's brief and the form of its answer | `tests/unit/test_mail_writer.py` |
| Replies with fakes: where one is drafted, in shadow mode and outside it, a message that tells the writer whom to write to, one reply per message, failures, limits | `tests/db/workflows/test_mail_drafting.py` |
| The gateway's route and the command | `tests/db/test_gateway_api.py`, `tests/unit/test_gateway_runs.py`, `tests/unit/test_cli_mail_triage.py` |
| The digest: the day it covers, what makes a mailbox need the owner, how a day is laid out | `tests/unit/test_mail_digest.py` |
| The digest and the shadow record read from what the real triage wrote | `tests/db/workflows/test_mail_digest.py` |
| What `af digest` and `af mail shadow` print | `tests/unit/test_cli_digest.py` |
| The injection tests: every steering message, both agents, a model that is taken in | `tests/unit/test_mail_injection.py` |
| The evaluation: the sets, the counting, the intervals, the report | `tests/unit/test_mail_eval.py` |
