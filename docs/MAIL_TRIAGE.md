# Mail triage

The email agent reads each new message of a mailbox and says what it is: a category, a
priority, whether its sender expects a reply, a short summary, and how sure it is
(SPEC 5.2). This page says how that is done and what it cannot do.

It is the first part of M5b ([PLAN.md](PLAN.md)). What is built here only **sorts and
records**. Nothing is labelled, archived, marked as read or drafted yet: those are the
next parts, and they will read the verdicts this part stores.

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
`af mailboxes` then shows the mailbox with `sorting on`. Sorting changes nothing in the
mailbox, so it works the same in shadow mode.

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
at. The parts to come act only on `sorted` verdicts.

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

So the most a message can do is get a wrong verdict **for itself**: a spam message that
talks its way to `important, priority 5`. That is the same harm as a model that is simply
wrong, and it is why the next parts keep to changes that can be undone, and why sending
stays the owner's own command ([MAIL_SENDING.md](MAIL_SENDING.md)).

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
the latest run, the verdict and the reason ([DATABASE.md](DATABASE.md)). The summary is the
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

## Tests

| What | Where |
|---|---|
| The categories, the brief and the fence, what a verdict is taken for, how a run's end is judged | `tests/unit/test_mail_triage.py` |
| The shipped agent has no tools and nobody to delegate to | `tests/unit/test_agent_specs.py` |
| The record: claiming, answering, trying again, what the database refuses | `tests/db/test_mail_triage.py` |
| The whole way with fakes: the switch, the fence, a message that talks the model into acting, failures, limits, iCloud over one connection, the schedules | `tests/db/workflows/test_mail_triage.py` |
| The gateway's route and the command | `tests/db/test_gateway_api.py`, `tests/unit/test_gateway_runs.py`, `tests/unit/test_cli_mail_triage.py` |
