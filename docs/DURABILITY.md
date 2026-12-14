# Durability

What happens to a run when the process doing its work dies, and what happens to a run
whose workflow is ended from outside. Both are tested against a real Temporal server and
a real database.

## A worker that dies in the middle of a tool call

A run is a Temporal workflow. Its steps are kept by Temporal, so a worker that dies
loses nothing that was already done: another worker picks the run up where it was. The
one place where that is not enough is a tool call, because a tool acts on the world and
Temporal cannot know whether it had acted when the worker died. The journal
(`tool_effects`) settles it:

| The worker died | Tool may be repeated (`idempotent`) | Tool must not be repeated |
|---|---|---|
| After the tool's answer was recorded | The stored answer is returned. The tool is not run again. | The same. |
| After the tool acted, before anything was recorded | The tool is run again and its answer is the run's. | The tool is **not** run again. The model is told `outcome_unknown` and the run goes on. |

In every case the run ends once, with one step, one journal entry and one audit event
for the call, and the audit log is still an unbroken chain.

The second row's right-hand cell is the cautious one, on purpose: nobody can know
whether the tool acted, and doing a thing twice that must happen once is worse than
saying that it is not known. It is also why a tool may call itself `idempotent` only if
a second call changes nothing. Today every mail tool is ([MAIL_TOOLS.md](MAIL_TOOLS.md)).

### The test

`tests/db/workflows/test_killed_worker.py` starts a worker as a process of its own,
starts a run, and has the worker kill itself with `SIGKILL` at the chosen moment. A kill
gives the process no chance to finish or tidy anything, which is what a power cut or an
out-of-memory kill does. A second worker is then started and the test waits for the run
to end. The tool's effect is a line added to a file, so the test can count how often it
happened across the death of the process. It covers the three cells of the table that
differ.

What it does not cover: the death of the database or of Temporal itself. Both keep
their data on disk and are restarted by Docker; what is lost if their disk is lost is
what [BACKUP.md](BACKUP.md) says.

## Runs whose workflow is gone

A run is recorded as ended by its own workflow. A workflow that is ended from outside
never gets to do that:

- one terminated by hand (`temporal workflow terminate`),
- one whose parent ran out of time (a mail triage or a job reading ends its children
  when its own time is up),
- one that was under way when the database was put back from a backup.

Such a run used to stay `running` for good, with its task, and an approval it was
waiting on stayed open.

Every ten minutes each worker now looks at the runs its space shows as under way and
asks Temporal about each one's workflow. A run is closed when Temporal says its workflow
is over or says it has never heard of it. Closing means, in one transaction: the run is
`failed` with the reason `workflow_lost` and with what it had spent, its task is
`failed`, an audit event says so (actor `lost_runs`), and an approval it was waiting on
is expired, so nobody can approve an action that no run will ever carry out.

Only a definite answer closes a run. While Temporal says the workflow is running, or
cannot be reached, the run is left alone: closing a run that is still going would let it
go on acting with nothing recorded. A run younger than two minutes is left alone too,
since its workflow may only just have been started.

The worker logs each pass that found something (`lost_runs`, with counts and no
content). The schedule is called `lost-runs` and is set up by the worker when it starts.

### What this does not do

It does not find a workflow that is stuck but that Temporal still counts as running.
Nothing in this project should produce one (every activity has a time limit and every
run a budget), but if one appears, terminate it by hand and the next pass closes its
run. The Temporal UI does it (http://localhost:8080, the space's namespace, the
workflow whose ID is the task's ID, Terminate). So does the command line, with the
task's ID in place of `TASK_ID`:

```
docker compose run --rm --entrypoint temporal temporal-namespaces workflow terminate --address temporal:7233 --namespace af-personal --workflow-id TASK_ID
```

No test runs that command; the tests terminate a workflow through Temporal's client,
which is the same request.

It does not undo anything the run had done. What a run did before it was lost is in the
audit log and the journal as usual.
