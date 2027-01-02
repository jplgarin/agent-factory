# Listening to the owner

The owner can write to his space's bot and be answered. He writes one word, and the
system answers from its own record: his mail so far today, the last news, the last closes
of the markets, what the agents cost, whether anything needs him.

Why it is built this way is in [ADR 0008](adr/0008-listening-to-the-owner.md). This page
is how it works.

## What it is not

It is not a way to make the system do things. Every word of the list reads and changes
nothing. Nothing is sent, filed, approved or deleted because of a message, and no agent
is started by one.

It is not a model that acts on what he writes. Code compares the whole message with a
list. A sentence can be read by a model if he switches that on ([below](#a-sentence)),
and that model can only name a word of the same list and say whether he tells of a sign of
alarm: there is nothing for a sentence to talk into anything.

And it is still not a public surface. The worker asks Telegram what was written and waits
on that request. Nothing calls this machine.

## Who is listened to

A bot can be written to by anybody who finds its name. One thing makes a message the
owner's (`core/messaging/inbound.py`):

- it is in a private chat with the bot, not a group and not a channel;
- the chat and the sender both carry the number that `messaging.yaml` names as where the
  space's messages go;
- the sender is not a bot.

Anything else is dropped. It is not answered, because an answer would tell a stranger
that somebody is there. It is not written down, because what a stranger writes is not
this system's to keep. The log says how many and nothing else.

What cannot be read counts as a stranger's: a message with no sender, a number that is
not a number, a field of the wrong kind.

## What can be asked for

One word, in English or Spanish, with or without a slash in front:

| Word | Also | What comes back |
|---|---|---|
| `mail` | `correo`, `email`, `inbox` | The day's mail so far, as the morning brief would say it |
| `news` | `noticias` | The last news that was told, with its links |
| `markets` | `mercados`, `bolsa` | The last closes that were told |
| `spend` | `gasto`, `cost` | What the agents cost today and this month, and the dearest of them |
| `status` | `estado` | What the schedules said today, and whether a mailbox needs him |
| `jobs` | `candidaturas`, `excel`, `applications` | The Excel report of his job applications, as a file, made now from the record ([below](#a-file)) |
| `trainer` | `entrenador`, and its own words: `hoy`, `plan`, `rutina`, `perfil`, `progreso`, `deshacer`, `sí`, `no` | The owner's trainer, which answers in Spanish ([TRAINER.md](TRAINER.md)) |
| `brain` | `cerebro` | What he told his agents to keep in mind, each line under its number, in Spanish ([BRAIN.md](BRAIN.md#seeing-it)) |
| `help` | `ayuda`, `/start` | This list |

An answer holds what the channel carries already and nothing more
([MESSAGING.md](MESSAGING.md#what-goes-in-a-message-and-what-does-not)), with one
exception that the owner switches on himself: [a file](#a-file). `news` and `markets`
answer from what was last told, whether or not those are being sent on their schedules:
asking is the owner's own act.

Nothing he wrote to the bot is repeated in an answer. What is said about a message that
is not acted on is fixed words. One answer holds lines of his own, and they are not words
he wrote here: `brain` shows the lines he typed at his terminal, each of which passed the
brain's rules before it was kept ([BRAIN.md](BRAIN.md#the-rules-a-line-passes)). It shows
them and acts on none.

Every one of these reads and changes nothing, **except the trainer**. What he tells it is
kept, in its own tables and under its own rule
([TRAINER.md](TRAINER.md#the-one-thing-that-is-new), [ADR 0009](adr/0009-the-trainer-writes.md)).

## A sentence

A word of the list is found by code. A whole sentence is not: "how did the markets do"
needs something that reads. If `conversation.yaml` says `sentences: true`, a message that
is not one of the words is given to a model, the `message_reader`
(`core/messaging/reading.py`).

- It answers a yes or no, whether he tells of a sign of alarm, and one word of the same
  list, or none. There is no room for anything else, and it holds no tool. So whatever a
  sentence says, the most it can come to is one of the things he could have asked for in a
  word, or the fixed words that tell him to get care.
- **A sign of alarm is answered at once**, whoever the sentence was for, with nobody else
  asked and whether or not there is a trainer
  ([TRAINER.md](TRAINER.md#a-sign-of-alarm)). What he wrote is emptied from the record.
- The sentence goes to it inside a fence, as mail does, in a run that is tainted from its
  start. It is sorted and not obeyed.
- It is asked only about his own fresh words: not a stranger's, not a forwarded message,
  not one that waited too long, not one that is too long.
- A word of the list never reaches it, so the words stay free and instant.
- If it names none, cannot be asked or takes too long, the message is not understood, as
  it would have been, and he is shown the list.
- It is an ordinary run of an agent: on the bill under its name (`af spend`), in the audit
  log, and stopped by `af pause message_reader`. It runs on the smallest model.

It is off until he writes it, because each sentence costs a little and is sent to the
model's provider. The agent needs its prompt, `prompts/message_reader.md`, copied from
`config.example/spaces/personal/prompts/`.

How often it is right is counted on made-up sentences, with `make first-step-live`
([TRAINER.md](TRAINER.md#how-well-he-is-read)). On the first run, on 2027-01-02, it sent 85
of 89 where they belong, and two of the four it did not were signs of alarm. It was not
asked about those then. Since it is, on the second run of the same day, it saw the thirteen
of a larger set all five times each was asked, raised none for nothing, and got one asking
of 555 wrong.

## A file

`jobs` is the one word that is answered with the whole of something and not with a few
lines about it. The report of his applications holds the names of companies, the roles,
the dates and his own notes, and a file sent through a bot is on the provider's servers
like everything else. So it is sent only if `conversation.yaml` says `files: true`, which
it does not until he writes it. While it is off he is told how to switch it on.

- It is made at that moment from the record, and written nowhere. So it is up to date even
  while he has the file of his folder open on his computer, which that file is not.
- His own cells, the notes and the name of the CV, are taken from the file of his folder as
  he last saved it. If that file cannot be read, they are left empty.
- Text out of mail is text in it, and no cell is a formula, as in the file of his folder
  ([JOB_TRACKER.md](JOB_TRACKER.md)).
- What the record keeps of it is its name and its size. Never what is in it.
- It still changes nothing: no file of his is written, and no application is touched.

## The path of one message

1. **Whose it is.** A stranger's is dropped here.
2. **Written down.** A row of `inbound_messages`, under Telegram's own number for the
   message, with its place in the day. Before anything is done about it.
3. **Judged**, by rules tried in a fixed order, and the first that fits is the answer:

   | Rule | What happens |
   |---|---|
   | It was written more than 15 minutes ago | Not acted on. One line says how many waited too long |
   | It was forwarded, or written through another bot | Told that only his own words are taken |
   | It is not words: a picture, a voice note, a file | Told that only words are read |
   | It is longer than 500 characters | Told that one word is enough |
   | It is one of the words | Answered |
   | Anything else | Told it was not understood, with the list |

4. **Answered once.** The answer is recorded in `outbound_messages` in the slot that is
   the message's place in its day, and a slot is said once. Then it is carried, under
   everything a brief is under.
5. **Closed**, with what became of it.

Telegram is told a message arrived only after step 2. Until then it gives the message
again, and after a restart it gives the last ones again in any case. A message that comes
back finds its row and is carried on from where the row says it is. So a worker that dies
anywhere on this path loses nothing and says nothing twice.

## Limits

- A hundred of the owner's messages are taken in any 24 hours. One more is written down
  and not answered. A cap in code and not a setting.
- An answer does not count against the twenty messages a day the schedules may send, and
  is not held by them. Writing to the bot cannot use up the morning's brief.
- One reader. Telegram lets one program ask for a bot's messages at a time.

## What the owner does

`spaces/<space>/conversation.yaml` of the private configuration:

```yaml
enabled: true
shadow: true
files: false     # whether a file may be sent when he asks for one
sentences: false # whether a model reads what is not one of the words
```

Without the file nothing written to the bot is read. It is read every time, so changing
it takes no restart, and within half a minute the worker listens or stops.

It starts in a shadow mode of its own. What he writes is read, the answer is built and
recorded, and nothing is sent. He reads what would have been answered with

```
af --space personal brief sent
```

where an answer shows as `reply`. With `shadow: false` the answers arrive on his
telephone.

Listening also needs the channel itself: `messaging.yaml` enabled, and the bot's token in
`.env` ([MESSAGING.md](MESSAGING.md#setting-it-up)).

## When the bot does not answer

The worker's log says what happened to each message in fixed words and never what it
said:

```
docker compose logs worker-personal | grep -E "owner_message|listening|messages_not"
```

| In the log | What it means |
|---|---|
| `owner_message_handled` with `said=sent` | It was answered |
| `said=shadow` | The conversation or the channel is in shadow mode |
| `owner_messages_too_old` | The machine was asleep or the worker was down when he wrote |
| `messages_not_the_owners` | It did not come from the account `messaging.yaml` names. Check `to` |
| `listening_refused` | Telegram will not give the messages: the token is wrong, or another program is reading this bot. If that program is not his, the token has leaked and a new one is made with `@BotFather` |
| nothing at all | `conversation.yaml` is missing or off, or the worker has no token |

## What is kept

His words to the bot, up to 500 characters each, and what became of each
([RETENTION.md](RETENTION.md)). Nothing of anybody else's.

The words of a message that was for the trainer are emptied once it is dealt with, and the
words of the trainer's answers are not kept at all: what he told it is sealed in the
trainer's own tables, and not a second time here in the clear
([TRAINER.md](TRAINER.md#what-is-kept-and-how)).

The words of the answer to `brain` are not kept either, for the same reason: his lines
are sealed in the brain's table and nowhere else ([BRAIN.md](BRAIN.md#what-is-kept-and-how)).

## What is left

- **Whoever writes from his account is taken for him.** His unlocked telephone in
  somebody's hand, or his Telegram account taken over. That gets them what the chat's
  history shows already and, with `files: true`, the report of his applications. With a brain switched on, it also gets them
  the lines of his brain, by one word. It is the reason nothing that changes anything can be
  asked for here, and Telegram's two-step verification is worth switching on.
- **Whoever holds the bot's token can read what he writes to the bot.** Commands, since
  that is all there is.
- **Telegram reads all of it**, as it reads the briefs.
