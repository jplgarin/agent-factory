# ADR 0009: The trainer may write, in its own tables

Status: accepted, 2026-12-25

## Context

[ADR 0008](0008-listening-to-the-owner.md) let the owner write to the bot on one
condition: every command reads and changes nothing. That made the question of what an
attacker could do with his account, or with a sentence a model misreads, easy to answer:
nothing.

A personal trainer cannot live under that condition. It is told things and has to keep
them: a goal, a sore knee, a weight every morning. And what it is told is about a
person's body, which is the most sensitive thing this system holds after his mail.

So the condition has to be loosened, and the question is by how little.

## Decision

1. **One feature may write, into its own tables and nowhere else.** (A fifth table,
   for the sets he reports, was added on 2026-12-27 under the same rules: sealed,
   bound to its place, written once for each message, marked and never removed. A sixth,
   for his aerobic work, was added on 2027-01-01 under the same ones.) The trainer's code
   may import its own rules, its own tables, the sealing, and the request that starts a
   run of its reader. A test holds it to that list. No path leads from a message to mail,
   to sending, to memory or to any other table.
2. **Models read. They do not write and they do not decide.** The trainer's reader has no
   tools. (Since 2026-12-27 there are two readers, one for what lasts about him and one
   for his day, each with a smaller form and under the same rules: the provider refused
   the one form when it grew.) Its answer is a form with no field for free text. Code checks every number in
   it, applies the rule, and writes. So a sentence can at worst be turned into a wrong
   number or a wrong word of a fixed list, and never into text that is stored and later
   read back as the system's own.
3. **The rule is about direction.** What adds to what is known, or makes the trainer more
   careful, is kept at once. What replaces something he said, or takes a limit away, is
   shown to him and waits ten minutes for a `sí`. A misreading that makes the trainer
   more careful costs a correction. One that makes it less careful could cost an injury,
   so that one needs him. How long he has on a day, and how he likes to train (a routine
   by its name, on how many days, a muscle group to bring up), are kept at once every
   time they change: no limit of his hangs on them, and the plan he is shown is made
   from them the moment they do (added 2026-12-25, when the plan reached the bot, and
   the muscle group the day after).
4. **Nothing is removed.** Versions, not updates. A measure taken back is marked. The
   worker's database role has no delete on these tables and no update of what a row says.
5. **Every write names the message that caused it,** and that message's own row is the
   idempotency key. What ADR 0008 built to answer once now also writes once.
6. **What is kept is sealed** with the space's key ([ADR 0005](0005-secret-encryption.md)),
   bound to its row. This is the first use of that key for something that cannot be made
   again by asking a provider.
7. **It is not kept twice.** The words of a message that was for the trainer are emptied
   from `inbound_messages` once it is dealt with, and the words of the trainer's answers
   are not written to `outbound_messages`. A worker can empty his words and cannot
   rewrite them: a trigger refuses.
8. **A sign of alarm is answered by code, before anything else,** with fixed words and
   with nothing kept, whether or not the trainer is switched on. (Since 2027-01-02 the
   agent that says whose a sentence is looks for one too, and the answer to it is the
   same.)
9. **It starts off, and then in a shadow mode of its own** in which it answers and keeps
   nothing.

Everything else of ADR 0008 stands. Every other command still reads and changes nothing.

## Alternatives considered

- **A separate application.** It would have its own bot, database, sending and limits,
  and repeat what this system already does and tests. The trainer's rules are pure code
  with nothing of the owner in them, so they can be lifted out if it ever becomes a
  product.
- **Ask for a yes before every write.** Safest, and unusable: a weight every morning
  would take two messages. The direction rule asks only where a wrong reading could hurt.
- **Let the model call a tool that writes.** Then what is written would be what a model
  chose to write, with a sentence from a channel in its context. Here the model fills in
  a form and has no tool to be talked into using.
- **Keep the words encrypted in `inbound_messages` instead of emptying them.** It would
  keep a second copy of what the trainer's tables already hold, to no use.
- **Database isolation between users now.** There is one user. It is the first thing to
  build before there are two, and it is named as not built.

## Consequences

- An attacker with the owner's Telegram account can now do something: add a false measure
  or change the trainer's profile. Both are visible and undone. He still cannot read or
  send mail, and cannot read what the trainer keeps except what `perfil` says and the
  plan that is made from it.
- Losing `AF_KEK_PERSONAL` now loses data. The runbook says so.
- Rotating that key has one more step: `db.trainer.rewrap_trainer`.
- The reader's form may hold few optional fields and few that may be empty: the provider
  that holds a model to a form limits both. Every field is required, and a test counts
  the ones that may be empty.

## How it is verified

[docs/TRAINER.md](../TRAINER.md#how-it-is-verified).
