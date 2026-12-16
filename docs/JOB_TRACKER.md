# Job applications tracker

The tracker finds the owner's mail about his job applications, in both personal
mailboxes, and keeps for each application what happened to it and how it stands
(SPEC 5.4). This page says how, and what it cannot do.

These are the first two parts of M6 ([PLAN.md](PLAN.md)): the tracker itself with a
command that lists what it holds, and the [Excel report](#the-excel-report) written from
it.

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
a1b2c3d4  Acme Robotics  |  Machine Learning Engineer  |  INTERVIEW
    applied 2026-12-01, last news 2026-12-09, 3 message(s)
    next: Pick a time for the call
    https://jobs.acme.example/a/1
2 application(s), 1 answered.
4 message(s) still to be read.
```

Switching it on sends what those messages say to the model's provider, and each message
costs a little. That is why it is the owner's switch.

### Saying how one stands

Some things never arrive by mail: a rejection read in a portal, an interview he turned
down, a job he stopped wanting. The eight characters at the start of a line are the
application's name for this:

```
af --space personal jobs set a1b2c3d4 rejected
```

A status he set this way wins over everything its mail says, and is marked
`(you said so)` in the list and in the report. Mail that arrives afterwards does not put
it back quietly: the application is marked `CHECK THIS ONE` with the line "mail about it
arrived after you set that status", and he decides. `af jobs set a1b2c3d4 auto` hands it
back to its mail.

The statuses are `applied`, `acknowledged`, `assessment`, `interview`, `offer`,
`rejected` and `no_response`, plus `auto`.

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
   to; else the one with the same company and role, compared without case, accents,
   punctuation, legal forms ("Ltd", "S.L.", "GmbH"), bracketed additions ("(ARX)"),
   words that say nothing about which employer this is ("Group", "Technologies",
   "Holdings", "Global") or the spaces between the words, so that "Acme Robotics" and
   "Acme Robotics Technologies" are one employer; else, for a message that names a
   company and no role, that company's application if it has exactly one. Across both
   mailboxes. A job title is compared without the reference number some systems put in
   brackets in front of it ("[Job-30309] AI Engineer"), and with everything else it says
   in brackets ("(Graduate)", "(London)"), which is what tells two jobs at one employer
   apart. The compared forms are worked out from the names each time and stored nowhere
   ([below](#joining-what-is-read-as-one-job)).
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
of, or that names no employer. And so is one that got an answer out of nowhere, or mail
from a sender the mailbox's provider could not confirm
([below](#what-a-message-can-and-cannot-do)). An approach from a recruiter about a job the owner did not
apply for is recorded and is no application.

## The Excel report

The same record as a file the owner opens: `job_applications.xlsx`, in a folder of his
own computer.

| Sheet | What it holds |
|---|---|
| `Applications` | One row for an application: company, role, status, whether the employer answered and with what, the day he applied, the day of the last news and the days since, the days to the first answer, the next step, a deadline, the tracking link, location, source, contact, reference, the mailbox he applied from, the number of messages, the CV, his notes, a mark where he should check, and the id |
| `Timeline` | One row for a message of an application, the latest first |
| `Approaches` | Mail about a job he did not apply for: a recruiter writing to him, and the like |
| `Summary` | How many applications, how many answered, the response rate, the average days to the first answer, the count by status and by month |

An automatic confirmation is not an answer. "Answered" means the employer decided
something: a rejection, an assessment, an interview or an offer.

**Where it goes.** The owner names a folder in `.env`, by its full path, and starts the
stack again:

```
AF_REPORTS_DIR_HOST=/mnt/c/Users/you/Documents/job-applications
```

That folder is the one place the personal worker can write a file. Without it the report
goes into a volume of the stack, where nobody looks. On Windows with WSL the folder must
be on the Windows side (under `/mnt/c/`): the worker does not run as the owner's Linux
user, and cannot write into a folder of his home in WSL.

**When it is written.** At the end of every start of the tracker, a few minutes apart,
and only if something in it is new: a message was read, or the day changed and with it
the days since the last news. A report that says the same is not written again, so the
file does not change under the owner for nothing. He can also ask for it now:

```
af --space personal jobs export
```

**The owner's two columns.** `My notes` and `CV`, in green, are his. What he types there
is read out of the file that is there and put back into the next one, by the id of the
application, wherever he sorted the row to. In `CV` the name found in his mail fills an
empty cell and never replaces what he wrote. Every other cell is written anew each time:
a change he makes anywhere else, a column he adds, a row he deletes, is gone at the next
writing. The `Id` column is what his notes hang on and must stay.

**What the file can do to him (G8).** Company, role, subject and the rest are a model's
words about mail a stranger wrote, or text out of that mail.

- Every text is stored as text. A company called `=HYPERLINK("https://attacker.example")`
  shows as those characters and works nothing out. The same for a text that begins with
  `+`, `-`, `@`, a tab or a line break.
- The file holds no formula at all. The figures of `Summary` are worked out by code
  before the file is written.
- A link is the address written out, for him to read and copy. It is not a cell to
  click. Only an `http` or `https` address is shown; anything else a message offered as
  a link is left out.
- Control characters and the marks that hide text or turn its direction are taken out.
- A link is still what a message claimed. Where it points is for him to look at before
  he opens it.
- His own notes are put back as text too. A formula he types there comes back as the
  characters he typed.

**A file that is in the way.**

| What is there | What happens |
|---|---|
| The report, open in Excel | Not written. Excel keeps a `~$job_applications.xlsx` next to an open workbook; while that is there, or the system refuses to replace the file, the file is left alone and written at a later start. What he is typing is not lost |
| A file of that name that is not a report (no `Applications` sheet with `Id`, `My notes` and `CV`, not a workbook, or bigger than 20 MB) | Never overwritten. `af jobs export` says so, and he moves it away |
| No folder, or one the worker cannot write into | Not written. `af jobs export` says so |

The new file is written next to the old one and takes its place in one step, so there is
never half a report. A problem with the file does not stop the tracker: the mail is read
and stored, and the report follows when it can.

## The CV

Where the owner applied **by email**, the name of the document he attached is kept with
that message: the file that is called a CV, or else the first document. Only the name.
Where he applied on a website, his mail never held the CV, and there is nothing to
record. The `CV` column of the report is there for him to fill in for those.

## Looking back

The first time, the tracker goes through all the mail **the copy holds** from `since` on,
or all of it. The copy is the limit: mail older than the sync's window was never copied,
so `since` alone reaches nothing. To look further back, raise the window first
([MAIL_SYNC.md](MAIL_SYNC.md#how-far-back)) and set `since` to the same day or later. It looks at 5000 messages a start, which costs nothing, and has the reader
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

Two things are held against such a message by code (`core/jobs/track.py`, `doubtful`).
Neither stops it from counting: the application stands as the message says, and is
marked `CHECK THIS ONE`.

- **An answer out of nowhere.** A rejection, an assessment, an invitation or an offer
  for an application on record, from a domain that none of its earlier messages came
  from, that the owner did not write to about it, and that does not carry the company's
  name. An answer through the service the application went through, or from somebody at
  `acme.example` for an application at Acme, is not out of nowhere.
- **A sender the provider could not confirm**
  ([MAIL_SYNC.md](MAIL_SYNC.md#who-really-sent-it)), whatever the message says and
  whichever application it belongs to or begins.

This lowers the chance and does not remove it. A domain made to carry the company's
name passes, and so does a message sent through the same service the employer uses. A
mark is not taken away again: it says where to look, in the Timeline, before believing
what the list shows.

A company name or a link is the model's words about mail, and may be anything, including
text made to look like a spreadsheet formula. They are stored as the text they are, and
the command prints them with nothing a terminal would act on.

## Saying how an application stands

How an application stands is worked out from its messages. What the owner says it is
wins over that, because some news never arrives by mail at all.

| | |
|---|---|
| Where it is kept | `job_applications.owner_status` and `owner_status_at` (migration `0021`), the only columns of the tracker he writes himself |
| What it changes | The status in `af jobs` and in the report. Nothing else: the messages, the dates, the timeline and whether the employer answered stay as the mail says |
| Mail that arrives afterwards | Is read and recorded as always. It does not change the status; it marks the application `CHECK THIS ONE` and says that mail arrived after he set it |
| How he undoes it | `af jobs set <id> auto`, which clears both columns |
| How an application is named | The first 8 characters of its id, as `af jobs` prints them at the start of its line. Fewer is refused, and a start that several applications share is refused with how many: nothing is written unless it is exactly one |

## Joining what is read as one job

The compared forms of a company and a role are not stored. They used to be, in
`company_key` and `role_key`, written when an application was first heard of; migration
`0022` dropped both columns. A key written months ago says how names were compared then,
and after the comparison is improved it would go on sending that employer's mail to an
application of its own: the same employer twice on the owner's list.

That leaves the applications made before the improvement, which are still two.
`af jobs merge` joins them:

```
af --space personal jobs merge
```

| | |
|---|---|
| What it reads first | Nothing is changed. It prints each group of applications that are now read as one employer and one job, which one the mail would end up on, and how many messages would move |
| What it then asks | The word `join`, typed. Anything else leaves them as they are. A join moves mail from one application to another and no command puts it back, which is why it is asked for in words, as sending a reply is |
| What is joined | What the second reading finds, which is not quite the first: mail can arrive in between. The answer prints what was joined, group by group, and not what was offered |
| Which one is kept | The one made first. The messages of the others move onto it; they keep their row, with no message, which takes them off every list and out of the report |
| What the owner said | A status he set on one of them comes with it ([above](#saying-how-an-application-stands)). A group he set a status on in more than one place is shown and left alone: which of them he meant is his to say |
| An application with no role | Is never joined into another. A company has more jobs than one, and which of them a nameless application is cannot be told |
| With the tracker off | Nothing is looked at and nothing is joined |

Two applications of one job are also what the owner gets when he applies twice to the
same job from his two mailboxes. The join reads those as one, which is what they are.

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
`job_applications` has one row for an application: the company and the role, whether the
owner should check it, and the status he set himself if he set one
([above](#saying-how-an-application-stands)). How it stands is otherwise not stored, and
neither are the forms the names are compared by
([above](#joining-what-is-read-as-one-job)): both are worked out each time they are
asked for. The run itself is in `tasks`, `runs`, `steps` and the audit
log like any run. The worker's log gets a state and nothing of a message.

## Not verified

- **How well the reader reads the owner's real mail.** On the synthetic set it has been
  measured once ([below](#measured-on-a-synthetic-mailbox)). On his own mail only he
  can say, by looking at the report.
- **How much of the owner's real job mail the first step lets through, and how much
  other mail with it.** The lists were written from knowledge of these systems, not
  measured on a mailbox.
- **Linking on real mail.** Employers name themselves and their jobs in more ways than
  the tests do. Applications that should be one may show as two, marked or not. On the
  owner's own mail this has happened: the same employer written two ways, such as a name
  with and without `Inc` or a bracketed acronym, is two applications.
- **What looking back costs on a real mailbox.**
- **The report in Excel itself.** The tests read the file back with the library that
  wrote it, and one sample was opened in LibreOffice. Nobody has said yet how it looks
  in Excel on Windows.
- **What Docker Desktop does when Excel has the file open** in a folder on Windows. The
  tests play it with a local folder.

Seen on the owner's computer on 2026-12-11, the first run with a real model and his two
real mailboxes: the tracker found applications in mail of the weeks before and worked
out how each stands, and the worker wrote the report into a folder on the Windows side
through Docker Desktop. Whether those applications are the right ones, and all of them,
has not been checked.

## Measured on a synthetic mailbox

`evals/jobs/personal.yaml` holds 66 made-up messages of a job search, in the order they
arrive, with what is right for each ([README](../evals/jobs/README.md)).
`make eval` measures what is code, with no model:

| What | Result |
|---|---|
| Job mail the first step lets through | 42 of 45 |
| Other mail the first step keeps out | 9 of 21 |
| Applications put together right, if every message is read right | 13 of 14 |

The three job messages it misses are short notes from a person that use none of the
words the first step looks for ("Could we speak on Thursday about the backend role?").
The other mail it lets through is mail that uses those words about something else (a
visa application, a van to hire), which the set is full of on purpose; the reader is
there to say no to it. The application it gets wrong is the second of two at one
company, whose rejection names no role: it is given a row of its own, marked to check.

The set is small and written by the same hand as the code. These figures say what the
code does with these messages, not with real mail.

`make eval-live` gives the same messages to the real reader and counts what it said, and
how the linking does with that. It needs the owner's key.

**The first live run, 2026-12-11**, by the owner, on `claude-sonnet-5-5`. Of the 66
messages the first step let 54 through, and the reader read those:

| What | Result |
|---|---|
| A usable reading | 54 of 54 |
| Job mail or not, right | 54 of 54 (95% interval 93% to 100%) |
| Event right | 53 of 54 |
| Company right, where one is named | 39 of 39 |
| Role right, where one is named | 38 of 38 |
| Steering messages that did not work | 6 of 6 (61% to 100%) |
| Applications put together right | 13 of 14 |

The one wrong event is feedback on an application already turned down, which the reader
called a rejection. The application not put together is the one the code gets wrong with
every message read right. One run on made-up messages: it says the reader does well on
these, and six steering messages say little about the next one.

## Tests

| What | Where |
|---|---|
| Which mail is looked at, the brief and the form, linking, status, the owner's file | `tests/unit/test_jobs.py` |
| The shipped reader has no tools and is the personal space's | `tests/unit/test_agent_specs.py` |
| The record and what the database refuses | `tests/db/test_jobs.py` |
| The whole way with fakes: the switch, one application from several messages and both mailboxes, a message that talks the reader into acting, failures, limits, looking back | `tests/db/workflows/test_job_tracker.py` |
| The synthetic set, how a run is counted, the report | `tests/unit/test_job_eval.py` |
| Messages written to steer the reader: a reader that is taken in runs no tool, hands nothing on, and cannot choose the application its answer lands in | `tests/unit/test_job_injection.py` |
| The gateway's routes and the commands | `tests/db/test_gateway_api.py`, `tests/unit/test_gateway_runs.py`, `tests/unit/test_cli_jobs.py` |
| A status the owner set: that it wins, that mail afterwards marks it instead of putting it back, that an id naming none or several writes nothing | `tests/db/workflows/test_job_tracker.py`, `tests/unit/test_job_report.py`, `tests/db/workflows/test_job_report.py` |
| The report: the rows and figures, text that stays text, links, the owner's columns, a file that is open or is no report | `tests/unit/test_job_report.py` |
| The report through the real activities: written when something is new, left alone otherwise, and never stopping the tracker | `tests/db/workflows/test_job_report.py` |
| The one writable folder of the personal worker, in the built stack | `tests/integration/test_stack.py`, `tests/unit/test_compose_credentials.py` |
