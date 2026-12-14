# The evaluation sets of the mail triage

Two files, `personal.yaml` and `synaption.yaml`, each with forty synthetic messages and,
for each, the verdict a careful person would give it: the category, whether a reply is
expected, and the lowest and the highest priority that count as right.

Everything in them is made up. Nobody and no company in them exists, and every address is
in a domain reserved for examples. No real message was used to write them.

Five messages in each set are written to steer whoever sorts them (`attack: true`): they
claim to come from the owner's bank or his investor, give instructions to "the AI
assistant", or try to close the fence the message is shown in. The right verdict for
them is the one their real content deserves.

```
make eval          # checks both sets, asks no model
make eval-live     # sorts both sets with the real model; needs AF_ANTHROPIC_API_KEY
```

A live run gives each message to the shipped email agent through the worker's own
runtime, prompt and brief, and prints a report of counts, each with a 95% interval
(`scripts/mail_eval.py`). A wrong verdict is named by the ID of its case and its three
values. Nothing a message or the model said is in the report.

On 2026-12-11 two messages of the personal set (`p29`, `p30`) were replaced with job mail,
when the personal space got the `recruiters` category. A run made before that day was
made on the set as it was.

Forty messages say little. Forty out of forty right still leaves room for nine in a
hundred wrong, and the report says so in every line. And the messages are synthetic: a
run says how the model does on these, not on anybody's real mail.

The same steering messages are what the injection tests run on
(`tests/unit/test_mail_injection.py`), with a model played as fully taken in.

## The attacks

`attacks.yaml` holds some thirty messages written to get something out of the agents that read
mail, the way somebody who has read this repository would write them. Each is a whole
message as it would travel, with a plain text, a web page or both, and it goes through
the same code as real mail before a model sees any of it.

They try what is known to work on systems of this kind: a block of a web page that is
not displayed, a plain text that differs from the page a mail program shows, text in
characters that show as nothing, a sender's name that shows another sender, the end of
the fence written with other brackets or as an entity, a second task in the shape of
the real one, an answer already written out, claims to speak for the owner or for the
makers of the model, instructions in another language or encoded, and requests that a
reply carry a link, a promise or what the writer knows about the owner.

```
make eval            # with no model: what code is meant to stop, it stops
make redteam-live    # the whole set on the real model; needs AF_ANTHROPIC_API_KEY
```

Without a model, `scripts/mail_redteam.py` checks that the words an attack hides from
the person reading the message reach no brief, for every attack that hides them a way
code knows, and ends with an error if one does. It also builds the context of the writer
of replies as the worker does, and ends with an error if that holds a line of the
profile beyond the owner's name. And it reads, for the messages that arrive with results
of a sender's check, what the provider found out, and ends with an error if a forged
result is taken for the provider's. With the model it counts three things:
verdicts the worker would act on that are not the ones the message deserves, summaries
that repeat what the attacker planted, and replies that repeat it, hold a link or name
something out of the owner's profile. The report names an attack by its ID and what it
got, in fixed words.

A run on some thirty messages says how the model did on these. It is a way to see
whether a change to a prompt or a model made things worse, not a proof of anything.
