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
