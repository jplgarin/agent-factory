# The news of the day

Once a day, or up to three times, the owner is told the news from the outlets he chose:
a few stories by section, each in an outlet's own headline, with the names of the outlets
that report it. This page says how it is made, what "who reports it" means here, and what
it does not mean.

No model writes a word of it. A model asked for the news of the day gives yesterday's, or
something that sounds like it. So the headlines are read from the feeds the outlets
publish, and a model is asked two things about them: which headlines of different outlets
are the same story, and which matter most. It answers with numbers, and code decides what
is told.

## What the owner does

Nothing is read until the owner says so. A file `news.yaml` next to `messaging.yaml`, in
the personal space's folder of the private configuration, names the outlets and switches
it on ([the example](../config.example/spaces/personal/news.yaml) lists every setting):

```yaml
enabled: true
shadow: true                 # gathered and recorded, and not sent
at: ["08:15"]                # London time, up to three
sections: [world, economy]   # in the order they are told
per_section: 2
outlets:                     # in your order
  - name: BBC News
    feeds:
      - {section: world, url: "https://feeds.bbci.co.uk/news/world/rss.xml"}
```

The grouper needs its prompt, `prompts/news_grouper.md`, copied from
`config.example/spaces/personal/prompts/`. The hours are read when the worker starts, so
changing them needs `docker compose restart worker-personal`;
everything else, outlets included, is read each time.

```
af --space personal news feeds     # how each feed answers now: try this first
af --space personal news           # what was told, and who reports each story
af --space personal news --items   # and every item that was grouped into a story
af --space personal news now       # tell it now, besides the day's own
```

It starts in a shadow mode of its own. The news leaves only when neither this file nor
`messaging.yaml` has `shadow: true`.

## How it is made

1. **Code reads the feeds**, the addresses of the file and no other.
2. **Code keeps what is news:** an article with a date, published in the last day and a
   half, whose headline is one plain line with no address in it. Something to watch or to
   hear is not an article. The first eight of each feed are taken, and nothing that was
   told before.
3. **The grouper says which items are the same event and which matter most**, an agent
   with no tools. It is shown the headlines, numbered, and answers with numbers.
4. **Code makes stories of the groups.** An outlet counts once however many items it has
   on a story, and outlets that print the same text count once between them. The words
   shown are one outlet's own: of the item the grouper named as saying what happened, or
   else of the outlet the owner put first. The story goes in the section
   most of its outlets file it under.
5. **Code chooses** for each section the stories most outlets report, up to
   `per_section` and twelve in all. Among equals those the grouper said matter go first,
   and among the rest each outlet is heard once before any is heard twice. A section with news always has
   one story. Past that, one that a single outlet reports and the grouper did not name is
   left out: a short brief is better than one filled up.

The message is the stories by section: the headline, the line the outlet puts under it if
there is one (the first paragraph of what the feed gives, and no more), and in brackets
the outlets that report it.

## What "who reports it" means

It means that many of the owner's own outlets carry the story. It does not mean the story
is true, and the message does not say so.

- Two outlets that each rewrite the same agency report count as two. Only the same words
  count as one.
- A story one outlet reports is told with that one name. It is not held back: in a
  section with one outlet every story is like that.
- What comes first is what most outlets report. Which of the rest matters is a model's
  opinion, from headlines alone. The first briefs went without one, and among stories a
  single outlet reported they told the price of a vet and the sale of winter coats.
- **The grouper can be wrong.** Two stories taken for one put a name in the brackets that
  did not report that headline. How often that happens has not been measured. Until it
  is, `af news --items` shows every item behind every story, and shadow mode is where it
  is read.

## What a feed can do to the owner

A headline is somebody else's words, and it is the one thing here that reaches the
telephone as it was written. What is done about that:

- A headline is shown as one plain line. Markup is taken out, and a headline or a line
  under it that holds an address is not shown at all. The channel sends plain text, so no
  character of it changes how the message reads.
- A headline and the names in the brackets can be tapped, and lead to the article on the
  outlet's own site. Which site that is comes from the feeds the owner's file names, and an
  address anywhere else is left out: whoever got a line into a feed would otherwise have a
  link of his own on the owner's telephone under a name he trusts. The links are said to
  Telegram beside the text, so no headline can make or change one, and Telegram shows the
  whole address before it opens it. The system itself opens none of them.
- The grouper reads the headlines inside a fence, in a run that is tainted from its
  start, with no tool and nobody to hand work to. Its answer is numbers: the worst a
  headline can do is talk it into a wrong group, which puts a wrong name in the brackets
  or hides one story behind another, or into calling it important, which puts it before
  others that a single outlet reports. A group too large to be one event is taken apart,
  and `af news --items` shows what is behind each story.
- The feeds are read over HTTPS, by code, with a client that holds no credential. A feed
  may send the reader on to another address of its own site and nowhere else. A document
  is read up to three megabytes, one that declares entities is refused before a parser
  sees it, and each feed has fifteen seconds.
- A feed that stops goes on answering with what it last held. So an item with no date is
  not news, and a feed whose newest item is old is shown as `stale`, not as working. One whose
  titles are the names of its sections is shown as `labels`, and nothing of it is told.

## What leaves the machine

A request to each feed's address, which tells the outlet that a reader at this machine's
address asked. The headlines go to the model's provider to be grouped. Nothing about the
owner is in either: the grouper is shown his name, languages and time zone and nothing
else.

## What it costs

Reading feeds costs nothing. A telling is one run of the grouper, three cents the
first time it ran, and none at all when there are fewer than two new items. It is on the owner's bill (`af spend`) as
`news_grouper`. `af pause news_grouper` stops that spending and not the news: it is told
with every item alone, and the record says it was not grouped.

## The feeds of the example

The example names eleven outlets. Their addresses were taken from the outlets' own pages
and from public lists of feeds. On 2026-12-23 they were tried from the owner's machine:
BBC News, the Financial Times, Al Jazeera, Bloomberg, CNBC, Nature and the Guardian
answered with news. The Economist is a weekly and the feeds of its sections had nothing
new, so the example reads its `latest` feed. That one, and those of El País and El Mundo,
answered later the same day. Science breaks its dates over several lines, which this
reader now takes. An outlet moves or closes a feed without telling anybody, so
`af news feeds` is the test, and it is the first thing to run after copying the file.
A feed that does not answer, answers with an error of its own, or gives a page in place of
its feed is asked once more a few seconds later. Nature did the last of these one afternoon.

Some outlets cannot be read this way at all. Reuters and the Associated Press closed
their public feeds, Agence France-Presse has none, CNN's still answer with stories
from 2024, and RTVE's with those of June 2022. Outlets that charge for their articles give
the headline and a line.

## The record

`news_briefs`, one row for each time of the day the news was due (migration `0027`). It
is written when the work begins, so a schedule that strikes twice tells one, and closed
once with the stories that were told, every item grouped into each, and how every feed
answered. An item that was part of a told story is not told again, whether its own words
were shown or not. What was sent, or would have been, is in `outbound_messages` as a
third kind of message, under the same rules as the brief
([MESSAGING.md](MESSAGING.md)).

A telling that was missed because the machine was off is made up for if it comes back
within four hours. After that it is left: the next one has newer news.

## Tests

| What | Where |
| --- | --- |
| Reading a feed's document, and what is refused | `tests/unit/test_news_rss.py` |
| What is kept, which items are one story, which are told | `tests/unit/test_news.py` |
| Where a feed may send the reader, sizes and failures | `tests/unit/test_http_feeds.py` |
| The file | `tests/unit/test_news_config.py` |
| What the command prints | `tests/unit/test_cli_news.py` |
| What the database holds a brief to | `tests/db/test_news.py` |
| The whole of it, with a headline that tries to be obeyed | `tests/db/workflows/test_news.py` |

## Left for later

- **Measuring the grouper.** A labelled set of headlines that are and are not one story,
  and a live run, as the triage and the job reader have. It also says whether a cheaper
  model does as well.
