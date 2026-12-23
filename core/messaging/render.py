"""A brief as each channel can carry it.

Two renderings of the same data, and one rule they share: the wording of what the owner
reads lives here and nowhere else, so that a channel added later says the same things.

The difference between them is not style, it is what the provider accepts. Telegram takes
a message written freely, with line breaks. WhatsApp, outside the day its owner last
wrote to it, takes a template whose fixed text was approved beforehand and whose holes may
hold no line break, no tab and no run of spaces: a value with one in it is refused by the
provider with the whole message. So the holes are squeezed by code before they are handed
over, and a value that cannot be squeezed to fit is cut.
"""

from datetime import date

from core.messaging.models import (
    MAX_LINE_CHARS,
    MAX_MESSAGE_CHARS,
    MAX_OUTLETS_NAMED,
    Brief,
    Fact,
    MarketLine,
    Markets,
    Message,
    News,
    NewsLine,
)

# What the template's holes are called, in the order the template names them. The
# template's own text is approved by the provider and is not in this repository: changing
# the order here without changing it there would fill the wrong holes.
TEMPLATE_HOLES = ("day", "sorted", "waiting", "urgent", "attention")
# What stands in the last hole when nothing needs him. A template hole may not be empty.
NOTHING_FOR_YOU = "nothing for you to do"


def one_line(text: str, limit: int = MAX_LINE_CHARS) -> str:
    """A value a template hole will take: one line, no run of spaces, cut to `limit`.

    Anything that is not printable becomes a space, which is what the holes of a template
    may not hold anyway, and what nobody can see the difference of.
    """
    seen = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(seen.split())[:limit].strip()


def _attention(brief: Brief) -> tuple[str, ...]:
    lines = tuple(one_line(line) for line in brief.attention if one_line(line))
    if brief.attention_left_out:
        return (*lines, f"and {brief.attention_left_out} more")
    return lines


def template_parameters(brief: Brief) -> tuple[str, ...]:
    """The holes of the approved template, in its order.

    What needs the owner is put into one hole, because a template has the holes it was
    approved with and no more. The whole of it is in the message a freely written channel
    carries.
    """
    attention = _attention(brief)
    return (
        brief.day.isoformat(),
        str(brief.sorted_today),
        str(brief.waiting_for_reply),
        str(brief.urgent),
        one_line("; ".join(attention)) if attention else NOTHING_FOR_YOU,
    )


def written_message(message: Message) -> str:
    """A message written freely, for a channel that takes line breaks."""
    if isinstance(message, Fact):
        return _written_fact(message)
    if isinstance(message, News):
        return _written_news(message)
    if isinstance(message, Markets):
        return _written_markets(message)
    return _written_brief(message)


def _written_fact(fact: Fact) -> str:
    topic = one_line(fact.topic)
    lines = [topic[:1].upper() + topic[1:], "", one_line(fact.claim, limit=len(fact.claim))]
    if fact.details:
        lines += ["", " ".join(one_line(one, limit=len(one)) for one in fact.details)]
    sites = ", ".join(fact.sites)
    if fact.sites_left_out:
        sites += f" and {fact.sites_left_out} more"
    # Not every site states every sentence, and the message does not say they do.
    said = "Each sentence is stated by three or more of" if fact.details else "Stated by"
    return "\n".join([*lines, "", f"{said}: {sites}"])[:MAX_MESSAGE_CHARS]


def _news_line(line: NewsLine, *, summaries: bool) -> list[str]:
    named = ", ".join(one_line(outlet) for outlet in line.outlets[:MAX_OUTLETS_NAMED])
    if len(line.outlets) > MAX_OUTLETS_NAMED:
        named += f" and {len(line.outlets) - MAX_OUTLETS_NAMED} more"
    lines = [f"- {one_line(line.headline, limit=len(line.headline))}"]
    if summaries and line.summary:
        lines.append(f"  {one_line(line.summary, limit=len(line.summary))}")
    return [*lines, f"  ({named})"]


def _news(news: News, *, summaries: bool) -> str:
    lines = [f"News of {news.day.isoformat()}."]
    for section in news.sections:
        lines += ["", one_line(section.name).upper()]
        for line in section.lines:
            lines += _news_line(line, summaries=summaries)
    lines += ["", "Each headline is the outlet's own. In brackets: who reports the story."]
    if news.feeds_silent:
        lines.append(f"{news.feeds_silent} of {news.feeds} feeds gave nothing: af news feeds")
    return "\n".join(lines)


def _written_news(news: News) -> str:
    """With the line under each headline if the whole fits, and without if it does not."""
    whole = _news(news, summaries=True)
    if len(whole) <= MAX_MESSAGE_CHARS:
        return whole
    return _news(news, summaries=False)[:MAX_MESSAGE_CHARS]


def market_line(line: MarketLine, day: date) -> str:
    """One close, with its day if it is not `day`."""
    unit = f" {one_line(line.unit)}" if line.unit else ""
    # Rounded first, so that what rounds to nothing is not written as minus nothing.
    change = round(line.change_pct, 2) or abs(line.change_pct) * 0
    said = f"{one_line(line.name)}: {line.value:,.{line.decimals}f}{unit} ({change:+.2f}%)"
    return said if line.day == day else f"{said}, close of {line.day.isoformat()}"


def _written_markets(markets: Markets) -> str:
    lines = [f"Markets, close of {markets.day.isoformat()}."]
    for section in markets.sections:
        lines += ["", one_line(section.name).upper()]
        lines += [market_line(line, markets.day) for line in section.lines]
    lines += ["", "Where each figure comes from:"]
    for origin in markets.origins:
        says = one_line(origin.says, limit=len(origin.says))
        lines.append(f"- {', '.join(one_line(name) for name in origin.names)}: {says}")
    if markets.left_out:
        lines += ["", f"Not told today: {', '.join(markets.left_out)}. Why: af markets"]
    return "\n".join(lines)[:MAX_MESSAGE_CHARS]


def _written_brief(brief: Brief) -> str:
    lines = [
        f"Mail of {brief.day.isoformat()}.",
        f"Sorted {brief.sorted_today}."
        f" Waiting for your reply {brief.waiting_for_reply}."
        f" Urgent {brief.urgent}.",
    ]
    attention = _attention(brief)
    if attention:
        lines.append("")
        lines.append("For you:")
        lines.extend(f"- {line}" for line in attention)
    lines.append("")
    lines.append("The whole of it: af digest")
    return "\n".join(lines)[:MAX_MESSAGE_CHARS]
