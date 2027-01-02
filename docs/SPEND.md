# What the agents cost

Every model call this system makes already writes down what it cost, how many tokens it
used and which run it belonged to, and every run says which agent it belongs to. `af
spend` reads that back, grouped by the day, by the month and by agent.

Nothing is stored for it. There is no table of totals, no counter that is kept up to
date, no migration. A total that is stored is a second place that can disagree with the
steps, and on the day the two disagree the stored one is the wrong one.

This comes before any agent that produces content, because those are the ones that will
call models on a schedule, and the time to be able to see a bill is before it starts
growing rather than after.

## What it answers

```
personal. A day begins and ends in Europe/London.
  today, 2026-12-22         0.000168 USD  1 call
  this month, 2026-12       0.034512 USD  212 calls
By agent today:
  email                     0.000168 USD  1 call
By agent this month:
  email                     0.021000 USD  180 calls
  email_writer              0.013512 USD  32 calls
Each day:
  2026-12-22                0.000168 USD  1 call
  2026-12-21                0.004100 USD  36 calls
Each month:
  2026-12                   0.034512 USD  212 calls
  2026-11                   0.112000 USD  940 calls
------------------------------------------------------------
What agents spent inside a run, as this system recorded it. `make llm-smoke` and the
evaluations are run by hand, write no step, and are not counted here.
A call the provider answered and this system never got to record is billed and is not
here either: the provider's own console is the invoice.
```

An agent is named without its space, because the command already knows which space it is
asking about. The breakdown is ordered by cost, dearest first, which is the order a bill
is read in.

## The figures are not rounded

A call of the mail sorter costs a few ten-thousandths of a dollar. Written to the two
decimal places money is usually written to, a month of real work reads as a column of
zeros that adds up to a bill, which is a lie told by rounding rather than by anybody.

So an amount is written with two decimal places at least and as many more as the figure
needs, up to the six the record keeps (`core/spend/money.py`). `1.50` stays `1.50` and
`0.000168` stays `0.000168`.

A bill is read by running an eye down a column, so every amount of one answer is written
to the same number of places, the most that any one of them needs, and under the others.
An answer in whole cents reads `12.34` and `1.50`; one with a single small figure in it
reads `12.340000` and `0.000168`. Zeros are added and nothing is ever taken away: asked
to write a figure with fewer places than it needs, the function writes what it needs.

## Where a day begins

In `Europe/London`, the same zone the digest and the job report use, so that "today"
means one thing across the whole system. The answer says the zone out loud, because a
bill that is a day out is worse than one that says which day it means.

The times themselves are the database's own: `steps.created_at` is set by the database
and no space's role may write it (migration 0001). A worker cannot move a cost to
another day, by accident or otherwise.

That makes two clocks: the database stamps each step, and the worker says which day is
today. Around midnight a step can be stamped on a day the worker has not reached yet. So
a period has a ceiling as well as a floor, and nothing stamped after the worker's today
is counted: it belongs to tomorrow's bill, and without the ceiling it would add a day to
an answer that was asked for by its length.

## One answer, one snapshot

Agents keep working while a bill is read. The four groupings of one answer are read in
one snapshot of the database (`REPEATABLE READ`, the way the audit log is read), so a
call recorded between two of the readings cannot be in the breakdown by agent and
missing from the day it belongs to. The parts of one answer add up to each other, and
the call that landed meanwhile is in the next answer.

## What is counted, and what is not

The cost is every recorded step's cost and the count is the model calls among them. A
tool call costs nothing today; on the day one does, its cost belongs in the bill without
becoming a model call in the count.

What is **not** counted is anything that does not write a step: the live smoke test
(`make llm-smoke`), the check of the agents' forms (`make forms-live`) and the evaluations
(`make eval-live`, `make redteam-live`, `make first-step-live`, `make trainer-live`), all
of which call the real API when the owner runs them by hand. That is the right line for
keeping accounts, since
those are the cost of building the thing rather than of running it, but it is said in the
answer itself rather than left to be discovered.

A day or a month on which nothing was spent has no row at all rather than a row of
zeros. The record knows what was spent, not what every day of the calendar was.

### It is not the invoice

This is what the system recorded, and the provider bills what it answered. The two can
differ, always in the same direction: a step is written after the model's answer has
arrived, so a call that was answered and never recorded is billed and is not here. That
happens when the answer arrives after this side stopped waiting for it, and when the
record cannot be written and the call is made again, which is one step for two answers.
Both are rare and neither is prevented by anything here. The figures above are for
seeing which agent costs what and how that moves; the provider's console is what is
owed, and the command says so under every answer.

## How it is asked for

| Where | What |
| --- | --- |
| `af spend` | A fortnight of days and half a year of months. |
| `af spend --days 60 --months 24` | As far back as the limits allow (62 days, 24 months). |
| `af --json spend` | The whole answer as it came, for anything that reads it. |
| `GET /spend?days=&months=` | The gateway route the command uses. |

The question goes the same way as everything else: the command asks the gateway, the
gateway starts a workflow in the space's own worker, and the worker reads its own
record. The gateway holds no access to a space's data. Reading changes nothing, so
unlike the brief the activity is safe to try twice.

No agent has a tool that reaches any of this, and nothing in the answer is anybody's
content: sums of money, counts of calls, counts of tokens, and the id of the agent each
sum belongs to.

## Where the code is

| Piece | File |
| --- | --- |
| How an amount is written | `core/spend/money.py` |
| Which day a period starts on | `core/spend/periods.py` |
| The rows and the limits | `core/spend/models.py` |
| The three groupings | `db/spend.py` |
| The activity and the workflow | `apps/worker/spend.py`, `apps/worker/spend_workflows.py` |
| The route | `apps/gateway/api.py` (`GET /spend`) |
| The command | `apps/cli/__main__.py` (`af spend`) |

## Tests

| What | Where |
| --- | --- |
| An amount is never rounded to nothing | `tests/unit/test_spend_money.py` |
| A period starts on the day it should, January included | `tests/unit/test_spend_periods.py` |
| What the command prints | `tests/unit/test_cli_spend.py` |
| The groupings, the zone, and the space boundary | `tests/db/test_spend.py` |
| The gateway reaches a space's own worker | `tests/db/workflows/test_spend.py` |

## What this leaves for later

- **A budget per agent, by the month.** Today a run has its own budget and this says
  what was spent; neither knows the other. An agent that should stop for the month once
  it has cost a certain amount needs the two joined, and that is a decision about what
  should happen when it does: stop, warn, or carry on and say so.
- **What a producer costs before it is built.** When the news and the fact a day arrive,
  each gets its own schedule and its own budget. What they cost is read here, and
  whether each is worth it is the owner's call and not a number.
