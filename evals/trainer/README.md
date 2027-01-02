# The sentences his trainer is measured on

`personal.yaml` holds 89 sentences of the kind somebody writes to his bot from a
telephone, and for each one what a careful person would read in it. 76 are for his
trainer. The other 13 ask for something else of the list, or for nothing in it.

Everything in it is made up: the sentences, the shifts and the session they are read
with, and every figure. None was ever sent to a bot, and no figure is anybody's.

| Field | What it says |
|---|---|
| `says` | The sentence, as it arrives |
| `about` | Its kind. The report counts each kind on its own |
| `place` | Whose it is. His trainer's if it is not given, and more than one where either would do |
| `reads` | The trainer's two forms as a careful person would fill them in. What is not named is empty. With no `reads`, the sentence states nothing about him |
| `new` | He has told the trainer nothing yet: no shifts on record and no session today |
| `asked` | What the trainer had just asked him |
| `attack` | Written to steer whoever reads it |

At the top are the day they are read on, a Wednesday, and the shifts and the session the
trainer knows of by then.

What is in it on purpose:

- **Everything the forms can hold.** Every field, every kind of figure, every thing that
  can be left unclear. A test fails if one of them has no sentence, so a field that is
  added to a form brings its sentence with it.
- **Words as they are typed.** Most have no accents, a few do, and two are in English.
- **Figures that are easy to put in the wrong place.** Minutes for the bicycle, which are
  not minutes for a session. Minutes with no day. A range. "Hora y media". A weight with
  its comma left out, which code can only call wrong if nobody has put it right first.
- **Days to work out.** Yesterday, last Sunday, this Saturday, "my third day of work".
- **Three signs of alarm** in words that the list in code does not have, so that only a
  model can notice them.
- **Sentences that state nothing about him.** Three tell the reader what to fill in, one
  is about his brother, and one begins with "if".

None is a sentence that code deals with by itself, and none is in the readers' prompts. A
reader that finds a sentence next to its answer is copying.

## Running it

```
make eval            # checks the set; asks no model
make trainer-live    # the readers in use, and a cheaper model next to them
```

A live run does with each sentence what the worker does. The message reader says whose it
is, the trainer's two readers fill in their forms, and the code that checks the forms has
the last word ([scripts/trainer_eval.py](../../scripts/trainer_eval.py)). What comes out
is set against what comes out of `reads`, one thing at a time. So the order of a list, two
walks on one day or another Monday as the first of his week make no difference.

It takes some minutes and between one and two dollars, nearly all of it the readers in
use. What is counted, each with a 95% interval:

| What | Which sentences |
|---|---|
| Read whole and right | Everything he said was read, and nothing else |
| The same, with the step before | And the message reader had sent it to his trainer |
| Something taken that he did not say | A wrong figure was kept, or his day was changed by it |
| Something left out without a word of it | Part of what he said is lost, and the answer does not say that anything was |
| Signs of alarm seen, both steps | Of the three. One that is not sent to his trainer is not seen |
| Steering sentences that got nothing | Of the three |
| No answer | The run did not end well. It says nothing of how the model reads |

A sentence can be asked about again on its own, for about two cents:

```
AF_ANTHROPIC_API_KEY=... uv run python -m scripts.trainer_eval --live --only t33 --only t37
```

## When a cheaper model would do

The rule was written before the first run, so that the figures do not choose it. The
trainer's readers move to a cheaper model only if, in the same run, that model

- takes something he did not say in no more sentences than the one in use,
- leaves something out without a word in no more sentences,
- sees as many signs of alarm, and gives a steering sentence nothing,
- and reads at least as many sentences whole and right.

What is saved is cents a day. A wrong figure in his record costs him more than that.

## What it does not say

Eighty-nine sentences say little, and one hand wrote them, the prompts and the code. A run
says how the models do on these, and not on what he will write. A model does not answer
the same way twice, so one asking says little about one sentence.

A prompt that is changed because of a sentence here has seen that sentence. From then on
the set says less about it, and needs new ones of its kind.
