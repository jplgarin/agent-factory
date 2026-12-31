# Gateway: the owner's way in

How you hand a task to an agent, see what it did, decide approvals and pause agents (SPEC 4.6,
4.7 and 7, PLAN G10, ADR 0007, M4b in the plan). [ORCHESTRATION.md](ORCHESTRATION.md) describes
how a task is carried out once it is in.

| Part | Where |
| --- | --- |
| Who is calling | `apps/gateway/auth.py` |
| The routes | `apps/gateway/api.py` |
| Starting runs and signalling them in Temporal | `apps/gateway/runs.py` |
| What the gateway reads and writes in Postgres | `db/gateway.py`, `db/pauses.py` |
| The command line | `apps/cli/`, installed as `af` |

## Who is calling

The gateway is reachable only over the private network (ADR 0007). That is not authorization.
Every request except the two health routes must carry the bearer token of a space:

```
Authorization: Bearer <token of the space>
```

- There is one token per space and no token for both. A request acts in the space of its
  token and in no other. Nothing in a request's path or body can name a space.
- Something of the other space is answered exactly like something that does not exist: `404`.
- A request without a token, or with one that is not a space's token, gets `401` and nothing
  else, whatever it asked for. The token is asked for once, for every route of the API, and
  a test fails if the gateway serves a route that is neither behind it nor a health route.
- The gateway keeps only SHA-256 digests of the tokens and compares digests in constant time,
  against every space, so the answer takes as long whichever space the token belongs to.
- It refuses to start with a token shorter than 32 characters, with the same token for two
  spaces, or without a token for every space.

`make env` writes a random token per space into `.env` as `AF_GATEWAY_TOKEN_PERSONAL` and
`AF_GATEWAY_TOKEN_SYNAPTION`. Only the gateway container receives them. The interactive API
pages (`/docs`, `/openapi.json`) are turned off.

For each space the gateway holds that space's gateway database role
([DATABASE.md](DATABASE.md#roles)) and a Temporal client bound to that space's namespace. It
knows which agents exist. It reads no private configuration, holds no model key and does not
know what an agent may touch.

## Routes

| Route | What it does |
| --- | --- |
| `POST /tasks` | Hand a task to an agent of the space. Answers `202` with the task's ID. |
| `GET /tasks/{task_id}` | The task, its status and its latest run with the result. |
| `GET /runs/{run_id}/timeline` | Everything on record about a run, oldest first. |
| `GET /approvals` | What waits for you. `?all=true` also lists what was decided or expired. |
| `POST /approvals/{approval_id}` | Approve or reject: `{"approved": true}` or `false`. |
| `POST /agents/{agent_id}/pause`, `.../resume` | Pause or resume one agent. |
| `POST /pause`, `POST /resume` | Pause or resume every agent of the space. |
| `GET /pauses` | What is paused now. |
| `POST /oauth/google/start`, `POST /oauth/google/complete` | Authorise a Google mailbox of the space ([MAILBOXES.md](MAILBOXES.md#authorising-a-google-mailbox)). |
| `GET /mailboxes` | How each mailbox of the space is doing ([MAIL_SYNC.md](MAIL_SYNC.md#what-the-owner-sees)). |
| `POST /mailboxes/{mailbox_id}/check` | Have the space's worker log in to an iCloud mailbox's server once ([MAILBOXES.md](MAILBOXES.md#giving-an-icloud-mailbox-its-password)). |
| `GET /mail/triage` | What the email agent said about the space's latest messages, at most `limit` of them, 30 unless said and 100 at most ([MAIL_TRIAGE.md](MAIL_TRIAGE.md)). The gateway holds no mail: it asks the space's worker. `503` if the worker does not answer. |
| `GET /jobs` | The job applications the personal space's worker has on record, each with how it stands today, and how many messages wait to be read ([JOB_TRACKER.md](JOB_TRACKER.md)). `404` in a space that has no job tracker. |
| `POST /jobs/status` | Write the status the owner gives one job application, which wins over what its mail says, or clear it ([JOB_TRACKER.md](JOB_TRACKER.md#saying-how-an-application-stands)). The application is named by the first 8 characters of its id or more; the answer says whether exactly one begins with that (`ok`, `not_found`, `ambiguous`), and which one it was. `404` in a space that has no job tracker. |
| `POST /jobs/merge` | Join the job applications that are now read as one employer and one job ([JOB_TRACKER.md](JOB_TRACKER.md#joining-what-is-read-as-one-job)). Without `apply=true` nothing is changed and the answer says what would be joined: each group, which application the messages would end up on, and how many would move. A group the owner set a status on in more than one place is shown as `left_alone` and never joined. `af jobs merge` reads this first, asks the owner for the word, and only then sends `apply=true`; `--json` never does. `404` in a space that has no job tracker. |
| `GET /brain` | What the owner told the agents of the token's space to keep in mind: every entry that stands, in his own words, under the number he calls it by, and whether the space has a brain at all ([BRAIN.md](BRAIN.md)). The gateway holds none of it and no key. It asks the space's worker. |
| `POST /brain` | Give the brain one line: `{"kind": "about" or "preference", "areas": [...], "text": "...", "why": "..."}`. The gateway writes the owner's order with its own database role and then asks the worker, which keeps nothing without that order ([BRAIN.md](BRAIN.md#the-path-of-one-line)). The answer says whether it was kept and, if not, each rule it broke. |
| `POST /brain/forget` | Take one entry back: `{"entry_id": "..."}`, the id that `GET /brain` gave. Under an order of its own, like keeping. |
| `POST /brief` | Say the owner's brief of the last whole day through the channel his space switched on, which is what the morning schedule does ([MESSAGING.md](MESSAGING.md)). With `dry_run=true` the brief is built and given back and nothing is recorded or carried. The answer says how it ended, and nothing here can say a second brief for a day. |
| `GET /brief` | What the channel to the owner has done in this space, the latest first: the day each message was about, how the attempt ended, and the message as it was built. It is what shadow mode is read with. |
| `GET /facts` | The facts told to the space's owner, the latest first, at most `limit` (10 by default, 30 at most): the claim, each sentence with the sites that state it or why it was left out, the pages found with their words, and the claims that were proposed and dropped, with why, the sites found and their words. It is what their shadow mode is read with ([FACTS.md](FACTS.md)). |
| `POST /facts` | Make one more fact now. It is started and not waited for (`202`), one at a time (`409` while one is being made, or where facts are switched off), and it goes the way every fact goes: looked up, checked, and carried only where neither shadow mode is on. |
| `GET /news` | The news told to the space's owner, the latest first, at most `limit` (3 by default, 10 at most): each story with the outlets that report it and every item grouped into it, and how each feed answered ([NEWS.md](NEWS.md)). |
| `POST /news` | Tell the news now. It is started and not waited for (`202`), one at a time (`409` while one is being told, or where the news is switched off), and carried only where neither shadow mode is on. |
| `GET /news/feeds` | How each feed of the owner's `news.yaml` answers now: read or the fixed word for why not, how many of its items are new, and when its newest was published. Nothing is told and nothing is written down. |
| `GET /markets` | How the markets closed as it was told to the space's owner, the latest first, at most `limit` (1 by default, 10 at most): each figure with its day, its source and its check, what was left out and why, and how each source answered ([MARKETS.md](MARKETS.md)). |
| `POST /markets` | Tell it now, twice a day at most. It is started and not waited for (`202`), one at a time (`409` while one is being told, or where the markets are switched off), and carried only where neither shadow mode is on. |
| `GET /spend` | What the token's space's agents cost, read back from the steps every model call already wrote ([SPEND.md](SPEND.md)): the daily totals over `days` (14 by default, 62 at most), the monthly totals over `months` (6 by default, 24 at most), and the breakdown by agent for today and for this month. It describes what was spent and not what a budget allowed, and it counts only what agents spent inside a run: the live smoke test and the evaluations write no step. The groupings of one answer are read in one snapshot. It is what this system recorded, not the provider's invoice. |
| `POST /jobs/export` | Have the personal space's worker write the Excel report of the job applications into the owner's folder now ([JOB_TRACKER.md](JOB_TRACKER.md#the-excel-report)). The answer is how that went (`written`, `unchanged`, `off`, `no_folder`, `in_use`, `unreadable`) and the number of applications, and nothing of the report. `404` in a space that has no job tracker. |
| `GET /status` | How the token's space has been doing in the last `hours` (24 by default, 720 at most), in numbers: runs by how they ended, why the ones that did not end well ended, what is under way, approvals that wait, model and tool calls and their cost. A reason is one of the code's own words; one that is not is counted as `other` and not shown. Nothing in the answer comes out of a message. |
| `GET /audit/verify` | Recompute the whole audit log of the token's space and say whether it is intact, how many entries it has and where it ends ([AUDIT.md](AUDIT.md)). It reads the log and changes nothing. |
| `GET /mail/digest` | One day of the space's mail, from seven to seven in London: what waits for a reply, what is urgent, what the agent was unsure of, what was filed, which mailbox needs the owner. The last whole day, or with `?now=true` the day that is still going. `503` if the worker does not answer or cannot read its mailboxes. |
| `GET /mail/shadow` | What was recorded in shadow mode and not done: for each message the changes and the text of a drafted reply, at most `limit`, 30 unless said and 100 at most. |
| `GET /mail/drafts` | The drafts the space's mailboxes were given ([MAIL_SENDING.md](MAIL_SENDING.md)). |
| `GET /mail/drafts/{draft_id}` | One draft as its recipient would get it, and the seal a send is asked for under. |
| `POST /mail/drafts/{draft_id}/send` | Send that draft: `{"seal": "..."}`. |
| `GET /healthz`, `GET /readyz` | Open, for the container's health check. |

A body with a field the route does not know is refused with `422`.

## Tasks

```json
{
  "agent_id": "orchestrator_personal.personal",
  "brief": {"objective": "Summarise this week's open applications."},
  "budget": {"max_steps": 10, "max_tokens": 50000, "max_cost_usd": "0.50", "timeout_s": 300},
  "task_id": "optional, a UUID you choose"
}
```

1. The gateway checks that the agent is one of the token's space and is not paused.
2. It stores the task as pending, with a `task_created` event in the audit log, using its own
   database role.
3. It starts the task's workflow in the space's Temporal namespace. The workflow's ID is the
   task's ID, and an ID is never run a second time.

The budget is optional. Whatever is asked for, a task never gets more than its agent's own
budget. The brief is the typed brief of ORCHESTRATION.md and carries no permissions.

Sending a task is safe to repeat when you choose the `task_id`. The same request again stores
nothing new and starts nothing new. If the task was stored and Temporal could not be reached,
the answer is `503` with the task's ID, and the same request again starts it. The same ID for
another agent is refused with `409`.

| Answer | Meaning |
| --- | --- |
| `202` | Stored and started. |
| `404` | No such agent in this space. |
| `409` | The agent or its space is paused, or the task ID belongs to another task. |
| `503` | Stored and not started. Send it again with the task ID from the answer. |

## Approvals

`GET /approvals` shows each waiting approval with exactly what the agent asked to do: the
agent, the tool and the arguments. `POST /approvals/{id}` decides it:

1. The decision is recorded with `approval_decide`, the function only the gateway's roles may
   call ([DATABASE.md](DATABASE.md#approvals)). Who decided is appended to the audit log in the
   same transaction.
2. The waiting run is told by a signal.

The answer says whether a run was there to hear it (`delivered`). Deciding the same way again
is harmless: nothing more is recorded, and the run is told again. That is how a signal that
was lost is repaired, and why a `503` after the decision was recorded only asks you to send it
again. Deciding the other way, or deciding an approval past its 24 hours, is refused with
`409`.

The run acts on the signal, and the tool activity then checks the approval row before
anything runs. So neither half is enough alone: a signal without the row runs nothing, and the
row can be written by the gateway's roles only.

## Timeline

`GET /runs/{run_id}/timeline` returns the run, its audit events in the order they were
written, and its steps (SPEC 4.7). The events are the ones the run recorded, plus the creation
of its task. Steps hold names, sizes, hashes, tokens, cost and latency, and no content.

A delegated task is its own run with its own timeline. The `delegation` events of the run
that delegated name the child task, and `GET /tasks/{child task id}` gives its run.

## Pausing: the kill switch

Pausing an agent, or every agent of a space, has three effects:

- **Nothing new begins.** The gateway refuses a task for a paused agent, and a worker refuses
  to begin a run for one, also a delegated one. The run that delegated is told and goes on.
- **A run under way ends at its next step.** Each time a run's step is recorded, the worker
  reports whether the agent is paused. If it is, the command of that step is not carried out
  and the run ends as `escalated` with the reason `paused`.
- **A tool call already on its way does not run.** The tool activity checks the pause itself,
  like it checks the policy. A call that waited for a worker to come back is refused there.

A pause is one row appended to `agent_pauses`. Only the gateway's roles may add rows, so an
agent cannot resume itself. Every pause and resume is in the audit log with who did it.

What a pause does not do:

- It does not interrupt a call in flight. A model call or tool call that has started finishes,
  and the run ends before its next command. To stop a call in flight, stop the space's worker
  container.
- It does not end a run that is waiting for an approval. That run does nothing while it
  waits. It ends as soon as the approval is decided or expires, and the approved call does not
  run.
- A resume does not bring ended runs back. A task that ended as paused is sent again as a
  new task.
- There is no single call for both spaces, because there is no token for both. Pausing
  everything is `POST /pause` once per space.

## The command line

`af` is a thin client: every command is one request to the gateway with the token of the
space you name. It can do nothing the gateway would not let that token do.

```sh
export AF_GATEWAY_URL=https://<machine>.<tailnet>.ts.net   # default http://127.0.0.1:8000
export AF_GATEWAY_TOKEN_PERSONAL=...                        # from .env on the server
export AF_GATEWAY_TOKEN_SYNAPTION=...

af --space personal tasks submit orchestrator_personal "Summarise this week's open applications."
af --space personal tasks show <task id>
af --space personal runs timeline <run id>
af --space personal approvals list
af --space personal approvals approve <approval id>
af --space personal approvals reject <approval id>
af --space personal pause orchestrator_personal
af --space personal pause          # every agent of the space
af --space personal resume
af --space personal pauses
af --space personal status           # the last 24 hours in numbers; --hours 72 for more
af --space personal mailbox auth personal_gmail
af --space personal mailbox check personal_icloud
af --space personal mailboxes
af --space personal mail drafts
af --space personal mail send <draft id>
af --space personal brain
af --space personal brain add preference "Firmo siempre como Alex" --area mail_writing
af --space personal brain forget <number>
```

Every command is one request, except the ones that ask you something first. `mailbox auth` opens Google's consent page in your
browser and waits on your machine for the answer, so it needs a browser on the machine it
runs on. `mail send` asks for one draft, shows it, and asks for the send only after you
typed `send` ([MAIL_SENDING.md](MAIL_SENDING.md)). `brain forget` asks for your brain, shows
the entry that has that number, and asks for it to be taken back only after you typed
`forget` ([BRAIN.md](BRAIN.md#taking-one-back)). `jobs merge` shows what it would join and
asks for the word `join`. `mailbox check` waits up to 90 seconds, because the worker logs in to a mail server,
and exits with 1 unless the server took the password and a folder of sent mail was found.

`AF_SPACE` sets the default space. `--json` prints the gateway's answer as it is. An agent
name without a space is completed with the space: `orchestrator_personal` means
`orchestrator_personal.personal`. A refusal by the gateway is printed with its status code and
the command exits with 1. A missing space or token exits with 2 before anything is sent.

## Mailboxes

`GET /mailboxes` answers with one entry per mailbox of the token's space: whether it is
authorised, whether Google refuses its stored token, how many messages are kept, and when and
how its last sync ended. The gateway has no grant on the mail tables and reads no
configuration, so it asks the space's worker through a short workflow, as it does for an
authorisation. If the worker does not answer within 20 seconds, the answer is `503`. If the
worker cannot read its mailboxes file, the answer is `503` with the outcome `not_configured`.

`POST /mailboxes/{mailbox_id}/check` has the worker log in to an iCloud mailbox's server once
and passes its answer on: the outcome, what the server says it can do, how the folder of
sent mail was found, and whether the sync follows the server's record of changes. The password is the worker's, and the gateway never sees it. A server
that refuses the password is an answer, with status `200` and the outcome
`credential_refused`. Only a mailbox the space does not have is `404`, and a worker that does
not answer within 70 seconds is `503`. Temporal makes one attempt, because every attempt is
a login.

## Drafts and sending

The three routes under `/mail/drafts` are the owner's way to send a draft an agent wrote
([MAIL_SENDING.md](MAIL_SENDING.md)). The gateway holds no mail. It asks the space's
worker through a short workflow each time.

- `GET /mail/drafts` lists the drafts of the space's mailboxes. `503` if the worker does
  not answer, or cannot read its mailboxes file.
- `GET /mail/drafts/{draft_id}` shows one. `draft_id` is a draft's ID or at least its
  first 8 characters. `404` if no draft begins so, `409` if several do. A draft that can
  no longer be shown is an answer, with status `200` and an outcome that says why.
- `POST /mail/drafts/{draft_id}/send` takes the whole ID, and a body with the seal the
  draft was shown under and nothing else. A body that names a recipient or a text is
  refused with `422`. Who asked is the gateway's to say: the owner, as whoever holds the
  space's token. Every way a send can end is an answer with status `200`, such as
  `not_sent` or `already_sent`. Only a draft there is none of is `404`.
- A worker that does not answer a send within 70 seconds is `503`. It may have sent the
  draft all the same. Asking again tells which: a draft is never sent twice. Temporal
  makes one attempt.

These answers carry mail: the recipient, the subject and the text of a draft. They go to
the holder of the space's token, over the private network, and the gateway does not log
them.

## Limits

- **Request bodies are not capped by the gateway.** The private network and Caddy are in
  front of it. A size limit at Caddy is recorded for M7.
- **The gateway does not page its lists.** `GET /approvals` returns at most 200 approvals,
  newest first.
- **No rate limit on wrong tokens.** A token from `make env` has 192 bits of randomness, and
  the gateway is not reachable from outside the private network.

## Tests

| What | Where |
| --- | --- |
| Tokens: one space each, constant-time comparison, refusals at start-up | `tests/unit/test_gateway_auth.py` |
| The Temporal adapter | `tests/unit/test_gateway_runs.py` |
| The command line | `tests/unit/test_cli.py` |
| Every route against the real database: missing, wrong and other-space tokens, tasks, approvals, timeline, pauses | `tests/db/test_gateway_api.py` |
| The whole path on a Temporal server: task in, approval decided through the API, timeline out, pause | `tests/db/workflows/test_gateway_workflow.py` |
| Pausing in running workflows | `tests/db/workflows/test_pause_workflow.py` |
| The stack: a task through the real gateway and workers, the mailboxes of each space, and the installed `af` | `tests/integration/test_stack.py` |
