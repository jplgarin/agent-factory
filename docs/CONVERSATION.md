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

It is not a model that reads what he writes. Code compares the whole message with a list.
A sentence is not understood, however it is put, and that is the point: there is nothing
for a sentence to talk into anything.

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
| `help` | `ayuda`, `/start` | This list |

An answer holds what the channel carries already and nothing more
([MESSAGING.md](MESSAGING.md#what-goes-in-a-message-and-what-does-not)), with one
exception that the owner switches on himself: [a file](#a-file). `news` and `markets`
answer from what was last told, whether or not those are being sent on their schedules:
asking is the owner's own act.

Nothing he wrote is repeated in an answer. What is said about a message that is not
acted on is fixed words.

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

## What is left

- **Whoever writes from his account is taken for him.** His unlocked telephone in
  somebody's hand, or his Telegram account taken over. That gets them what the chat's
  history shows already and, with `files: true`, the report of his applications. It is the reason nothing that changes anything can be
  asked for here, and Telegram's two-step verification is worth switching on.
- **Whoever holds the bot's token can read what he writes to the bot.** Commands, since
  that is all there is.
- **Telegram reads all of it**, as it reads the briefs.
