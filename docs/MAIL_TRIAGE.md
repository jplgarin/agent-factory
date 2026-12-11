# Mail triage

The email agent reads each new message of a mailbox and says what it is: a category, a
priority, whether its sender expects a reply, a short summary, and how sure it is
(SPEC 5.2). This page says how that is done and what it cannot do.

These are the first two parts of M5b ([PLAN.md](PLAN.md)): the agent **sorts**, and code
then **applies the space's rules** to what was sorted: a label, and for mail nobody waits
for an answer to, marking as read or taking out of the inbox. In shadow mode, which every
mailbox is in until its owner says otherwise, those changes are recorded and none is made.
Drafting replies and the daily digest are the parts to come.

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

The agent needs its prompt in the space's folder of the private configuration:
`prompts/email.md`. The example is in `config.example/spaces/<space>/prompts/email.md`.
Without it every message is listed as `NOT SORTED (config_error)` and is tried again once
the file is there. The worker also needs the model's API key, as for any agent.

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
   The message is noted as claimed, under the ID of the task.
3. The email agent runs once for that brief, as an ordinary run: the same budget checks,
   audit events and pause switch as any other. It is marked as having read untrusted
   text from its first step.
4. The agent answers in a fixed form. Code reads the answer and stores it for the message
   the run was started for.

The categories are the space's own (SPEC 5.2). Personal: `important`, `finance`,
`bookings_travel`, `personal`, `newsletters`, `promotions`, `notifications`, `other`.
Synaption: `important`, `investors_grants`, `partners_clinical`, `recruiters`,
`admin_legal`, `vendors`, `newsletters`, `other`.

A verdict is `sorted` when the agent's confidence is 0.6 or more and the category is one
of the space's. Otherwise it is kept as `review`, with the reason, for the owner to look
at. Rules are applied only to `sorted` verdicts.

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
Mail sorted as `important` is never marked as read or taken out of the inbox: a rules
file that says so is refused. No rule deletes, forwards or sends. All three changes can
be undone by the owner.

The rules a space has unless it says otherwise:

| Space | Out of the inbox, up to priority 2 | Marked as read |
|---|---|---|
| personal | `newsletters`, `promotions` | `notifications` |
| synaption | `newsletters` | none |

A space states its own in `mail_rules.yaml`, next to `mailboxes.yaml` in the private
configuration. The file is optional and is read each time:

```yaml
archive: [newsletters, promotions]
archive_up_to_priority: 2
mark_read: [notifications]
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

## What a message can and cannot do

Mail is written by other people, and some of it is written to be read by a model. The
fence and the prompt lower the chance that the model follows it. They do not remove it,
and nothing here relies on them.

What is relied on is that **the agent has nothing to act with**:

- It holds no tool. Its spec lists none, and the test of the shipped specs fails if one is
  added. The only thing it can call is the runtime's own way to stop and give up.
- It delegates to nobody, and no other agent can hand it work.
- It does not choose the message. Code hands it one, and code stores the answer for that
  one. The answer has no field that names a message, a mailbox or an action.
- It decides nothing about memory either: its run is tainted, so what the run leaves in
  memory is stored as untrusted and is not shown to a run that is not tainted itself.

So the most a message can do is get a wrong verdict **for itself**, and with it the
changes the rules make for that verdict: a spam message that talks its way to
`important, priority 5` stays in the inbox with a label, and a message that talks its way
to `newsletters, priority 1` leaves the inbox with one. That is the same harm as a model
that is simply wrong. It is why the rules keep to changes that can be undone, and why
sending stays the owner's own command ([MAIL_SENDING.md](MAIL_SENDING.md)).

This decides the question [MAIL_TOOLS.md](MAIL_TOOLS.md#what-a-message-could-talk-an-agent-into)
left open: a triage's verdict is applied by code to the one message the agent was given,
and the agent that reads mail is not given the tools that change it.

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
the latest run, the verdict, the reason, and what the rules did with it
([DATABASE.md](DATABASE.md)). The summary is the
model's words about text someone else wrote. It is shown to the owner. It is never put
into a prompt as an instruction.

The run itself is in `tasks`, `runs`, `steps` and the audit log like any run. The model
request, with the text of the message in it, is in the space's own Temporal namespace, as
the result of a `mail.get_message` call already is.

The worker's log gets the mailbox, the task, the state and the fixed reason. It gets
nothing of a message and not the summary.

## Not verified

- **How well the model sorts.** No real model has been asked. The tests script the model's
  answers. Measuring it is the last part of M5b: 40 synthetic messages per space, with
  counts and intervals.
- **The example prompts.** They are a starting point and have not been tried on a model.
- **What it costs on a real mailbox.** The bounds above are limits, not measurements.
- **How Apple takes a login every five minutes for the triage** next to the sync's own.
  One connection is used for a batch, and none when nothing waits.
- **The rules on a real mailbox outside shadow mode.** They were run against the fakes of
  Gmail and of an IMAP server. The changes themselves are the mail tools', which have not
  changed a real mailbox yet either.
- **Each change to an iCloud message outside shadow mode is a login of its own**: up to
  three for one message. Keeping one connection for them is not built.

## Tests

| What | Where |
|---|---|
| The categories, the brief and the fence, what a verdict is taken for, how a run's end is judged | `tests/unit/test_mail_triage.py` |
| The shipped agent has no tools and nobody to delegate to | `tests/unit/test_agent_specs.py` |
| The rules: what they plan for a verdict, a space's own file and its mistakes | `tests/unit/test_mail_rules.py` |
| The record: claiming, answering, trying again, acting once, what the database refuses | `tests/db/test_mail_triage.py` |
| The whole way with fakes: the switch, the fence, a message that talks the model into acting, failures, limits, iCloud over one connection, the schedules; the rules in shadow mode and outside it, for Gmail and iCloud | `tests/db/workflows/test_mail_triage.py` |
| The gateway's route and the command | `tests/db/test_gateway_api.py`, `tests/unit/test_gateway_runs.py`, `tests/unit/test_cli_mail_triage.py` |
