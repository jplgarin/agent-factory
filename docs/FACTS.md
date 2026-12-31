# Facts through the day

A few times a day the owner is told something worth knowing about art, motoring, cinema or
whatever subject comes next: a surprising fact and the story behind it. This page says how one is made, what "checked"
means here, and what it does not mean.

A model that is asked for a curiosity gives a good one. Some of them are wrong, and the
wrong ones sound exactly like the right ones, often better. So nothing a model proposes is
told because it proposed it. Each sentence is told if three sources that do not depend on
one another state it, and if none of the facts of an hour can be checked, that hour is
silent.

## What the owner does

Nothing is made until the owner says so. A file `facts.yaml` next to `messaging.yaml`, in
the personal space's folder of the private configuration, switches it on
([the example](../config.example/spaces/personal/facts.yaml) lists every setting):

```yaml
enabled: true
shadow: true                       # made, checked and recorded, and not sent
at: ["10:30", "14:00", "19:30"]    # London time, up to six
topics: [art, cinema, history]     # taken in turn; left out, eleven of them
```

The two agents need their prompts, `prompts/fact_writer.md` and `prompts/fact_checker.md`,
copied from `config.example/spaces/personal/prompts/`. The hours are read when the worker
starts, so changing them needs `docker compose restart worker-personal`: `make up` leaves
a worker running when nothing but this file changed. The rest is read each time. The
search runs with the key the agents already use. Web search is on for an organization unless somebody
switched it off in the provider's console.

```
af --space personal facts            # what was told, who states it, and what was dropped
af --space personal facts --quotes   # and what each site was found to say
af --space personal facts now        # make one more now
```

It starts in a shadow mode of its own. A fact leaves only when neither this file nor
`messaging.yaml` has `shadow: true`, so the morning brief can go out for real while the
facts are still being read here.

## How one is made

1. **The writer proposes** two facts about the day's next subject, each a claim and up to
   six details that give it depth ([below](#sentence-by-sentence)). It is an agent
   with no tools and it has read nothing: it answers from what it knows. It is shown what
   was told or dropped before, and of the owner only his name, languages and time zone,
   because what it writes is about to be sent to a search.
2. **Code turns down** what is not one plain line of words, what holds an address, and
   what was told or dropped before, before anything is paid for.
3. **The fact is looked up** on the web, once for all its sentences. A search brings
   addresses, code chooses up to ten pages of different sites, and their text is read.
   Code then picks out of each page the passages that speak of each sentence
   ([below](#what-is-read)).
4. **Code counts the sources** ([below](#what-counts-as-a-source)). Fewer than three, and
   the fact is dropped here.
5. **The checker reads the quotes**, an agent with no tools, and answers for each
   sentence with two lists of numbers: the sources that state all of it, and those that
   contradict it.
6. **Code decides,** sentence by sentence. Three or more independent sources that state
   it, each with the sentence's own figures in its own words, one of them a site that
   answers for what it writes, and none against: it may be told. A detail that falls short is left out. A claim that does takes its details with
   it, and the other fact is tried.

The message is the subject, the claim, the details that could be checked, and the names of
the sites that state them.

### Sentence by sentence

A fact is a claim and its details, each a sentence that states one thing and is checked by
itself. A sentence is checked whole: its date, its people and its figures have to be found
together, in three places. A story is not, because few pages tell all of the same story, and
one wrong detail would take the rest with it. It costs nothing more: one look at the web and
one answer of the checker settle all the sentences. One day a fact is seven of them and
another it is one.

**One thing means few words.** The writer was first asked for sentences of 160 characters
and held to 320. It wrote thirty words with three things in them: who was kidnapped, by
which movement, the day before which race, in which year. Every part was true and few
pages say all four in one passage, so of the first eight claims seven were dropped. A
sentence is now held to 24 words and two numbers by the form the writer answers with
(`core/facts/models.py`). One that breaks it is sent back once with the rule it broke, as
any answer is that does not fit its form, before any search is paid for.

Two things follow. Different sites may state different sentences, so the message says that
each is stated by three or more of the sites it names, and not that all of them state all
of it. And a detail may be missing, so the writer is asked for sentences that are
understood without the others.

### What is read

The pages themselves, and not what a search says of them. The first runs went by the quotes
the search gives with its answer, 150 characters each and often cut in the middle of a
sentence. Of a disaster that thirteen of the sites found had written about, one site could
be seen to state it.

- **Code chooses the pages:** one of each site, those that answer for what they write first
  (universities, governments, museums, encyclopedias, a few newspapers), ten at most. The
  order decides what is read and not what counts.
- **The provider reads them,** five in one request and the rest in another, and each
  request may read only the sites it was given. This machine opens no page and follows
  no link.
- **Code picks the passages,** the few lines that hold the most of a sentence's words and
  figures (`core/facts/excerpts.py`). No model chooses what the checker is shown. The title
  of the page goes with them, because a line often says "he" of the person the title names.

A figure a sentence gives as an estimate is stated by one close to it: "about 1,700" by
"1,746". One it gives as exact is not, and a year never is.

## What counts as a source

A model asked whether two sources are independent says yes. So it is not asked: these are
rules in code (`core/facts/sources.py`).

- The pages of one site are one source.
- Wikipedia, its sister projects and the sites that republish it are one source.
- Sites that use the same words are one source, whoever copied from whom. Copying carries
  over: if two sites each share their words with a third, the three are one.
- A site where anybody writes anything (forums, social networks, free blogs) is none.
- A source whose quotes do not hold a sentence's dates and quantities is no source for
  that sentence, whatever the checker says of it.

One source that says otherwise drops a sentence. There are more facts than days.

**One of the three answers for what it writes.** The first fact that passed was stated by
blogs, a shop that sells bulbs and a site about conspiracies. It was true. Three such
sites can also repeat one mistake, each in its own words, and nothing above would see it.
So among the sources counted for a sentence, one has to be a university, a public body
or a museum, by the kind of its address, or an encyclopedia, a learned society or a
newspaper of record, by name (`_FIRST` in `core/facts/sources.py`). Wikipedia is on the
list: anybody can write there, and what stays is watched and has to name where it comes
from. The same list decides which pages are read first. A sentence three sites state and
none of these does is left out as `no_solid_source`.

**What this does not see.** The list is a judgement written into code, and a site on it
can be wrong. Two newspapers that each wrote up the same mistaken press
release in their own words are two sources here. So are three encyclopedias that repeat an
old error. "Stated by three independent sites" is what is checked, and the message says
"Stated by" and not "True". The search also decides which pages are seen at all.

## What a page can do to the owner

Very little, and that is by the order of things and not by asking a model to be careful.

- Every sentence was written before any page was read, and is sent as it was, word for
  word. No title, quote or address of a page is ever in a message, only the names of
  sites, worked out by code from the addresses the search gave.
- What pages say goes to the checker alone, inside a fence, in a run that is tainted from
  its start. The checker has no tool and nobody to hand work to, and its answer is
  numbers: there is no field a page could put a sentence in.
- This system opens no page and follows no link. Searching and reading run on the
  provider's side, and only on the sites code chose, so a page cannot send the model that
  reads it anywhere else. Of the answer only the text of the pages is taken; whatever that
  model writes itself is dropped.

So the worst a page can do is lie well enough to be counted as one source of three.

## What leaves the machine

The sentences go to the model's provider, which searches for them. Nothing about the owner is
in them: neither agent is shown his profile, his memory or his mail.

## What it costs

Each fact told is one run of the writer, and for each of the two looked up a search and
usually one run of the checker. A search costs one cent for each time the provider
searches, two at most for a fact with all its sentences. Reading pages costs their
tokens and nothing else. All of it is on the owner's bill (`af spend`): the
two agents under their names, and the search as `fact_search`, a run of its own that code
makes and records like any other. `af pause fact_search` stops it.

On the first days it ran, a fact cost about thirteen cents: the writer, and for each fact
told nearly two looked up and checked.

Two things about the price were wrong until 2026-12-24, and both are held down by tests
now. The search and the reading are two requests, and the record added their tokens up
and priced them as one. A request over 100,000 tokens costs five times the rate, all of
it, so two requests of 60,000 were recorded as one of 120,000 at the dear rate, which is
not what the provider charges. Each request is now priced by itself. And ten pages in one
request could pass that mark for real, since the pages a request has read are part of its
prompt every time the model looks at them again. They are now read five at a time.

The writer and the checker may each spend twelve cents on a run. At five, an answer that
did not fit its form could be asked for again and had almost nothing left to be written
with, so a checker that was asked twice gave no answer and the claim was dropped for it.

Three things keep it bounded whatever goes wrong: two tries for each hour, five facts
a day asked for by hand, and twenty looked up in any twenty-four hours. A search that
failed for the provider's own reasons is made once more; it is not charged for. One that
was cut off may have been, and is not made again.

## The record

`facts`, one row for each time of the day one was due (migration `0024`). It is written
when the work begins, so a schedule that strikes twice makes one fact, and closed once. A
row that stays open is one whose making was cut off, and that hour is not tried again.
Every sentence of a told fact is kept in order with who states it, and those left out with
why (migration `0026`). The database holds a checked fact to its claim, and each sentence
that was told to at least three sources, whatever the code says. Claims that were dropped are kept with why, with every site that was
found and its words, and with which of them were counted (migration `0025`). A claim is
dropped more often than told, and this is how the owner sees whether it was rightly. None
is proposed again.

What was sent, or would have been, is in `outbound_messages` like the brief, under the
same rules: written down before the provider is called, and never sent twice on a guess
([MESSAGING.md](MESSAGING.md)). A message there is told apart by its kind, its day and its
slot in the day.

An hour that passes while the machine is asleep is not made up for.

## Tests

| What | Where |
| --- | --- |
| Sites, independence, figures, the decision, the briefs | `tests/unit/test_facts.py` |
| Which lines of a page are shown | `tests/unit/test_excerpts.py` |
| Which pages are read, what is taken from them, and the price | `tests/unit/test_web_search.py` |
| The file and the hours | `tests/unit/test_facts_config.py` |
| What the command prints | `tests/unit/test_cli_facts.py` |
| What the database holds a fact to | `tests/db/test_facts.py` |
| The whole of it, with a page that tries to be obeyed | `tests/db/workflows/test_facts.py` |

## Left for later

- **Measuring the checker.** How often the shipped checker calls a source a support when
  it is not is not known. It needs a labelled set of claims
  and quotes and a live run, as the triage and the job reader have. Until then the record
  of shadow mode, with every quote in it, is what the owner judges by.
- **News.** The same channel and the same counting, and a harder question: a claim about
  today has few independent sources, and most of them read the same agency.
