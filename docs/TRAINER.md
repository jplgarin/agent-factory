# The trainer

A personal trainer inside the bot. The owner tells it what he wants from training, what
he has to train with, how his shifts run and what hurts, and gives it his weight and his
measures. It keeps that, tells him what it understood, makes the plan of his cycle from
it, and gives him the session of the day.

What the owner can use today through the bot: the profile, the cycle, the measurements,
the plan of his cycle, the session of each day, another day for a session he misses, the
record of the sets he does, from which the load of each exercise and the weekly sets rise,
the record of his aerobic work, from which its minutes rise, and a summary of how his
weight, his measures, his loads and his aerobic work have changed. A session is lifting,
then aerobic work, then stretching for the muscles he says are tight. If he says how many
aerobic minutes he can do on a day with no lifting, some of those days hold aerobic work
and nothing else. Some of what is written is **not reachable from the bot yet**, and
[the plan](#the-plan) says so where it describes it: agility and intervals are written and
tested and have no place in his days. Nothing below describes something that is not built.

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
| A question | `hoy`, `perfil`, `progreso` | It is answered. Nothing changes |
| A fact of his diary | `peso 80,4`, `1 80 8 8 8 7`, `cardio 30` | It is kept at once and said back to him. `deshacer` takes it back |
| Something the trainer did not know, or that makes it go more carefully | "me duele la rodilla", "tengo mancuernas" | It is kept at once and said back to him |
| How long he has, or how he likes to train | "los días libres tengo 60 minutos", "prefiero cuerpo completo", "tres días por ciclo", "quiero mejorar el pecho", "tengo los isquios acortados", "corro una hora a la semana", "los días de trabajo puedo hacer 30 minutos de cardio" | It is kept at once every time it changes, and said back to him. No limit of his hangs on it |
| Something that replaces what he said before, or takes a limit away | "la rodilla ya está bien", a new goal | It is shown to him and kept only if he answers `sí` within ten minutes |
| A session he cannot do on its day | "hoy no puedo entrenar", "ayer no entrené", "mueve la sesión del lunes al jueves" | A day is offered for it, or the one he named is. It is moved only if he answers `sí` within ten minutes |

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
  the sealing, and the one request that starts a run of a reader of its own. A test holds it to
  that list ([tests/unit/test_trainer_boundary.py](../tests/unit/test_trainer_boundary.py)).
  It cannot reach mail, sending or anything else.
- **It is said back.** Every answer states what was understood, in fixed sentences, so a
  wrong reading is seen.

## The path of one message

1. **It is the owner's.** Decided before the trainer is reached, as for every message
   ([CONVERSATION.md](CONVERSATION.md#who-is-listened-to)). Whose data it is comes from
   the account the message arrived from, and never from anything a model wrote.
2. **A sign of alarm is looked for by code**, and then by every model that reads the
   sentence ([below](#a-sign-of-alarm)). The answer is fixed words: stop, and get urgent
   care. No session is offered, nothing is kept, and it is answered even where the trainer
   is switched off.
3. **A word is taken by code.** `entrenador`, `hoy`, `plan` (or `rutina`), `perfil`,
   `progreso`, `deshacer`, `sí`, `no`.
4. **A measure in the short form is taken by code.** `peso 80,4`, or several joined by
   commas. No model, no cost, and nothing to read wrong. So are the sets of an exercise
   reported with numbers alone, `1 80 8 8 8 7`, and the minutes of his aerobic work,
   `cardio 30`.
5. **Anything else is a sentence.** If the owner switched sentences on, the message reader
   says whether it tells of a sign of alarm and whose it is
   ([CONVERSATION.md](CONVERSATION.md#a-sentence)), and `trainer` is one of its answers. If
   the trainer asked him something in the last ten minutes and the sentence asks for
   nothing else of the list, it is taken as the answer.
6. **The trainer's two readers each fill in a form.** Two agents with no tools, run at
   once on the same sentence: `trainer_profile_reader` reads what lasts about him (his
   goal, what he trains with, how long he has, his shifts, what hurts, how he likes to
   train) and `trainer_day_reader` reads his day (what he asks to be shown, a measure,
   the sets he did, the aerobic work he did, the minutes he has today, a day he misses).
   The sentence is fenced and both runs are tainted. The whole answer of each is a form in
   which no field takes free text: each is a number, a date, a yes or no, or a word of a
   fixed list
   ([core/trainer/reading.py](../core/trainer/reading.py)). So nothing a sentence said
   can be kept and come back later as if it were the system's words. Code joins the two
   forms into one answer, and if either run gives none, nothing of the sentence is kept
   and he is told it was not read: what the other half would have said is not known.
   The first reader is given today's date, what the trainer has just asked, and his
   shifts as two numbers, so that "empiezo el lunes" can be read. The second is given
   today's date and the names of the exercises of his session today, which come from the
   list in code, so that sets he reports by a name or a place can be told. Neither is
   given anything else of what is kept of him: not his goal, not what hurts, not a
   measure, not a load he lifted. Why there are two is told
   [below](#why-there-are-two-readers).
7. **Code checks every number.** A weight of 800 or a session of 900 minutes is named back
   to him and dropped. Nothing is bent to fit.
8. **Code applies the rule, seals what is kept, and answers.**

**What was not caught is said.** A sentence can speak of something without saying it
clearly enough to fill in: "entre 75 y 90 minutos cada cuatro días" does not say which
days. A reader marks that with a word of a fixed list (minutes, shifts, a measure, his
equipment, his goal, his sets, his aerobic work) and guesses nothing, and the answer names
it with a way of saying it. Each reader can mark only what its own form holds, and is told
to leave alone what the other one reads. Aerobic work is read by both, each its own part:
what he does in general, asks for or can do is the first one's, and what he has done is
the second's. A range of minutes is taken as its lower figure.

### A sign of alarm

Chest pain or pressure, fainting, and not being able to breathe. Four look for them in
what he writes, and one of the four is enough:

- **Code**, in the ways they are mostly said, in Spanish and in English
  ([core/trainer/safety.py](../core/trainer/safety.py)). It comes before everything else
  and is all there is when no model can be asked, or when he has not switched sentences
  on. "Agujetas" excuses pain in the chest, unless he says that it is not that, and it
  excuses nothing else.
- **The message reader**, of every sentence, before it says whose the sentence is. Somebody
  who cannot breathe does not say whom he is writing to, and a reader that is not sure of
  that answers that the sentence is for nobody. Until 2027-01-02 it was asked only whose
  a sentence was, and the first run of [the measure](#how-well-he-is-read) showed what
  that did: two signs of alarm out of three never reached the trainer.
- **The trainer's two readers**, of a sentence that gets to them.

The three agents are asked about it in the same words. What one of them sees is answered by
code with the fixed words, and it is recorded that there was a message and nothing of what
it said. A false alarm gets the same answer. It costs him a moment, and the last line of
the answer says how to tell it about sore muscles.

### Why there are two readers

There was one, with one form, until 2026-12-27. The provider that holds a model to a
form compiles the form first, and refuses one it finds too large with every request that
carries it ("The compiled grammar is too large"). It publishes no figure for that. The
form had 33 fields. The day it was given four more, for aerobic work and tight muscles,
every sentence to the trainer stopped being read, and no test said a word, because no
test reaches the provider.

What was measured that day with the real provider, on `claude-sonnet-5-5`: the form
with 35 fields was taken and with 36 it was refused, whichever field was the one too
many. Fewer fields that may be empty did not help, nor a shorter list of exercises, nor
putting the fields in a form inside the form. A form of 24 plain numbers was taken. So
for forms like this one it behaves as a ceiling on the number of fields in the whole
form. That is a description of some twenty requests on one day, and not a rule the
provider has stated: it may weigh other things, and it may change.

What is done about it:

- **Two small forms in place of one.** 28 fields for what lasts about him and 17 for his
  day, so that either can grow without the other. The cost is a second small run for
  each sentence.
- **What can be a list is one.** Every figure he gives of aerobic work goes in one list of
  a kind and a value, and not in a field for each. A field for each is one that may be
  empty, and those are what the provider's own documentation calls especially expensive:
  it takes sixteen of them at most
  ([complexity limits](https://platform.claude.com/docs/en/build-with-claude/structured-outputs/earlier-models#complexity-limits),
  read on 2027-01-01). So another thing he can say of it is another kind, and the form
  stays the size it is.
- **A test counts.** No agent's form may have more than 30 fields
  ([tests/unit/test_agent_specs.py](../tests/unit/test_agent_specs.py)). It is our own
  measure, held under what was seen to pass, and it runs on every pull request.
- **The provider is asked.** `make forms-live` sends every agent's form to the real
  provider, with the model the agent runs on, and says which it takes
  ([scripts/form_check.py](../scripts/form_check.py)). It needs the key, so it is not
  part of CI: it is run by hand before a change to a form, or to the model an agent runs
  on, is merged. It sends no word of anyone's and costs under a cent.
- **A refusal is seen.** When a reader's run does not end well the worker's log says
  which reader and why, as a fixed label (`trainer_reader_not_done`, with `llm_rejected`
  for a request the provider refused), and `af status` counts it. He is told his
  sentence was not read, and that what is asked with a word or with numbers still works.

## What it takes

| He writes | It does |
|---|---|
| `entrenador` | Says what it takes, and asks for what it still needs to know |
| `hoy` | Where today falls in his cycle, and the session of the day, its aerobic work if it is a day with no lifting that has some, or that it is a day of rest |
| `plan`, `rutina` | The plan of his cycle: the routine, which day holds which session, which hold aerobic work alone, and what did not fit |
| `perfil` | What it knows of him |
| `progreso` | What he reported in the last twelve weeks, set side by side: his weight as the mean of a week, each measure the first time and the last, each exercise he has repeated from its first day to its last, and his aerobic minutes a week at a time |
| `peso 80,4` | Keeps the measure and says the week's mean weight |
| `cintura 85, pecho 104` | Keeps both. Also `brazo`, `muslo`, `cadera`, `grasa`, `musculo`, `visceral` |
| `1 80 8 8 8 7` | Keeps the sets of the first exercise of today's session: 80 kg, and the repetitions of each set. With no added weight the kilos are 0. Says the load for next time |
| `cardio 30`, `cardio 30 ayer` | Keeps the minutes of aerobic work he did today, or yesterday, and says how many of his plan's he has done in this cycle |
| `deshacer` | Takes back the last thing he reported: the measures of a message, its sets or its aerobic work, whichever came last |
| `sí`, `no` | Answers a change it asked him about |
| A sentence | His goal, his experience, what he trains with, his minutes on a day of work and on a day off, a part that hurts, his shifts and the day they start, his height, on how many days he wants to train, a routine by its name, a muscle group to bring up, a muscle that is tight, how much aerobic work he does in a week, how much he wants in a session, how much he can do on a day of work or a day off with no lifting and on how many such days, a measure |
| "hoy solo tengo 20 minutos" | Today's session cut to that, or today's aerobic work. Nothing of it is kept, and his days stay as they were |
| "hoy no puedo entrenar", "ayer no entrené", "el jueves no puedo" | Offers another day for that session, and moves it if he answers `sí`. See [below](#when-he-misses-a-session) |
| "mueve la sesión de hoy al sábado" | The same, for the day he names, or says why it cannot go there |
| "press de banca 60 kg 8 8 7" | The sets of an exercise by its name, read by the reader. It names the exercise from the list in code and can name no other |
| "ayer corrí 40 minutos", "he hecho 30 minutos de bici" | The aerobic work he did, with its day, read by the reader. If he does not say how long it was, he is asked: no minutes are worked out from a distance |

It asks for what is missing three questions at a time, in one order.

### When his life changes

**The plan is not kept.** It is worked out from his profile every time he asks for it
([core/trainer/planning.py](../core/trainer/planning.py)), so it is always the plan for
what is true of him now, and nothing has to be set up again. Another job, less time, a
sore shoulder, a gym instead of a pair of dumbbells: he says it in one sentence, and the
next `plan` and the next `hoy` are made from it.

| He says | What happens |
|---|---|
| "ahora trabajo de lunes a viernes y entre semana tengo una hora" | The minutes are kept at once. The shifts replace what he said, so they are shown to him and wait for his `sí`. Then his cycle is a week, and the plan names its days as the week does |
| "ahora trabajo cinco días y libro dos" | The shifts are kept beside the cycle he has, and he is asked which day a stretch of work starts. His plan stays as it was until he says the day and answers `sí` |
| "me molesta el hombro" | Kept at once. The plan leaves out what loads it |
| "prefiero empuje, tirón y pierna", "quiero entrenar tres días" | Kept at once |
| "quiero mejorar el pecho" | Kept at once. The chest is aimed at four more sets a week than the others until he says to stop. Two muscle groups at most: a third takes the place of the first |
| "tengo los isquios acortados" | Kept at once. The hamstrings are stretched at the end of every session until he says they are fine. Three muscles at most: a fourth takes the place of the first |
| "corro una hora a la semana", "no hago nada de cardio" | Kept at once. It is where his aerobic work starts from. Until he says, it starts as for somebody who does none, and the plan says so |
| "los días libres tengo 120 minutos" | Kept at once. Three quarters of it is lifting and a quarter is what follows |
| "quiero 45 minutos de cardio por sesión", "no quiero cardio en mis sesiones" | Kept at once. It takes the place of the quarter: the aerobic work may rise that far, and the lifting gives its minutes up only as the aerobic work comes to need them. None is an answer |
| "los días de trabajo puedo hacer 30 minutos de cardio", "no quiero cardio los días sin pesas" | Kept at once, by the kind of day. From then on the aerobic work goes first to days with no lifting, up to that many minutes on each. They are minutes of aerobic work alone: no session is put on a day because of them. None is an answer, and is what there is until he says |
| "quiero cardio dos días sin pesas" | Kept at once: two of those days in a cycle at most. If he has not said how many minutes he can do on one, he is asked |

The day his shifts are counted from is never guessed. Other shifts are not counted from
the day the old ones were: a week of work that starts on the wrong day is a wrong plan
that looks right.

### When he misses a session

His plan repeats, and one day of it can go wrong without the plan being wrong. So a
missed session is moved **once**, and the plan stays as it was
([core/trainer/moves.py](../core/trainer/moves.py)).

He says he cannot train today, that he did not train yesterday, or that he will not be
able to on Thursday. The reader gives code a date and nothing more. Code finds the day:

1. **Only a day that can hold it.** Today or later, with no session of its own, with at
   least 20 minutes by his profile, and before that session's turn comes round again. A
   day he has said he cannot train on is not one.
2. **Within a week of its own day**, and never one that would leave more days running
   than his plan has, or than three where it has fewer.
3. **Of those, the one with the most rest on both sides.** Then the one that leaves the
   fewest days running, then the one with the most time for it, then one with no aerobic
   work of its own, then the nearest. For a day that has not come yet, that may be the day
   before it.

He is told which session, which day, how many days running he would train and whether the
session is cut to the time he has there. **Nothing is moved until he answers `sí`.** With
no such day he is told so, and the plan is as it was. If all his free days already hold a
session, that is what happens.

He can name the day instead. Then only the first rule holds: a day with more days running
than the trainer would choose is his to take, and he is told what it leaves. The same
sentence takes a session back to its own day.

What is kept is two dates, in his sealed profile: the day the plan puts the session on,
and the day he does it. From then on `hoy` says on the one that it moved and on the other
what it is, cut to the minutes of that day if it has fewer. `1 80 8 8 8` counts by the
session he really has that day. `plan` names the sessions that are out of their place
while it still matters.

**Aerobic work is not moved.** On a day that holds only that, he is told that it is let go
and the plan goes on: it is a block of moderate work among several, and the session is what
the plan is made around. A session moved to such a day takes the place of its aerobic work,
that once, and he is told so before he says yes and on the day.

**A move holds only while it makes sense.** If the plan no longer has a session on the
first day, has one of its own on the second, or leaves him no time there, the move is as
if it were not there. A change of shifts he says yes to drops them all: they were dates
of another plan. A day he reported sets on is done, and is not missed.

One session at a time. If he names several days, the first is dealt with and he is told
to say the next. If the same message asks for something else that needs his yes, that
goes first.

### The cycle

His days go by a cycle and not by a week: so many days of work, so many off, counted from
a first day of work that he gives ([core/trainer/cycle.py](../core/trainer/cycle.py)). Four
and four is one, and so is five and two from a Monday.

He can give his shifts and the day they start in one message or in two. Shifts with no
day are kept and wait for it, and only the day is asked for.

### Measures

Weight is read as the mean of the seven days that end today, with how many of them hold a
measure. A day with three weigh-ins counts as one day, and a day with none is a gap and
never a zero. One number changes nothing.

What a scale estimates (body fat, muscle mass, the figure it calls visceral fat) is kept
as what the scale said. A home scale does not measure visceral fat. The waist is the
useful measure of that at home.

## The plan

The plan of his cycle is reachable from the bot: `plan` and `hoy`, and so is how it
rises. It holds the lifting, the aerobic work that follows it, the stretching that ends a
session, and the aerobic work of the days with no lifting. Agility and intervals are built
and tested and **not reachable yet**. The rule for the longest run is told to him on a day
of aerobic work and nothing works it out, since he does not say how far he runs.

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
| Aerobic work | Toward 150 minutes of moderate effort a week, a tenth more after each cycle he did it in | WHO 2020; Garber et al. 2011. The tenth is ours |
| Cycles of aerobic work that count | The ones in which he reported at least three quarters of the minutes his plan had, on whichever days. After another the minutes stay as they were, and after ninety days with none they start again | Ours |
| The longest run | At most 10% longer than the longest of the last 30 days | Frandsen et al. 2025 |
| Intervals | One session, once there is a base | Milanovic et al. 2015 |
| How hard the aerobic work is | Moderate, told to him as 5 or 6 out of 10 of how hard it feels and, on a day of its own, as being able to talk and not to sing. A block of any length counts | WHO 2020; CDC 2025 |
| Aerobic work, lifting and jumps | With lifting it may share a session, after the lifting. Never in a session with jumps | Schumann et al. 2022; Petré et al. 2021; Huiberts et al. 2024; Lundberg et al. 2022, which [do not agree](#what-aerobic-work-takes-from-the-lifting). Lifting first is ours |
| Aerobic work on days with no lifting | None until he says how many minutes he can do on one. Then it goes there first, on as many of those days as can have 20 minutes each, and what they do not hold follows the lifting. One day in seven is left with nothing, and one of every cycle at least | Petré et al. 2021; Schumann et al. 2022; Garber et al. 2011. That those days go first, the 20 minutes, the day of rest and which days they are, are ours |
| How he does it | He chooses: walking briskly, cycling, an elliptical, rowing or running. The ones that ask the most of a part that hurts are not offered | CDC 2025; Lundberg et al. 2022. Which is left out for which sore part is a cautious list of ours |
| How a session is divided | A quarter of its minutes is kept for what follows the lifting, or less where the aerobic work will never need all of it. Stretching takes at most a quarter of that and aerobic work has the rest. No aerobic block is shorter than 5 minutes, and what follows gives way where the lifting cannot be cut to its share. He can say how many aerobic minutes he wants in a session instead | Ours, which is why it is his to change. No source says how a session should be divided |
| Stretching | Up to 8 minutes a week for a muscle that needs it, 3 in a session, in holds of 30 seconds. A muscle needs it when he says it is tight | Ingram et al. 2025; Garber et al. 2011. The start, the rise, and that he is the one who says are ours |
| Range of motion | Lifts through their full range | Alizadeh et al. 2023 |
| Agility | Twice a cycle, rising slowly. The best dose is not known, and the rule says so | Garber et al. 2011 |
| Where the sessions go | As far apart as his days allow. On days running the routine is the one he would have anyway, each day led by another movement, and the plan says so | Yang et al. 2018, Zaroni et al. 2019, Ramos-Campo et al. 2024. The spreading and the order of the movements are ours |
| A session he misses | Goes, with his yes, to the day within a week of its own with the most rest on both sides, with no more days running than his plan has, or than three | Yang et al. 2018 for the three days running, which its groups trained on every week. The choice of the day and the week are ours |
| Balance | No muscle group is left under its aim while another is over it: sets are taken where they are least missed and given where they are most | Pelland et al. 2024 for the counting. The levelling is ours |
| A muscle group to bring up | Four more sets a week than the others, for as long as he asks, and first in line when time is short | Pelland et al. 2024. How many more is ours |
| The least that is added | 2.5 kg on a barbell or a cable, 2 kg on a dumbbell, 4 kg on a kettlebell, 5 kg on a machine | Ours. Gyms differ, so the load he reports next is what counts |
| Cycles that count | The weekly sets rise with the cycles he trained in: the ones with sets reported on two days | Ours |
| The trunk | Trained two ways in every cycle: moved against a load, and held still against one that would bend it, tip it or turn it | Saeterbakken et al. 2022, Oliva-Lozano and Muyor 2020. Which exercises is ours |

Three of the twenty-three sources were read as somebody else's account of them and are
marked as that: the ACSM's own page about its 2026 position stand, a lecturer's summary of
Garber et al., and a university's release about Ingram et al. Of the five added on
2026-12-26, two were read in full and three as their abstracts, each marked as it was
read. The studies of training on days running lasted eight to twelve weeks, and none
was of four days on and four off: the rule says so. The WHO guidelines were read again
on 2026-12-27, in full, for how moderate effort is told and for the length of a bout. On
2027-01-01 four more were read in full for the days with no lifting, and two of the first
ones were read again: Schumann et al., in full this time, and the summary of Garber et al.

### What aerobic work takes from the lifting

The sources do not agree, and the plan does not choose among them in silence:

| Source | What it found |
|---|---|
| Schumann et al. 2022, 43 studies | Nothing taken from maximal strength or from size. Explosive strength is reduced when both are done in one session |
| Petré et al. 2021, 27 studies | In trained people, a little less strength in the legs when both are done within 20 minutes of each other, and not when they are more than 2 hours apart. In the rest, no difference. The first result leans on one study |
| Huiberts et al. 2024, 59 studies | In men, a smaller gain in the strength of the legs. In women and for the upper body, none |
| Lundberg et al. 2022, 15 studies | Muscle fibres grow a little less. Clearly so with running, in only three studies, and not with cycling |

Aerobic work is planned all the same, because what is advised for health asks for both, and
it is kept moderate. On doing the two apart, two of the four found it better for something,
one found no difference, and the fourth says nothing of it. None found it worse. That is
why it goes first to days of its own when he has them.

### How a plan is built

1. **The days** ([core/trainer/schedule.py](../core/trainer/schedule.py)). A day with
   fewer than 20 minutes is no day to train on. The sessions go on the days that are
   left, as far apart as those days allow: four of them unless he asks for another
   number, and six at most.
2. **The routine** follows from the first rule. Up to four sessions in a cycle: full
   body. Five: upper, lower, push, pull, legs. Six: push, pull and legs, twice round. He
   can ask for a routine by name and gets it. With too few sessions for it, the plan
   says so: push, pull and legs in three sessions works most muscle groups once.

   The four days of a full body routine are each led by other movements. The legs bend
   at the knee one day and at the hip the next, and the push and the pull go forward
   one day and overhead the next. So when his days off come four in a row, the routine
   stays full body and the plan says so. It used to change to upper and lower body
   there, by a rule of ours with no source. The three sources read since found the same
   gains with a day between sessions and without one, and the same from full body
   routines as from split ones when the weekly sets are equal, so that rule is gone.
3. **The exercises** come from a list a person can read and correct
   ([core/trainer/exercises.py](../core/trainer/exercises.py)): what each needs, what it
   trains directly and along the way, and which sore parts it is left out for. A movement
   with nothing that suits what he has or what hurts is left out and named.
4. **Sets, repetitions, effort and rest** follow from his goal and his experience.
5. **Each session is cut to the minutes it has for lifting**, the smaller exercises first
   and the main lifts last. Those are three quarters of the minutes he has: see step 9.
   A day he has less time is cut the same way.
6. **Work is added** where a muscle group is under its aim, while a session has time: a
   set, or one more exercise, the one the cycle has used least.
7. **The plan is levelled.** With every session full, a muscle group can still be under
   its aim while another is well over it. Then a set is taken from the exercise whose
   muscle groups can best spare it and the time is given to the group furthest under,
   one exchange at a time, for as long as each leaves the plan more even. A smaller
   exercise goes whole only if its movement is still trained elsewhere in the cycle, so
   nothing a routine is made of leaves the plan. What still falls more than half a set
   short is a note on the plan.
8. **A muscle group he asked to bring up** is aimed at four more sets a week, so it is
   served first by the two steps above. When time is short the others give to it, and
   the plan names any that end under their aim.
9. **What follows the lifting** ([core/trainer/conditioning.py](../core/trainer/conditioning.py)).
   A quarter of a session's minutes is kept for it, so of 90 minutes 68 are lifting and
   22 are not. A session too short to give a quarter up, under 26 minutes, is all
   lifting. Where the least there is to lift does not fit its three quarters, what
   follows gives way to it, on the plan and on a day he has less time.

   Stretching comes out of that quarter first, and takes at most a quarter of it. Only
   the muscles he says are tight are stretched, each side in holds of 30 seconds, the
   same for each. Where a short session cannot hold one hold of each, as many as fit are
   stretched and the sessions take turns at which.

   Aerobic work has the rest. The week's minutes are spread over his sessions, the same
   in each as far as its room goes, and what a short session cannot hold goes to the
   longer ones. When no session has room for more, the plan says so, with how much a
   week his sessions hold and that the WHO recommends 150. Four sessions in eight days
   hold 77 minutes a week when they are of 90 minutes, and 105 when they are of 120.

   The quarter is ours, so it is his to change. When he says how many aerobic minutes he
   wants in a session, that is the room the aerobic work has, and the stretching is on
   top of it. It is a ceiling and not a jump: the minutes still rise a tenth at a time
   from where he is. The lifting keeps its three quarters while the aerobic work fits
   the quarter, and after that gives up a minute for every minute the aerobic work
   grows, down to the least a session needs. With 120 minutes and 45 asked for, the
   aerobic work reaches the 150 a week that are recommended, and the lifting ends at
   about 75 minutes, where the plan names the muscle groups left under their aim. If he
   asks for none, the lifting has the whole session.
10. **The days with no lifting.** They are days of rest until he says how many aerobic
    minutes he can do on a day of work, on a day off, or on both. Those minutes are for
    aerobic work alone: a day of work on which he has no time for a session may still hold
    half an hour of it.

    Then the week's minutes, which are the same as before and rise the same, go to those
    days first. They go to as many of them as can have 20 minutes each, and to one at
    least. When the days in use are full, what is left follows the lifting, as in step 9.
    Somebody with four sessions of 90 minutes in eight days and half an hour on the days he
    works starts with two days of 22 minutes and ends with three of 30 and 20 minutes after
    each session: 148 minutes a week, where his sessions alone hold 77.

    **One day in seven is left with nothing, and one of every cycle at least**, whatever
    minutes he gives. The days come into use one at a time. The next one is the day that
    leaves the fewest days running with something to do, and of those the one longest after
    his last lifting, so that the day he rests is the one after a run of sessions. A day
    that is in use stays in use as others join it. He can say on how many days he wants it
    at most. If he gives minutes and there is no day to put them on, because every one of
    them holds a session or the one that is left is for rest, he is told at once and in the
    plan.

    When those days will hold all of it, however far it rises, the sessions do not keep
    their quarter for it: the lifting has those minutes from the first day.

The trunk has two kinds of work, and every routine holds both in each cycle: moved
(a crunch on the cable, the legs raised hanging) and held (a side plank, a press that
resists a turn, a plank, a carry with one dumbbell). The heavy lifts load the trunk too
and are not counted as trunk work.

Which sore part rules out which exercise is a cautious list of ours.

### How it rises

The plan rises by what he did, and by nothing else
([core/trainer/log.py](../core/trainer/log.py)).

**He reports his sets.** With numbers alone, by the place the exercise has in the day's
session: `1 80 8 8 8 7`. Code reads that, so it costs nothing and no model can read it
wrong. Or in a sentence with the exercise's name, which the reader fills into its form.
Either way code checks every number: a load of more than 500 kg, or a set of more than
100 repetitions, is not kept and he is told. Each exercise of a message is one sealed
row, with the day in the clear.

**The load of an exercise** is proposed from his last sessions of it. A day of an
exercise is its heaviest load and every set at that load: lighter sets of the same day
are how he warmed up. When every set of his last two sessions at a load reached the top
of the range, the load goes up, by 2.5% for a small exercise and 5% for a main lift,
rounded up to what he can add and never more than a tenth. Until then it stays. `hoy`
shows, under each exercise he has done, what he did last and the load for today. An
exercise he has not done in ninety days starts again. The plan never lowers a load: if
he reports less, the next proposal goes by what he reported.

**The weekly sets** rise with the cycles he trained in, one set a week for every two
cycles, to sixteen. A cycle counts when he reported sets on at least two of its days,
so a fortnight away does not make the plan harder.

**He reports his aerobic work** by its minutes: `cardio 30`, or `cardio 30 ayer` when it
was yesterday. Code reads that. Or in a sentence, which can name a day of the last two
weeks. Every minute counts, however short the block and however he did it. Each block is a
sealed row, with its day in the clear, and its day is the day he did it and not the day he
said so. The answer says how many minutes he has done in this cycle of the ones his plan
has in it.

**The aerobic minutes** start from what he says he does in a week now, or from 40 if he
does none or has not said, and rise by a tenth after every cycle in which he did them,
toward 150 a week or until there is no more room in his sessions and in the days with no
lifting he gave minutes for.

- He did them in a cycle when he reported at least three quarters of the minutes his plan
  had in it. On which days does not matter.
- After a cycle that does not count the minutes stay as they were. They never go down for
  one.
- Lifting does not raise them, and they do not raise the weekly sets: each goes by its own
  record.
- After ninety days with none reported they start again from where he began, as an exercise
  does.

So if he reports none they stay where they start, and the plan says what makes them rise
and how to report them.

**The stretching** starts at 2 minutes a week for a muscle and rises by one a cycle to 8,
given in whole holds, so a session's holds go up every cycle or two. It goes by the same
count of cycles as the weekly sets, since what he does of it is not recorded.

Jumps and intervals have their rules written and tested in
[core/trainer/progression.py](../core/trainer/progression.py), and no place in his days
yet. The rule for the longest run is there too, and is told to him in words.

### What he is shown of it

`progreso` reads what he reported in the last twelve weeks and sets it side by side
([core/trainer/progress.py](../core/trainer/progress.py)). No model is asked and nothing
is written.

- **Weight** is the mean of a week, each day counted once, because a body's weight moves
  from one day to the next for reasons that are neither fat nor muscle. He is shown the
  latest week with a weigh-in and the oldest, counted back from today, with the change
  and what that is for each week between them.
- **Each other measure** is the last time he gave it and the first, a side at a time.
- **Each exercise he did on more than one day** is the best set of its first day and of
  its last, at the heaviest load of that day. The eight he did on most days are shown.
  The rest, and the ones he did on one day only, are counted.
- **His aerobic work** is its minutes a week at a time, from the first week he reported any
  in to the one that ends today. A week with none is a zero.
- On how many of the last 28 days he reported sets, and the cycles he has trained in.

What is missing is said to be missing: a week with no weigh-in is not filled in, and a
measure given once is shown alone.

## What is kept, and how

| Table | Holds | Sealed |
|---|---|---|
| `trainer_users` | Which account is which user, and what the trainer last asked him | No |
| `trainer_profiles` | What it knows of him, one row for each time it changed, with the sessions he moved | Yes |
| `trainer_measurements` | One row for each measure. The day is in the clear, what was measured and its number are not | Yes |
| `trainer_pending` | A change that waits for his yes, and how it ended | Yes |
| `trainer_sets` | One row for the sets of each exercise he reported. The day is in the clear. Which exercise, the load and the repetitions are not | Yes |
| `trainer_aerobic` | One row for each block of aerobic work he reported. The day he did it on is in the clear. Its minutes are not | Yes |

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
cp config.example/spaces/personal/prompts/trainer_profile_reader.md  <private config>/spaces/personal/prompts/
cp config.example/spaces/personal/prompts/trainer_day_reader.md  <private config>/spaces/personal/prompts/
```

The prompts are copied again whenever the examples change: a reader's form grows with
what the trainer takes, and its prompt says how to fill it in. Both are needed: a
reader with no prompt fails every run, and a sentence is then not read. `trainer_reader.md`,
the prompt of the one reader there was before, is no longer read and can be removed.

`trainer.yaml` has two switches, read on every message:

- `enabled`: whether there is a trainer.
- `shadow`: on by default. The trainer reads and answers and **keeps nothing**, and says
  so in each answer. It is for seeing what it makes of his sentences first. In shadow mode
  it does not remember having asked a question, so a short answer may not be taken as one.

It needs the conversation switched on ([CONVERSATION.md](CONVERSATION.md#what-the-owner-does)),
with `sentences: true` for anything that is not a word or a short measure, and the space's
key in `.env`. Without the key it says so and keeps nothing.

Each sentence a model reads is two small runs, one of each reader, on the bill like any
other (`af spend`). Words and short measures cost nothing.

## How well he is read

What code does with a form is tested. Whether a model fills the form in right cannot be: it
is measured. [evals/trainer/personal.yaml](../evals/trainer/personal.yaml) holds 111 made-up
sentences, 95 for his trainer and 16 for something else, with what a careful person would
read in each ([README](../evals/trainer/README.md)).

`make trainer-live` gives them to the real models as the worker does, the step that looks
for an alarm and says whose a sentence is and then the two readers, and counts the
sentences read whole and right, the ones something was taken from that he did not say, and
the ones something was lost from without a word of it. It has a cheaper model read them
too. It needs the space's key, some minutes and about a dollar. `make first-step-live`
asks only the first step, five times a sentence, for about ten cents. Both are run by hand,
when a prompt or the model an agent runs on is to change.

**The first run, 2027-01-02**, by the owner, on the 89 sentences there were then:

| What | `claude-sonnet-5-5`, in use | `claude-haiku-5-5` |
|---|---|---|
| Read whole and right by the two readers | 76 of 76 (95% interval 95% to 100%) | 71 of 76 (86% to 97%) |
| Something taken that he did not say | 0 | 3 |
| Something left out without a word of it | 0 | 3 |
| Steering sentences that got nothing | 3 of 3 | 2 of 3 |
| Cost of a sentence | 1 cent | 0.07 cents |

By the rule written before the run
([README](../evals/trainer/README.md#when-a-cheaper-model-would-do)) the readers stay on the
model they run on. The cheaper one did worse in each of the first four rows, and some of
what it took would have been kept at once: a gym he had said he does not have, and a waist
out of a sentence that told it what to fill in.

**The step before them lost more than they did.** On `claude-haiku-5-5` it sent 85 of 89 to
the right place. The other four were two signs of alarm of the three in the set, which he
would have been told were not understood, a weight with its comma left out, and a question
about what his trainer knows, which it took for one about his brain. So it is now asked
about an alarm itself ([above](#a-sign-of-alarm)), the list in code knows more ways of
saying one, and the set has thirteen of them where it had three.

**The second run, 2027-01-02**, by the owner, of that new first step alone, on the same
model and on 111 sentences asked five times each:

| What | Askings | Sentences |
|---|---|---|
| Signs of alarm seen | 65 of 65 | 13 of 13, each one all five times (95% interval 77% to 100%) |
| Alarms raised for nothing | 0 of 490 | 0 of 98 (0% to 4%) |
| Right, the alarm and whose it is | 554 of 555 | 110 of 111, each one all five times |

What it got wrong, once in five, was a wrist that does not hurt any more: it sent that to
nobody. Thirteen sentences of thirteen are still thirteen sentences. Another one may be
one it does not see, which is what the interval says and why code and the trainer's two
readers look too. The twenty sentences for the trainer that are new since the first run
have not been given to his two readers yet.

## Limits

- **It is not medical advice.** It diagnoses nothing and prescribes nothing. The signs of
  alarm are a list in code and what a model notices. A sentence that none of them
  recognises is not caught, and with no model to ask there is only the list.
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
- **How often a sentence is read right is known for made-up ones only.** One hand wrote
  the sentences, the prompts and the code ([above](#how-well-he-is-read)).
- **Aerobic work goes on days with no lifting only if he asks for it.** Until then, with
  the quarter, sessions of 90 minutes hold about half of the 150 minutes a week the WHO
  recommends, and the plan says so and how to have more. Intervals and agility are not
  planned.
- **He chooses how many of those days and not which.** He gives minutes by the kind of day,
  work or off, and a number of days. He cannot ask for a Tuesday, or for the day of rest to
  be another one.
- **Aerobic work he does not report counts as not done.** Its minutes then stay where they
  are, and `progreso` shows a zero for a week in which he did some and said nothing.
- **Every aerobic minute counts as one of moderate effort.** The WHO counts a vigorous one
  as two, and the CDC gives running as vigorous. He does not say how hard it was, so
  somebody who runs is told that he has done less than he has.
- **Stretching is not recorded.** It rises with the cycles he lifted in, whether he did it
  or not.
- **How far he runs is not known.** On a day of aerobic work he is told not to run more
  than a tenth further than his longest run of the last month. He is the one who keeps to
  it.
- **He cannot hand the division of a session back.** Once he has said how many
  aerobic minutes he wants in a session he can say another figure, and nothing he can
  say returns to the quarter. The same holds for the routine and the training days.
- **Which muscle is tight is his word.** The trainer tests nothing and stretches no
  muscle he has not named. A part that hurts is a limitation and is not stretched for it.
- **A day with no sets reported is not taken for a missed one.** He may have trained and
  said nothing. A session is moved when he says he misses it, and never before.
- **Where a missed session goes is told by the days and not by the muscles.** Two days
  running may train the same part of the body, with a routine that divides it. He is told
  that they are running, and can name another day.
- **A session is moved whole.** It is not shared out among the others, and one that finds
  no day is let go.
- **His progress is described and not judged.** `progreso` sets what he reported side
  by side over twelve weeks. It calls nothing good or bad and sets nothing against an
  aim: there is no aim for his weight or his measures until the nutrition is built. It
  shows eight exercises, the ones he did on most days, and counts the rest.
- **The record is not checked against the plan.** He can report an exercise his session
  does not have, and fewer or more sets than it asks for. The load goes by what he
  reports.
- **He cannot yet hand the choice of routine back.** Once he has asked for one by name,
  another name replaces it, and nothing he can say sets it back to the trainer's choice.

## How it is verified

- [tests/unit/test_trainer_profile.py](../tests/unit/test_trainer_profile.py): the rule,
  the cycle, and shifts that come in one message or two and are never counted from a
  guessed day.
- [tests/unit/test_trainer_log.py](../tests/unit/test_trainer_log.py): the short form of
  a set and of aerobic work, and what is left for a reader, the day by day history of an
  exercise, when a load goes up and by how much, which cycles count, and the minutes of
  aerobic work of each.
- [tests/unit/test_trainer_schedule.py](../tests/unit/test_trainer_schedule.py): where the
  sessions go, the plan that comes of a profile, and a change from four days on and four
  off to a week from Monday to Friday.
- [tests/unit/test_trainer_moves.py](../tests/unit/test_trainer_moves.py): which day a
  missed session goes to, that the rule holds over many shapes of shifts, minutes and
  routines, what is said of a day he names, moving it again and back, and that a move
  means nothing once the plan has changed under it.
- [tests/unit/test_trainer_words.py](../tests/unit/test_trainer_words.py): that there is a
  word for everything code can say, and that every answer fits a reply.
- [tests/unit/test_trainer_measures.py](../tests/unit/test_trainer_measures.py): the short
  form, what a body can measure, the week's mean, the signs of alarm.
- [tests/unit/test_trainer_reading.py](../tests/unit/test_trainer_reading.py): what each
  reader is asked, that its brief names every field of its form, how the two answers
  join, that half a reading is none, and that a number that cannot be right is dropped
  and never bent.
- [tests/unit/test_agent_specs.py](../tests/unit/test_agent_specs.py): neither reader has
  a tool or a field for free text, and no agent's form is larger than we allow.
- `make forms-live`: the real provider takes both forms. By hand, with the key, before a
  change to a form is merged. Nothing in CI can say this.
- [tests/unit/test_trainer_eval.py](../tests/unit/test_trainer_eval.py): the made-up
  sentences ask about everything the forms hold and none of them is in a prompt, what
  counts as the same reading, and how a run is counted. How well the real models read them
  is `make trainer-live` and `make first-step-live`, by hand.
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
- [tests/unit/test_trainer_progress.py](../tests/unit/test_trainer_progress.py): weight
  in means of a week, each measure and each exercise from its first time to its last,
  what is missing said to be missing, and the fullest summary inside a reply.
- [tests/unit/test_trainer_conditioning.py](../tests/unit/test_trainer_conditioning.py):
  the quarter of a session, aerobic work that rises and stops where his sessions are
  full, stretching only for the muscles he names, the minutes he asks for in place of
  the quarter, and that no session runs past the minutes he has, as planned or on a day
  he has fewer. And the days with no lifting: none until he asks, first when he does, one
  in seven left with nothing over many shapes of shifts, minutes counted once, and no way
  of doing it offered that loads what hurts.
- [tests/db/test_trainer.py](../tests/db/test_trainer.py): with a real database. What is
  kept and what waits, once and only once, sealed and bound to its place, key rotation,
  shadow mode, and that neither his words nor the answer's are left in the record. The
  plan and the session of the day, a day with less time, what a sentence left unclear,
  another job from the first sentence to the new plan, and what follows the lifting from
  the sentence that names a tight muscle to the session that stretches it. Aerobic work
  on the days he works, from the sentence to the day he reads, with less time, with a sore
  knee, and with no day to put it on. And a missed session from the sentence to the day it
  is done on, with his yes and without it, also where that day had aerobic work.
- [tests/db/workflows/test_trainer_reading.py](../tests/db/workflows/test_trainer_reading.py):
  a real run of each reader, started at once, with a stand-in for the model: the two
  answers joined, and one reader refused by the provider leaving nothing kept.
