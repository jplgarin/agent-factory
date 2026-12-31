# ADR 0010: The brain is the owner's own lines, kept one at a time

Status: accepted, 2026-12-31

## Context

What an agent is told about the owner, and how he wants things done, lives in two files
of his private configuration: `profile.yaml` and `preferences.yaml`
([MEMORY.md](../MEMORY.md#profile-preferences-and-prompts)). They work, and they have
four limits:

- Changing one means opening a file on the machine. It cannot be done from where he is.
- A line is not checked. A link or a key pasted into one goes into every prompt.
- Nothing says when a line was added, or that it was.
- It is all or nothing: an agent sees the whole profile or his name, whatever its job.

`memory_items` is not the answer either. It is recalled by likeness to the task, and what
an agent must go by has to be given every time, not when a search happens to find it.
Nothing writes there today.

The owner wants one place that holds what his agents know of him and how they are to
work, that he can see and change himself. That place decides what agents do, so the
question is who can write it and what a line can be.

## Decision

1. **An entry is one line of the owner's own words.** He types it. No model writes one,
   and nothing read out of a message, a page or a file becomes one.
2. **An entry says what it is and what it is for.** It is something true of him
   (`about`) or how he wants a thing done (`preference`), and it names the work it is
   for (`mail`, `mail_writing`, `facts`, `jobs`, `tasks`). A fact about him is kept only
   for the areas whose agents are shown his profile. The agents of the others are told
   his name and nothing more, and a test holds the two lists together.
3. **Code checks a line before it is kept**: one line, 280 characters at most, no
   character that does not show, no link, and none of the shapes of a key, a card or an
   account number that the check knows. Every refusal is one of a fixed list.
4. **What it says is sealed** with the space's key ([ADR 0005](0005-secret-encryption.md)),
   bound to its row. What it is and what it is for are in the clear, because an agent's
   entries will be picked by them.
5. **An entry is written once.** There is no editing: he takes one back and keeps
   another. An entry taken back is marked and is in nothing from then on, and the
   retention sweep deletes it 30 days later. That is the one way a row leaves. The
   worker's database role cannot delete a row or change what one says, and a trigger
   keeps the mark from being lifted or moved.
6. **A change is believed only under the gateway's order.** A worker changes the brain
   when a workflow tells it to, and Temporal asks nobody who they are. So the order is a
   row that only the space's gateway role can write, for a request that carried the
   space's token. It holds a hash over the whole request, stands for five minutes and is
   used once. It is the rule approvals and sends already follow.
7. **Every change is in the audit log**: which entry, what became of it, who asked and
   how. Never the line.
8. **It is shown to him**: `af brain` in a terminal, and the word `cerebro` to the bot,
   whose answer is carried and not written down.
9. **An entry is never a permission.** What an agent may do stays in code: its tools,
   its approvals, shadow mode, what it may send. A line of the brain can say how a reply
   should sound. It cannot grant a tool, lift an approval or switch anything on. This
   holds for every later delivery that gives the lines to an agent.
10. **It starts off**, in each space, until the owner's own file says otherwise.

11. **An agent is given the lines of its own work, by code, with its instructions**
    (added 2026-12-31, the second delivery). Its spec names its areas. The worker reads
    the lines when a run begins and puts them in the system part, under words that say
    whose they are, that they are no permission, and that they are not to be repeated.
    A fact about him goes only to an agent that is shown his profile. Why he kept a line
    goes to no agent. The record of the run names each line by id and hash.

The two agents of his mail are given their lines. The other areas are kept and read by
nobody yet, and the two files of the profile stay as they are. What comes next, and in
what order, is in [BRAIN.md](../BRAIN.md#what-comes-next).

## Alternatives considered

- **Leave it in the two files.** Nothing to build, and the four limits above stay.
- **Keep the lines in `memory_items`.** It is searched by likeness and its content is not
  sealed. What agents go by must not depend on a search.
- **Let a model write the entries** from what he says in conversation. Then what agents
  go by would be what a model chose to write, with a sentence from a channel in its
  context. His own words or nothing.
- **Text of any length.** A long text is where an instruction hides. One line can be
  read whole before it is kept, and whole again before it is taken back.
- **Editing an entry in place.** It would need versions to stay honest about what an
  agent was told on a given day. Taking back and keeping anew says the same with less.
- **Trust the workflow.** Simpler, and it would let anything that reaches Temporal plant
  a line in what agents obey. The order costs one small table.

## Consequences

- Whoever holds a space's gateway token can write its brain. That token can already hand
  a task to an agent and order a draft sent.
- Whoever writes from the owner's Telegram account can read his brain by asking for it,
  as they can read what `perfil` says of him ([ADR 0009](0009-the-trainer-writes.md)).
  They cannot change it: nothing is written through the bot.
- Losing the space's key now loses the brain too. Rotating it has one more step:
  `db.brain.rewrap_brain`.
- A line passes through the gateway and through Temporal's history in the clear, where
  it stays for 7 days like a brief. Sealing protects the copy that lasts.
- The check for secrets is a net. A password written as a plain word passes it.
- A line now reaches a model that reads mail a stranger wrote. The sorter's answer is a
  form that code reads, and goes to the owner. The writer's answer is a text meant for
  the stranger, so a line of its area could be repeated in a draft. It is given no fact
  about him, it is told not to quote his lines, and the draft goes nowhere without his
  `send`. Whether the real model holds to that is measured by `make redteam-live`, and
  had not been run when this was written.
- A line he writes badly makes an agent work badly, at once and for every message, until
  he takes it back.
- The answer to `cerebro` is the first answer that holds lines of the owner's. Until now
  nothing he wrote was repeated in one ([ADR 0008](0008-listening-to-the-owner.md)).
  These are not words he wrote to the bot: he typed each at his terminal, it passed the
  rules, and it is shown under its number and never acted on.

## How it is verified

[docs/BRAIN.md](../BRAIN.md#how-it-is-verified).
