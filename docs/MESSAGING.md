# Telling the owner things

The system has one way of reaching its owner when he is not at his terminal: a channel
per space, which today is a Telegram bot and tomorrow can be WhatsApp as well. The first
thing it says is the morning brief, a few lines about what his mail did while he slept.

This is the spine of everything that is to come. News, markets, a fact a day, a plan for
the week: each of those is a producer of content and all of them leave through here.

## What it is not

It is not a tool. No agent has one that reaches the channel, it is not in the catalog,
and there is nothing for the policy engine to deny. A run that has read somebody else's
mail cannot write to the owner however it is talked into trying, because there is nothing
to call. This is the same shape as sending mail, which no agent can do either.

It is also not a conversation yet. Nothing is read from Telegram, there is no webhook, and
the system has no public surface. Reading what the owner writes is a later part and comes
with its own ADR, because a public endpoint is a decision and not a feature.

## What goes in a message, and what does not

The brief is counts and the system's own words:

```
Mail of 2026-12-21.
Sorted 12. Waiting for your reply 3. Urgent 1.

For you:
- personal_gmail: needs authorising
- 2 verdicts left for you

The whole of it: af digest
```

There is no address in it, no subject, no summary a model wrote, nothing anybody sent
him. Whoever carries the message learns that the owner had mail and nothing about who
wrote it or what it said. That is deliberate: a brief leaves his machine for somebody
else's, and what it carries is the one thing nobody else gets to decide afterwards.

A message to a bot is not end to end encrypted, on Telegram or on WhatsApp. Telegram can
read what passes through its bots, and Meta's own documentation says the Cloud API
decrypts each message when it arrives and keeps it for up to thirty days. So what is in
the message is the only control there is, and it is used.

The one thing of his the brief does carry is the name he gave a mailbox in his own
configuration, because "a mailbox needs you" without the name is of no use to him.

## A brief is data, not text

`core/messaging/models.py` holds a `Brief`: a day, three counts, and a few short lines
about what needs him. It is not a string.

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
| The day's limit | At most `MAX_A_DAY` messages actually leave a space in a day, counted back from now. A cap in code and not a setting: it is there for the day something goes wrong, and a setting would be wrong on that day too |

## When nobody knows whether it arrived

The row is written before the provider is called and finished after it answered. So an
attempt left without an outcome is one whose end nobody knows: the worker died between
the call and the record.

Such an attempt is closed as `outcome_unknown` and **never carried out again**. Sending is
not something to do twice on a guess, and the owner would rather miss one morning than
get the same thing twice and stop trusting what arrives. It is the same rule the tool
journal keeps for a tool that is not idempotent ([ORCHESTRATION.md](ORCHESTRATION.md)).

A provider that refused the message and one that could not be reached are told apart,
because they are acted on differently: a refusal will refuse the same message again, and
an unreachable provider may well take it in a minute.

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
5. A few days of shadow mode. Then `shadow: false` and `make up`.

A Telegram bot cannot write to somebody who has not written to it first. If the owner
never pressed Start in the chat, the provider refuses the message and says so, and the
refusal is on the record in those words.

## What is read when

`enabled` and `shadow` are read every time the activity runs, so switching the channel on,
or leaving shadow mode, works without restarting anything. The hour of the brief is read
when the worker starts, because that is what a schedule is made of: changing it takes a
`make up`.

## The record

`outbound_messages`, one row per thing the system set out to say (migration `0023`,
[DATABASE.md](DATABASE.md)). Row level security per space as everywhere else, and the
worker may write only the columns it needs: it can say what it set out to do and how it
ended, and it cannot change the day a message covers or move one to the other space.

Nothing of the message reaches a log. What is logged is the space, the channel and the
outcome in one word.
