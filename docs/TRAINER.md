# The trainer

A personal trainer inside the bot. The owner tells it what he wants from training, what
he has to train with, how his shifts run and what hurts, and gives it his weight and his
measures. It keeps that, tells him what it understood, and knows where today falls in his
cycle of work and days off.

Two things are built. What the owner can use today through the bot is the profile, the
cycle and the measurements. The rules that build a training plan, and that make it rise
from one cycle to the next, are in the repository and tested, and **not yet reachable
from the bot**: [the plan](#the-plan) says what they do. The record of what he did, which
is what a progression has to go by, comes after. Nothing below describes something that
is not built.

It speaks Spanish. The rest of the bot speaks English. What the trainer says lives in one
module ([core/trainer/words_es.py](../core/trainer/words_es.py)), so another language is
another module.

It is not a doctor and does not diagnose. See [limits](#limits).

## The one thing that is new

Until now nothing the owner wrote to the bot could change anything
([ADR 0008](adr/0008-listening-to-the-owner.md)). A trainer has to write things down. So
one door is opened, and only this one ([ADR 0009](adr/0009-the-trainer-writes.md)): what
he tells the trainer may be written **in the trainer's own tables**, under one rule.

| What he says | Example | What happens |
|---|---|---|
| A question | `hoy`, `perfil` | It is answered. Nothing changes |
| A fact of his diary | `peso 80,4` | It is kept at once and said back to him. `deshacer` takes it back |
| Something the trainer did not know, or that makes it go more carefully | "me duele la rodilla", "tengo mancuernas" | It is kept at once and said back to him |
| Something that replaces what he said before, or takes a limit away | "la rodilla ya está bien", a new goal | It is shown to him and kept only if he answers `sí` within ten minutes |

The rule is code ([core/trainer/profile.py](../core/trainer/profile.py)). A model reads
the sentence, and a model can read it wrong. Read wrong, a sentence can add to what the
trainer knows, which he sees in the answer and corrects. It cannot quietly take a limit
away.

Four things hold for every write:

- **Nothing is removed.** A change to the profile is a new version, and the one before
  stays. A measure he takes back is marked and stays. The database gives the worker no
  way to delete from these tables.
- **Once.** Every write carries the message that caused it. A message that is dealt with
  twice writes once.
- **Only its own tables.** The trainer's code may import its own rules, its own tables,
  the sealing, and the one request that starts a run of its reader. A test holds it to
  that list ([tests/unit/test_trainer_boundary.py](../tests/unit/test_trainer_boundary.py)).
  It cannot reach mail, sending or anything else.
- **It is said back.** Every answer states what was understood, in fixed sentences, so a
  wrong reading is seen.

## The path of one message

1. **It is the owner's.** Decided before the trainer is reached, as for every message
   ([CONVERSATION.md](CONVERSATION.md#who-is-listened-to)). Whose data it is comes from
   the account the message arrived from, and never from anything a model wrote.
2. **A sign of alarm is looked for by code.** Chest pain or pressure, fainting, not being
   able to breathe ([core/trainer/safety.py](../core/trainer/safety.py)). The answer is
   fixed words: stop, and get urgent care. No session is offered, nothing is kept, and it
   is answered even where the trainer is switched off.
3. **A word is taken by code.** `entrenador`, `hoy`, `perfil`, `deshacer`, `sí`, `no`.
4. **A measure in the short form is taken by code.** `peso 80,4`, or several joined by
   commas. No model, no cost, and nothing to read wrong.
5. **Anything else is a sentence.** If the owner switched sentences on, the message reader
   says whose it is ([CONVERSATION.md](CONVERSATION.md#a-sentence)), and `trainer` is one
   of its answers. If the trainer asked him something in the last ten minutes and the
   sentence asks for nothing else of the list, it is taken as the answer.
6. **The trainer's reader fills in a form.** An agent with no tools, `trainer_reader`. The
   sentence is fenced and the run is tainted. Its whole answer is a form in which no field
   takes free text: each is a number, a date, a yes or no, or a word of a fixed list
   ([core/trainer/reading.py](../core/trainer/reading.py)). So nothing a sentence said
   can be kept and come back later as if it were the system's words.
7. **Code checks every number.** A weight of 800 or a session of 900 minutes is named back
   to him and dropped. Nothing is bent to fit.
8. **Code applies the rule, seals what is kept, and answers.**

## What it takes

| He writes | It does |
|---|---|
| `entrenador` | Says what it takes, and asks for what it still needs to know |
| `hoy` | Where today falls in his cycle, and how long he has |
| `perfil` | What it knows of him |
| `peso 80,4` | Keeps the measure and says the week's mean weight |
| `cintura 85, pecho 104` | Keeps both. Also `brazo`, `muslo`, `cadera`, `grasa`, `musculo`, `visceral` |
| `deshacer` | Takes back the measures of his last message |
| `sí`, `no` | Answers a change it asked him about |
| A sentence | His goal, his experience, what he trains with, his minutes on a day of work and on a day off, a part that hurts, his shifts, his height, a measure |

It asks for what is missing three questions at a time, in one order.

### The cycle

His days go by a cycle and not by a week: so many days of work, so many off, counted from
a first day of work that he gives ([core/trainer/cycle.py](../core/trainer/cycle.py)). Four
and four is one, and so is five and two from a Monday.

### Measures

Weight is read as the mean of the seven days that end today, with how many of them hold a
measure. A day with three weigh-ins counts as one day, and a day with none is a gap and
never a zero. One number changes nothing.

What a scale estimates (body fat, muscle mass, the figure it calls visceral fat) is kept
as what the scale said. A home scale does not measure visceral fat. The waist is the
useful measure of that at home.

## The plan

Built and tested, and not yet reachable from the bot.

A plan is made by code and never by a model ([core/trainer/plan.py](../core/trainer/plan.py)).
The same person, with the same list of exercises, gets the same plan, and every choice in
it goes back to a written rule.

### What each rule rests on

[core/trainer/evidence.py](../core/trainer/evidence.py) is the one place that says why. It
holds the sources, each with its citation, where it was read, what it says in our words,
and how much of it was read: the full text, an abstract, or somebody else's summary of
it. And it holds the rules, each naming the sources it rests on and saying in words which
part of it no source gives.

That second part matters as much as the first. The sources say that ten sets a week for a
muscle group is a sound place to start and that more gives more, with less each time.
They do not say how many cycles to wait before adding a set. That number is ours, and the
rule says so. A test fails if the code applies a rule that is not written there, if a rule
names a source that is not there, or if a source is listed that no rule uses.

| What | The rule | Rests on |
|---|---|---|
| How often | Every major muscle group at least twice in a cycle | ACSM 2026; Pelland et al. 2024 |
| How much | About 10 sets a week for a muscle group to start, an indirect set counting as half, rising slowly to a ceiling | ACSM 2026; Pelland et al. 2024 |
| How heavy | A wide range of repetitions for size; few and heavy on the main lifts for strength | Schoenfeld et al. 2021; ACSM 2026 |
| How hard | Sets end one to three repetitions short of failure | Robinson et al. 2023; ACSM 2026 |
| How long to rest | Two and a half to three minutes on the main lifts, a minute and a half on the rest | ACSM 2009; Singer et al. 2024 |
| When the load goes up | By 2 to 10% after two sessions running at the top of the range | ACSM 2009 |
| Weeks off | None planned | Coleman et al. 2024 |
| Aerobic work | Toward 150 minutes of moderate effort a week, a tenth more each cycle | WHO 2020; Garber et al. 2011 |
| The longest run | At most 10% longer than the longest of the last 30 days | Frandsen et al. 2025 |
| Intervals | One session, once there is a base | Milanovic et al. 2015 |
| Aerobic work and jumps | Not in the same session | Schumann et al. 2022 |
| Stretching | Up to 8 minutes a week for a muscle, 3 in a session | Ingram et al. 2025; Garber et al. 2011 |
| Range of motion | Lifts through their full range | Alizadeh et al. 2023 |
| Agility | Twice a cycle, rising slowly. The best dose is not known, and the rule says so | Garber et al. 2011 |

Three of the fourteen sources were read as somebody else's account of them and are marked
as that: the ACSM's own page about its 2026 position stand, a lecturer's summary of
Garber et al., and a university's release about Ingram et al.

### How a plan is built

1. **The routine** follows from the first rule. Up to four sessions in a cycle: full
   body, each day with other movements. Five: upper, lower, push, pull, legs. Six: push,
   pull and legs, twice round. He can ask for one by name. With too few sessions for it,
   the plan says so: push, pull and legs in three sessions works most muscle groups once.
2. **The exercises** come from a list a person can read and correct
   ([core/trainer/exercises.py](../core/trainer/exercises.py)): what each needs, what it
   trains directly and along the way, and which sore parts it is left out for. A movement
   with nothing that suits what he has or what hurts is left out and named.
3. **Sets, repetitions, effort and rest** follow from his goal and his experience.
4. **Each session is cut to the minutes he has**, the smaller exercises first and the
   main lifts last.
5. **Work is added** where a muscle group is under its aim, while a session has time: a
   set, or one more exercise. What still falls short is a note on the plan.

Which sore part rules out which exercise is a cautious list of ours.

### How it rises

[core/trainer/progression.py](../core/trainer/progression.py). The load of a lift goes up
when what he did says it can, by the smallest thing he can add. Weekly sets, aerobic
minutes, stretching and jumps go up a little every cycle, each to its ceiling.

## What is kept, and how

| Table | Holds | Sealed |
|---|---|---|
| `trainer_users` | Which account is which user, and what the trainer last asked him | No |
| `trainer_profiles` | What it knows of him, one row for each time it changed | Yes |
| `trainer_measurements` | One row for each measure. The day is in the clear, what was measured and its number are not | Yes |
| `trainer_pending` | A change that waits for his yes, and how it ended | Yes |

Sealed means encrypted with the space's key before it reaches the database
([ADR 0005](adr/0005-secret-encryption.md)), and bound to its own row, so a row copied
elsewhere does not open. The database, a backup, and whoever reads them hold bytes.

**The key now protects something that cannot be made again.** Before the trainer, losing
`AF_KEK_PERSONAL` cost a minute: authorise the mailbox again. Now it costs everything the
trainer keeps. The key is in every backup's sealed `.env`
([RUNBOOK.md](RUNBOOK.md#the-mailbox-keys)).

Two more things are done so that what he tells it is not left in the clear a second time:

- The words of a message that was for the trainer are emptied when it is dealt with.
  The record keeps that it arrived, when, and how it ended. A worker can empty those
  words and cannot rewrite them: the database refuses.
- The words of the trainer's answers are not written to the record of what was said.
  It keeps that an answer was given.

What still sees his words in the clear: Telegram, which carries them and keeps the chat,
and the model's provider, for a sentence that a model reads. The logs hold how a message
was dealt with and whether anything was kept, and nothing of what it said.

## What the owner does

```
cp config.example/spaces/personal/trainer.yaml  <private config>/spaces/personal/trainer.yaml
cp config.example/spaces/personal/prompts/trainer_reader.md  <private config>/spaces/personal/prompts/
```

`trainer.yaml` has two switches, read on every message:

- `enabled`: whether there is a trainer.
- `shadow`: on by default. The trainer reads and answers and **keeps nothing**, and says
  so in each answer. It is for seeing what it makes of his sentences first. In shadow mode
  it does not remember having asked a question, so a short answer may not be taken as one.

It needs the conversation switched on ([CONVERSATION.md](CONVERSATION.md#what-the-owner-does)),
with `sentences: true` for anything that is not a word or a short measure, and the space's
key in `.env`. Without the key it says so and keeps nothing.

Each sentence a model reads is one small run of `trainer_reader`, on the bill like any
other (`af spend`). Words and short measures cost nothing.

## Limits

- **It is not medical advice.** It diagnoses nothing and prescribes nothing. The signs of
  alarm are a short list in code and what a model notices. A sentence neither recognises
  is not caught.
- **Nobody with a qualification has reviewed its rules,** its reading of the sources, or
  which exercise is left out for which sore part. That is acceptable for the owner's own
  use. It has to be done before anybody else uses it.
- **It is one person's.** The tables carry a user on every row, and today there is one.
  Between two users, the code keeps them apart. Between the two spaces, the database does.
  Giving it to somebody else needs their own way in, isolation held by the database,
  consent, export and deletion. None of that is built.
- **Whoever writes from his account writes as him.** They can add a false measure or
  change his profile, which he would see and undo, and nothing else. Telegram's two-step
  verification is the lock on that door.
- **A reading is not measured yet.** There is no labelled set to say how often the reader
  gets a sentence right.

## How it is verified

- [tests/unit/test_trainer_profile.py](../tests/unit/test_trainer_profile.py): the rule,
  and the cycle.
- [tests/unit/test_trainer_measures.py](../tests/unit/test_trainer_measures.py): the short
  form, what a body can measure, the week's mean, the signs of alarm.
- [tests/unit/test_trainer_reading.py](../tests/unit/test_trainer_reading.py): what the
  reader is asked, and that a number that cannot be right is dropped and never bent.
- [tests/unit/test_trainer_boundary.py](../tests/unit/test_trainer_boundary.py): what its
  code may reach.
- [tests/unit/test_trainer_evidence.py](../tests/unit/test_trainer_evidence.py): every
  rule rests on a source that is listed or says it is ours, and the list of exercises
  holds together.
- [tests/unit/test_trainer_plan.py](../tests/unit/test_trainer_plan.py): the routine for
  each number of sessions, twice a cycle, at the aim, never longer than he has, nothing
  that loads what hurts, and the same plan every time.
- [tests/unit/test_trainer_progression.py](../tests/unit/test_trainer_progression.py): the
  load after two sessions at the top, and each ceiling.
- [tests/db/test_trainer.py](../tests/db/test_trainer.py): with a real database. What is
  kept and what waits, once and only once, sealed and bound to its place, key rotation,
  shadow mode, and that neither his words nor the answer's are left in the record.
- [tests/db/workflows/test_trainer_reading.py](../tests/db/workflows/test_trainer_reading.py):
  a real run of the reader.
