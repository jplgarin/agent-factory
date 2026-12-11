# Job applications tracker

The tracker finds the owner's mail about his job applications, in both personal
mailboxes, and keeps for each application what happened to it and how it stands
(SPEC 5.4). This page says how, and what it cannot do.

This is the first part of M6 ([PLAN.md](PLAN.md)): the tracker itself and a command that
lists what it holds. The Excel report built from it is the next part.

It is the personal space's. The Synaption mailbox is not looked at: job hunting is not
the company's mail, and the two spaces share nothing.

## What the owner does

Nothing is tracked until the owner says so. A file `job_tracker.yaml` next to
`mailboxes.yaml`, in the personal space's folder of the private configuration, switches it
on:

```yaml
enabled: true
since: 2025-12-01          # optional: mail older than this is not looked at
no_response_days: 21       # optional: silence for this long counts as no response
extra_domains: []          # optional: more applicant tracking systems
extra_keywords: []         # optional: more words that mark job mail
```

The file is read each time, so it counts within a few minutes and needs no restart. The
reader needs its prompt, `prompts/job_reader.md`, copied from
`config.example/spaces/personal/prompts/`, and the worker needs the model's key.

```
af --space personal jobs
```

```
Acme Robotics  |  Machine Learning Engineer  |  INTERVIEW
    applied 2026-12-01, last news 2026-12-09, 3 message(s)
    next: Pick a time for the call
    https://jobs.acme.example/a/1
2 application(s), 1 answered.
4 message(s) still to be read.
```

Switching it on sends what those messages say to the model's provider, and each message
costs a little. That is why it is the owner's switch.

## How it works

Every five minutes, for each personal mailbox, after the sync:

1. **Which mail is looked at** is decided by code, from what the stored copy holds of a
   message: who it is from or to, what it is called, and its first words
   (`core/jobs/detect.py`). Mail from an applicant tracking system (Workday, Greenhouse,
   Lever, Ashby and others), mail the owner sent to a careers address, and mail with one
   of a list of words in English and Spanish. Lists of job adverts are left out. This
   step sends nothing anywhere. It lets through more than it should, on purpose, and a
   message it does not let through is never read.
2. **The job reader**, an agent without tools, is given one such message in a fence, and
   answers a form: is this about an application of the owner's, what kind of message is
   it, and the facts it states (company, role, location, the site it goes through, a
   contact, the link for following the application, the next step, a deadline). It is
   told to leave empty what the message does not say.
3. **Which application the message belongs to** is decided by code
   (`core/jobs/track.py`): the application another message of the same thread belongs
   to; else the one with the same company and role, compared without case, accents or
   "Ltd"; else, for a message that names a company and no role, that company's
   application if it has exactly one. Across both mailboxes.
4. **How the application stands** is worked out by code from its messages, each time it
   is shown, and is stored nowhere: applied, application confirmed, assessment,
   interview, offer, rejected, or no response.

| Status | When |
|---|---|
| applied | The owner's own message, and nothing since |
| application confirmed | The employer's system said it arrived |
| assessment, interview, offer | The furthest of these that happened |
| rejected | The employer's latest answer is a rejection |
| no response | No answer, and nothing at all for 21 days |

"Answered" means a rejection, an assessment, an invitation or an offer. An automatic
confirmation is not an answer.

**Nothing is guessed.** A message that could belong to several applications gets one of
its own, marked `CHECK THIS ONE`. So is an application whose reading the model was unsure
of, or that names no employer. An approach from a recruiter about a job the owner did not
apply for is recorded and is no application.

## The CV

Where the owner applied **by email**, the name of the document he attached is kept with
that message: the file that is called a CV, or else the first document. Only the name.
Where he applied on a website, his mail never held the CV, and there is nothing to
record.

## Looking back

The first time, the tracker goes through all the mail the copy holds from `since` on, or
all of it. It looks at 5000 messages a start, which costs nothing, and has the reader
read 10 a start and at most 300 a day for one mailbox, the oldest first. `af jobs` says
how many still wait. A message costs at most 0.10 USD by the reader's budget and in
practice about a cent.

This is simpler than the plan had it (a cost estimate that waits for approval, and the
provider's batch interface). The daily limit bounds the cost instead.

## What a message can and cannot do

Mail about jobs is written by other people, and a model reads it. As with the email
agents ([MAIL_TRIAGE.md](MAIL_TRIAGE.md#what-a-message-can-and-cannot-do)), what is
relied on is that the reader has nothing to act with:

- It holds no tool and delegates to nobody. The test of the shipped specs fails if that
  changes.
- It does not choose the message, and its answer has no field that names a message or an
  application. Code decides where a reading goes.
- Its run is tainted from the first step.

So the most a message can do is get a wrong reading **for itself**: one row that says
"offer from Acme" when there is none. It cannot change another application's messages. It
can, by naming the same company and role as a real application, attach itself to that
one, and so change how that one stands until the owner notices: a forged "rejection" that
names the right employer and job would show the application as rejected. The Timeline of
the report lists every message an application is made of, which is how he would see it.

A company name or a link is the model's words about mail, and may be anything, including
text made to look like a spreadsheet formula. They are stored as the text they are, and
the command prints them with nothing a terminal would act on.

## When it does not work

| What happened | What is stored | What happens next |
|---|---|---|
| The answer fits no form, the model refused, or the run spent its budget | `failed`, with the reason | Tried again after 30 minutes, three times in all |
| The model could not be reached, the key or the prompt is missing, the agent is paused | `failed`, with the reason | Tried again after 30 minutes, as often as it takes |
| The run never came back | stays `asked` | Claimed again after 30 minutes. An answer for the old attempt is not stored |
| The message cannot be read from the provider now | nothing | Waits for the next start |
| The message has left the mailbox | stays `waiting` | Not asked about any more |

## What is stored

`job_scan` is how far the tracker has looked through each mailbox. `job_mail` has one row
for a message that may be about an application: the state, the tries, the task of the
latest run, what the reader said, and the application ([DATABASE.md](DATABASE.md)).
`job_applications` has one row for an application: the company and the role, and whether
the owner should check it. The run itself is in `tasks`, `runs`, `steps` and the audit
log like any run. The worker's log gets a state and nothing of a message.

## Not verified

- **How well the reader reads.** No real model has been asked. The tests script the
  model's answers. An evaluation on synthetic messages is a later part of M6.
- **How much of the owner's real job mail the first step lets through, and how much
  other mail with it.** The lists were written from knowledge of these systems, not
  measured on a mailbox.
- **Linking on real mail.** Employers name themselves and their jobs in more ways than
  the tests do. Applications that should be one may show as two, marked or not.
- **What looking back costs on a real mailbox.**

## Tests

| What | Where |
|---|---|
| Which mail is looked at, the brief and the form, linking, status, the owner's file | `tests/unit/test_jobs.py` |
| The shipped reader has no tools and is the personal space's | `tests/unit/test_agent_specs.py` |
| The record and what the database refuses | `tests/db/test_jobs.py` |
| The whole way with fakes: the switch, one application from several messages and both mailboxes, a message that talks the reader into acting, failures, limits, looking back | `tests/db/workflows/test_job_tracker.py` |
| The gateway's route and the command | `tests/db/test_gateway_api.py`, `tests/unit/test_gateway_runs.py`, `tests/unit/test_cli_jobs.py` |
