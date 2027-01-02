# ADR 0008: Listening to the owner over Telegram

Status: accepted (2026-12-24)

## Context

Since M8 each space tells its owner things through a Telegram bot, and nothing is read
from it ([MESSAGING.md](../MESSAGING.md)). The owner wants to ask for things from his
telephone. PLAN left this as a decision of its own, with two conditions written down
before any of it was built: what arrives is untrusted data, and it is parsed by code into
a short fixed list of commands, never handed to a model with tools.

Three facts about the provider shape the decision:

- A bot can be written to by anybody who finds its name. What a message says about its
  sender is a number Telegram puts on it, and that number is the only thing that tells the
  owner from a stranger.
- Telegram gives a bot what was written to it in one of two ways. It calls an address the
  bot names (a webhook), or the bot asks for it (`getUpdates`) and waits on the request.
  It keeps what was not taken for 24 hours and gives it again until it is told it arrived.
- Only one reader can ask at a time. A second one gets `409 Conflict`.

## Decision

1. **The worker asks. Nothing calls it.** Each space's worker asks Telegram with
   `getUpdates` and waits on that request for up to 25 seconds. No address of this system
   is given to anybody and nothing listens on the internet (ADR 0007 stays whole). The
   request is made with the token that worker already holds, so no other process learns
   it.
2. **One thing makes a message the owner's.** It came from the account that
   `messaging.yaml` names as where the space's messages go, in that account's private
   chat with the bot, and its sender is not a bot. Both the chat's number and the sender's
   are compared. Anything else is dropped: no answer, no row, nothing of it in a log but a
   count. What cannot be read counts as a stranger's.
3. **Written down before anything is done.** Each message of the owner's is a row of
   `inbound_messages` under Telegram's own number for it and the moment it was written,
   which are unique together. The number alone is not enough: Telegram starts its numbers
   somewhere else after a week with no messages. The provider is
   told a message arrived only after its row exists. So the provider is the queue, the
   row is what makes a second delivery harmless, and no state is kept anywhere else.
4. **Code reads it, and nothing else does.** The whole message must be one of a short
   list of words, in English or Spanish. Nothing is looked for inside a sentence. No model
   reads what was written, so there is nothing to talk into anything.
5. **Every command reads and changes nothing**, and answers only with what the channel
   carries already: the mail as the brief has it, the news and the closes as they were
   told, what was spent, and the system's own words about itself. Nothing he wrote is
   repeated in an answer.
6. **An answer is said once.** A message's place in its day is the slot of its answer in
   `outbound_messages`, where a slot is said once. A message handled twice is answered
   once, and the answer goes through everything a brief goes through: the channel
   switched on, shadow mode, the record written before the provider is called.
7. **Old messages are not acted on.** A message written more than 15 minutes ago is
   recorded and not carried out, and the owner is told so in one line however many there
   were. A machine that slept does not wake up and do what was asked at lunch.
8. **A cap in code.** A hundred of the owner's messages are taken in any 24 hours. The
   hundred-and-first is recorded and not answered.
9. **Its own switch and its own shadow mode**, in `conversation.yaml`, off unless the
   owner turns it on. In shadow mode what he writes is read and the answer is recorded
   and not sent.
10. **A loop of the worker, not a workflow.** Listening holds no state that Temporal
    would have to keep: the queue is the provider's and the dedupe is the database's. A
    workflow that never ends would also have to stay the same through every change of
    this code. Work that is long, or that must survive a crash half done, stays a
    workflow, and a later command that is such work starts one from here.

## What this does not decide

- **Free sentences.** Understanding "how did the markets do" needs a model. If one is
  added, it reads the owner's words only, holds no tools, and answers with one of the
  commands of the list or with nothing. That is the same shape as every other agent
  here, and it gets its own evaluation set and its own shadow mode.
- **Anything that changes something.** Marking an application, sending a draft. A
  message from the owner's account is not the owner at his terminal: whoever holds his
  unlocked telephone, or takes over his Telegram account, writes as him. Approvals stay
  a terminal command until that is decided on its own.
- **Files.** Sending the applications report through the channel puts names out of his
  mail on somebody else's servers. It is his to decide.
- **WhatsApp.** It needs a webhook, which would be the first public surface of the whole
  system.

## Amendment, 2026-12-24: a file

The owner decided the question of files the same day: when he asks for the report of his
job applications, he wants the whole file. It is sent under these terms.

- Only if `conversation.yaml` says `files: true`. It is off by default, for the reason
  given above, and the second space decides for itself.
- Only when he asks, by the word `jobs`. No schedule sends a file.
- It is made from the record at that moment and written nowhere, so asking for it still
  changes nothing.
- The record keeps its name and its size, and nothing of what is in it.

What this adds to what whoever writes from his account can get is written in
[CONVERSATION.md](../CONVERSATION.md#what-is-left).

## Amendment, 2026-12-24: sentences

Built as "What this does not decide" said it would be. With `sentences: true` in
`conversation.yaml`, a message that is not a word of the list is read by an agent with no
tools, `message_reader`, whose whole answer is one word of that list or none. The words
themselves never reach it. The sentence is fenced and the run is tainted. It is off by
default, and a labelled set to measure it on is still to be made.

## Amendment, 2026-12-25: the trainer writes

Point 5 has one exception, decided in [ADR 0009](0009-the-trainer-writes.md): what the
owner tells his trainer may be written, in the trainer's own tables and nowhere else,
under a rule that code applies. Every other command still reads and changes nothing.

## Amendment, 2027-01-02: a sign of alarm

`message_reader` answers one thing more: whether the sentence tells of chest pain or
pressure, of fainting, or of not being able to breathe. A yes or no, and still no field
that takes words. The labelled set was made by then. On its first run, two such sentences
out of three would have been answered with "I did not understand that", because the agent
was asked only whose a sentence is and was not sure. Asked about it, it saw thirteen of
thirteen. A yes is answered by code with fixed words, whoever the sentence was for
([TRAINER.md](../TRAINER.md#a-sign-of-alarm)).

## Alternatives considered

- **A webhook.** Answers faster by a second and needs a public address, a certificate
  and a secret header checked on every call. It would be the only thing of this system
  on the internet, for a system with one user. Rejected.
- **A workflow that polls and continues as new.** Gives a single reader for free and a
  history of every poll. It also puts a run that never ends in front of every deployment,
  and the worker is one process per space already. Rejected for listening, kept for the
  work a command starts.
- **A model that reads every message.** Understands anything, costs money on every
  message, and makes what the owner types, or what somebody types as him, an input to a
  model. Not needed for a list of words. Left for later, as above.

## Consequences

- Whoever holds the bot's token can read what the owner writes to the bot and can take
  his messages before this system does. The second shows as a `409`, which is logged in
  words that name the danger. The first does not show. The token was already what lets
  somebody write to the owner as his assistant ([SECURITY.md](../SECURITY.md)).
- Telegram reads everything, as it did before.
- A message is answered within the time one request takes when the machine is awake, and
  not at all if it slept past 15 minutes.
- The owner's own words to the bot are kept in the database.

## How it is verified

`tests/unit/test_inbound.py` holds the rules and their order. `tests/unit/
test_telegram_channel.py` plays Telegram and holds what is asked of it and how each kind
of thing that can arrive is read. `tests/db/test_inbound.py` holds what the database
enforces whatever the code does. `tests/db/test_conversation.py` runs the loop against a
real database: a stranger, a message delivered twice, a worker that dies between the
answer and the record, shadow mode, and a provider that fails every way it can.
