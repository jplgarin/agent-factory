# How the markets closed

From Tuesday to Saturday, in the morning, the owner is told how the markets closed the day
before: five indices, gold and oil, the main currencies and bitcoin, each with what it did
since the close before it, its day if that is another one, and where it comes from.

No model has any part in this. A model asked for a price gives one that sounds right. Every
figure is read by code from an address fixed in code, and one that its check does not bear
out is not told.

## What the owner does

Nothing is asked until the owner says so. A file `markets.yaml` next to `messaging.yaml`,
in the personal space's folder of the private configuration, switches it on
([the example](../config.example/spaces/personal/markets.yaml) lists every setting):

```yaml
enabled: true
shadow: true       # read and recorded, and not sent
at: "08:30"        # London time, from Tuesday to Saturday
show: [sp500, ibex35, gold, eurusd, bitcoin]   # everything there is, if left out
```

Three sources want a key, each from a free account. They go into `.env` and nowhere else,
and only the personal space's worker is given them:

| Key | For | Where |
| --- | --- | --- |
| `AF_EODHD_API_KEY_PERSONAL` | The indices and gold | eodhd.com |
| `AF_FRED_API_KEY_PERSONAL` | The official closes three of the indices are compared with | fredaccount.stlouisfed.org |
| `AF_EIA_API_KEY_PERSONAL` | Brent | eia.gov/opendata |

Without a key the rest is told, and the message says what was not. The hour and the keys
are read when the worker starts, so changing them needs `make up`; the rest of the file is
read each time.

```
af --space personal markets        # the figures, how each was checked, where to look it up
af --space personal markets now    # tell it now, besides the day's own: twice a day
```

It starts in a shadow mode of its own. It leaves only when neither this file nor
`messaging.yaml` has `shadow: true`.

## Where each figure comes from

| What | Told from | Checked against | What the owner reads |
| --- | --- | --- | --- |
| EUR/USD, EUR/GBP, and GBP/USD and USD/JPY worked out from them | European Central Bank | It is the reference | official |
| Brent, spot | US Energy Information Administration | It is the reference | official |
| S&P 500, Nasdaq Composite, Nikkei 225 | EODHD | FRED, of the Federal Reserve Bank of St. Louis, which publishes them with their owners' leave | the same close |
| IBEX 35, Euro Stoxx 50 | EODHD | Banco de España | not official, in line |
| Gold, spot | EODHD | National Bank of Poland | not official, in line |
| Bitcoin, at midnight UTC | Kraken | Coinbase | no official price exists |

EODHD is a company that sells market data. It is not an exchange, and nothing it says is
told on its word alone.

**The FTSE 100 is not here.** No free source that lets a program read it was found: its
owner publishes the values of a month's end, EODHD does not have it, and Banco de España
gives it once a week. A fund that follows it is another thing, and the owner chose to leave
it out.

## What a check is

- **The same close** (S&P 500, Nasdaq, Nikkei): the last two days that EODHD and FRED both
  have are the same to two hundredths of one per cent. A day only one of them has is not
  told yet, so if FRED is late the figure is of the day before and says so.
- **In line, an index** (IBEX 35, Euro Stoxx 50): Banco de España does not publish the
  value. It publishes what each index has gained since the year began, a day late. So what
  the index did between each of the last five days it has is worked out from both, and has
  to be the same to a tenth of a point. This proves the series up to that day. The last
  close is usually one day ahead of it, `af markets` says up to when it was checked, and a
  last day that moved more than a tenth is held back until it is.
- **In line, gold.** The National Bank of Poland publishes a price for a gram, in złoty,
  each working day, and does not say of which hour of which day. Turned into dollars an
  ounce it has to lie where gold traded on that day or the one before, give or take one and
  a half per cent. This tells a wrong unit, a wrong market or a stuck price from a right
  one. It does not prove the figure to the dollar.
- **Two markets** (bitcoin): the last two closes are within half a per cent.

What could not be checked is not told. An official figure that cannot be read is not
replaced by one that is not official. Nothing older than ten days is told.

Brent is usually published once a week, so most days its line has a day of its own.

## What is kept, and what may not be

What is told is kept: in the record, in the history of the workflow, on the telephone. FRED
lets a person read its figures for himself, and
[its terms](https://fred.stlouisfed.org/legal/terms/) do not let a program store them. So a
figure of FRED is read, compared in memory, and gone when the comparison ends: the three
indices are told from EODHD, and only "the same close" is written down. This is why reading
and deciding are one step of the workflow, whose steps are recorded. A test looks for FRED's
figures in all of it.

This product uses the FRED® API but is not endorsed or certified by the Federal Reserve
Bank of St. Louis.

The sources give their data for personal use. The figures are the owner's to read and not
to publish, so there is no real figure in this repository: those of the tests are invented.

## When it is told, and which day

The day told is the last working day that is over, in London and in UTC. A row a source has
of today is of a session that may still be going, and is not looked at. If nothing but
bitcoin closed on that day, there is no message, and the record says the markets were
closed. A morning missed because the machine was off is made up for within four hours.

## What a source can do to the owner

- What is taken of a document is days and numbers. No word of it reaches the message or the
  record: the names, the units and the sentences are this system's own.
- A number that is no price, a day that is no day, an XML that declares entities, or a file
  of Banco de España whose columns came to mean something else: each is passed over or
  refused, and never read as if nothing had changed.
- A source that is wrong moves a figure only if its check is wrong in the same way.
- Each source is asked over HTTPS, followed nowhere but to its own site, given twenty-five
  seconds and ten megabytes, and asked once more only if it answered as a site does that is
  having a bad moment.
- The keys go in the addresses, because the three sources want them there. So a document is
  asked for by a name, what comes back is the document or a fixed word, and no address
  reaches a log, the record or the history. The keys open price lists and nothing of the
  owner's.

## What it costs

No model, so nothing on the bill of `af spend`. EODHD's free plan answers twenty questions a
day. A look asks it six, which is why there are two a day by hand and no more.

## The record

`market_briefs`, one row for each time of the day (migration `0028`): the figures with the
day, the source, the check and how far it reaches, what was left out and why, and how each
document answered. What was sent, or would have been, is in `outbound_messages` as a fourth
kind of message ([MESSAGING.md](MESSAGING.md)).

## What was tried, and what was not yet

On 2026-12-23 the owner's machine read the five indices and gold from EODHD, FRED's three
series, the ECB, Banco de España, the National Bank of Poland, and Kraken's and Coinbase's
current prices. Three things are written from their documentation and have not been asked
yet from there: the EIA, whose key comes later, and the daily candles of Kraken and
Coinbase. Whether each check holds morning after morning is what shadow mode is for.

## Tests

| What | Where |
| --- | --- |
| Reading what each source answers, and what is refused | `tests/unit/test_markets_parse.py` |
| What is told, what is not, and the message | `tests/unit/test_markets.py` |
| The addresses, and that a key goes to its own source alone | `tests/unit/test_http_markets.py` |
| The file | `tests/unit/test_markets_config.py` |
| What the command prints | `tests/unit/test_cli_markets.py` |
| What the database holds a row to | `tests/db/test_markets.py` |
| The whole of it, and that FRED's figures are kept nowhere | `tests/db/workflows/test_markets.py` |

## Left for later

- **The FTSE 100**, when there is a source for it.
- **What moved most.** Which shares rose and fell is another question, with other sources.
- **Nothing here is advice**, and no order to buy or sell will ever go through this channel.
