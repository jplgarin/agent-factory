# Telling the owner things

The system has one way of reaching its owner when he is not at his terminal: a channel
per space, which today is a Telegram bot and tomorrow can be WhatsApp as well. The first
thing it says is the morning brief, a few lines about what his mail did while he slept.

This is the spine of everything that is to come. The first producer beside the brief is a
few checked facts through the day ([FACTS.md](FACTS.md)), and the second is the news of
the day from the owner's own outlets ([NEWS.md](NEWS.md)). The third is how the markets
closed ([MARKETS.md](MARKETS.md)). A plan for the week will be another, and all of them
leave through here.

## What it is not

It is not a tool. No agent has one that reaches the channel, it is not in the catalog,
and there is nothing for the policy engine to deny. A run that has read somebody else's
mail cannot write to the owner however it is talked into trying, because there is nothing
to call. This is the same shape as sending mail, which no agent can do either.

What the owner writes to the bot can be read, if he switches that on
([CONVERSATION.md](CONVERSATION.md), [ADR 0008](adr/0008-listening-to-the-owner.md)).
It is still not a tool and still not a public surface: the worker asks Telegram what was
written, there is no webhook, and code compares what he wrote with a short list of words
that read and change nothing. An answer leaves through here like everything else.

## What goes in a message, and what does not

The brief is counts, the system's own words and, if the owner asks for it, who wrote the
mail that needs him:

```
Mail of 2026-12-21.
Sorted 12. Waiting for your reply 1. Urgent 2.

By kind: newsletters 6, jobs 3, notifications 2, finance 1.

Urgent:
- northbank.example, finance, 14:20
- Acme Talent (hiring.example), jobs, 09:05

Waiting for your reply:
- Alex (mail.example), personal, 18:40

For you:
- personal_icloud: needs authorising
- not sure how to sort: 2

The whole of it: af digest
```

There is no whole address in it, no subject, no summary a model wrote and no word of what
anybody sent him. That is deliberate: a brief leaves his machine for somebody else's, and
what it carries is the one thing nobody else gets to decide afterwards.

### Who wrote

The two lists of names are off unless `messaging.yaml` of the space says `senders: true`.
While they are off, whoever carries the message learns that the owner had mail and how much
of each kind. Once they are on, it also learns who wrote what is urgent or waits for a
reply, at most six of each. Each space decides for itself.

A sender writes his own name, and here it would arrive as the words of the owner's own
assistant. So it is not repeated as it was written (`core/mail/who.py`):

- The site is worked out by code from the address the message really came from. It is cut
  to the part somebody had to register, since what stands before it can say anything.
- The name keeps its letters and little else, and thirty characters of it. It holds no
  number to ring and no address to open. A name that shows another address than the real one
  is a disguise, and is left out.
- The site cannot be tapped. Telegram makes a link by itself of anything that looks like
  one, except in `code`, so the site is said as `code`. A tap copies it.

A name can still lie in letters: anybody can call himself a bank. The site beside it is what
to read.

A message to a bot is not end to end encrypted, on Telegram or on WhatsApp. Telegram can
read what passes through its bots, and Meta's own documentation says the Cloud API
decrypts each message when it arrives and keeps it for up to thirty days. So what is in
the message is the only control there is, and it is used.

One thing leaves through the channel that is not a few lines: the report of his job
applications, as a file, when he asks the bot for it and only if his own file says files
may be sent ([CONVERSATION.md](CONVERSATION.md#a-file)).

The one thing of his the brief does carry is the name he gave a mailbox in his own
configuration, because "a mailbox needs you" without the name is of no use to him.

## A brief is data, not text

`core/messaging/models.py` holds a `Brief`: a day, its counts, who wrote what
needs him if he asked for that, and a few short lines about the rest. It is not a string.

Two channels cannot take the same string. Telegram takes a message written freely, with
line breaks. WhatsApp, outside the day its owner last wrote to it, takes a template whose
fixed text was approved beforehand and whose holes may hold no line break, no tab and no
run of spaces. A brief built as text would have to be written again for the second
channel; built as data, `core/messaging/render.py` renders what each can carry, and
adding a channel is an adapter and nothing else.

## What stands between a schedule and a message

Four things, all of them in the worker's own code rather than in an adapter, so that a
second channel inherits every one of them.

| | |
|---|---|
| The channel is off | A space with no `messaging.yaml`, or one that says `enabled: false`, says nothing at all. There is no default: a channel is switched on by hand |
| Shadow mode | A channel that was just switched on records every message and carries none, the same as a mailbox does. `af brief sent` is how the owner reads what would have gone. He turns it off himself |
| One brief a day | `covers` with `kind` is unique in the space, so a schedule that starts twice says one thing once. The record holds that, not the schedule |
| The day's limit | At most `MAX_A_DAY` messages actually leave a space in a day, counted back from now. A cap in code and not a setting: it is there for the day something goes wrong, and a setting would be wrong on that day too. An answer to something the owner wrote is not counted and not held by it: those are bounded by how many of his messages a day takes |

## When nobody knows whether it arrived

The row is written before the provider is called and finished after it answered. So an
attempt left without an outcome is one whose end nobody knows: the worker died between
the call and the record.

Such an attempt is closed as `outcome_unknown` and **never carried out again**. Sending is
not something to do twice on a guess, and the owner would rather miss one morning than
get the same thing twice and stop trusting what arrives. It is the same rule the tool
journal keeps for a tool that is not idempotent ([ORCHESTRATION.md](ORCHESTRATION.md)).

The same word is used when the worker lived and the answer did not. How a send ended is
one of four things, and the adapter is where they are told apart
(`integrations/messaging/telegram.py`):

| | What happened | What it allows |
|---|---|---|
| `sent` | The provider said yes | |
| `refused` | The provider said no: the chat was never started, the token is not accepted, the token cannot even be put in an address | Nothing. It will say no again |
| `unreachable` | The request never left this machine, or the provider turned it away at the door (`429`, `503`). **Nothing was carried** | The same message could be tried again |
| `outcome_unknown` | The request left and no answer came back, the answer could not be read, or the provider broke while answering (`500`, `502`, `504`). **It may have arrived** | Nothing. Trying again could say it twice |

The line between the last two is the one that matters. A timeout while connecting and a
timeout while waiting for the answer look alike and are opposites: after the first the
message is still here, and after the second it may be on the owner's telephone. Calling
both unreachable would be guessing in the one direction that lets a message be said
twice, on the day somebody builds a retry on that word. Today no ending of a day is
retried, so this changes what the record says and nothing that is sent.

An adapter that fails in a way it did not foresee is closed as `outcome_unknown` at once,
since the provider may have been called by then. Only the kind of the error is logged:
its text is the adapter's, and an adapter holds a token.

### Two askers at the same moment

The owner asks for the brief at the instant the schedule is carrying it. The second
asker finds an attempt that was counted and has no end, which is exactly what a dead
worker leaves, so it writes the attempt off as `outcome_unknown` and sends nothing: no
message goes twice. That was true when it was written. Then the first attempt comes back
with a yes. It is the one attempt that called the provider, so it has the last word:
what it found out replaces the write-off, and the message counts against the day like
any other that left. It replaces a write-off and no other ending.

## What the owner does

```
af --space personal brief show
```

Builds today's brief and prints it. Nothing is recorded and nothing is carried: looking at
it is not saying it.

```
af --space personal brief sent
```

What the channel has done, the latest first, with the message as it was built. This is
how shadow mode is read.

```
af --space personal brief now
```

Says the brief as the morning schedule would, and the answer says what stopped it if
something did.

## Setting it up

1. A bot of its own for the space. On Telegram, `@BotFather`, `/newbot`, and it gives a
   token. One bot per space: a token one worker holds must not reach the other space,
   which is the same line the database roles and the model keys are drawn on.
2. The token into `.env` as `AF_TELEGRAM_TOKEN_<SPACE>`. It is a secret, it is given to
   that space's worker alone, and it is kept nowhere else. A worker without it has no
   channel to carry anything.
3. `spaces/<space>/messaging.yaml` of the private configuration: the channel, where the
   messages go, and the hour of the brief. The destination is not a secret, which is why
   it is here and not in `.env`.
4. `make up`, then `af brief now`, and read it with `af brief sent`.
5. A few days of shadow mode. Then `shadow: false`, and nothing to restart: it is read
   every time ([below](#what-is-read-when)).

A Telegram bot cannot write to somebody who has not written to it first. If the owner
never pressed Start in the chat, the provider refuses the message and says so, and the
refusal is on the record in those words.

## The token and the logs

Telegram wants the token in the path of the address, so the address of every request to
it is a secret. Three things keep it where it belongs:

- httpx writes a line per request with the address in it. That line is kept silent
  whatever log level is asked for (`apps/shared/logging.py`). It was silenced first for
  the noise; since this channel, the silence keeps a secret, and is not to be lifted to
  debug something.
- The logger's redactor knows the shape of a bot's token and masks it in any line that
  holds one, with the rest of the address left readable. That is the second line, for
  the day the first is changed.
- No error's text is passed on. The adapter answers in its own words, and an error it
  did not foresee is logged by its kind alone.

If the token is ever seen somewhere it should not be, `/revoke` in `@BotFather` gives a
new one and the old one stops working at once. Put the new one in `.env` and `make up`.

## What is read when

`enabled` and `shadow` are read every time the activity runs, so switching the channel on,
or leaving shadow mode, works without restarting anything. The hour of the brief is read
when the worker starts, because that is what a schedule is made of: changing it takes a
`make up`.

A brief that was missed while the machine slept is said when it wakes, if that is within
four hours of its hour. After that it is left, and `af brief now` says it.

## The record

`outbound_messages`, one row per thing the system set out to say (migration `0023`,
[DATABASE.md](DATABASE.md)). Row level security per space as everywhere else, and the
worker may write only the columns it needs: it can say what it set out to do and how it
ended, and it cannot change the day a message covers or move one to the other space.

Nothing of the message reaches a log. What is logged is the space, the channel and the
outcome in one word.
