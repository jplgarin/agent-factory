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

from dataclasses import dataclass
from datetime import date

from core.messaging.models import (
    MAX_LINE_CHARS,
    MAX_MESSAGE_CHARS,
    MAX_OUTLETS_NAMED,
    Brief,
    Document,
    Fact,
    MailLine,
    MarketLine,
    Markets,
    Message,
    News,
    NewsLine,
    Reply,
)

# What the template's holes are called, in the order the template names them. The
# template's own text is approved by the provider and is not in this repository: changing
# the order here without changing it there would fill the wrong holes.
TEMPLATE_HOLES = ("day", "sorted", "waiting", "urgent", "attention")
# What stands in the last hole when nothing needs him. A template hole may not be empty.
NOTHING_FOR_YOU = "nothing for you to do"


@dataclass(frozen=True, slots=True)
class Mark:
    """A part of a text that is not read as it stands, counted in characters."""

    start: int
    length: int
    # Where it leads when it is tapped. None for words that lead nowhere and must not be
    # made to: a channel turns whatever looks like an address into a link by itself, and
    # the site a stranger writes from is not one for the owner to open.
    url: str | None


@dataclass(frozen=True, slots=True)
class Written:
    text: str
    marks: tuple[Mark, ...] = ()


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


def written(message: Message) -> Written:
    """A message written freely, for a channel that takes line breaks, and what of it a
    channel that can do so lets the owner tap."""
    if isinstance(message, News):
        return _written_news(message)
    if isinstance(message, Fact):
        return Written(text=_written_fact(message))
    if isinstance(message, Markets):
        return Written(text=_written_markets(message))
    if isinstance(message, Reply):
        return Written(text=_written_reply(message))
    if isinstance(message, Document):
        return Written(text=_written_document(message))
    return _written_brief(message)


def written_message(message: Message) -> str:
    """The words alone, which is what the record keeps."""
    return written(message).text


def _written_reply(reply: Reply) -> str:
    lines = (one_line(line) for line in reply.lines)
    return "\n".join(line for line in lines if line)[:MAX_MESSAGE_CHARS]


def _written_document(document: Document) -> str:
    """What is said with a file, and what the record keeps of it: its name and its size.
    Never a word of what is in it."""
    lines = [line for line in (one_line(line) for line in document.lines) if line]
    size = max(1, round(len(document.content) / 1024))
    lines.append(f"[file] {document.filename}, {size} KB")
    return "\n".join(lines)[:MAX_MESSAGE_CHARS]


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


class _Page:
    """A text that is being written, and which parts of it are marked."""

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._length = 0
        self._marks: list[Mark] = []

    def write(self, text: str, url: str | None = None) -> None:
        if url is not None and text:
            self._marks.append(Mark(start=self._length, length=len(text), url=url))
        self._parts.append(text)
        self._length += len(text)

    def write_inert(self, text: str) -> None:
        """Words that no channel may turn into a link."""
        if text:
            self._marks.append(Mark(start=self._length, length=len(text), url=None))
        self.write(text)

    @property
    def length(self) -> int:
        return self._length

    @property
    def leads_somewhere(self) -> bool:
        return any(mark.url is not None for mark in self._marks)

    def written(self) -> Written:
        """The text as far as a message goes, without the marks it was cut in."""
        fits = [mark for mark in self._marks if mark.start + mark.length <= MAX_MESSAGE_CHARS]
        return Written(text="".join(self._parts)[:MAX_MESSAGE_CHARS], marks=tuple(fits))


def _write_story(page: _Page, line: NewsLine, *, summaries: bool) -> None:
    page.write("\n- ")
    page.write(one_line(line.headline, limit=len(line.headline)), line.link)
    if summaries and line.summary:
        page.write(f"\n  {one_line(line.summary, limit=len(line.summary))}")
    at = {link.outlet: link.url for link in line.links}
    page.write("\n  (")
    for number, outlet in enumerate(line.outlets[:MAX_OUTLETS_NAMED]):
        page.write(", " if number else "")
        page.write(one_line(outlet), at.get(outlet))
    if len(line.outlets) > MAX_OUTLETS_NAMED:
        page.write(f" and {len(line.outlets) - MAX_OUTLETS_NAMED} more")
    page.write(")")


def _news(news: News, *, summaries: bool) -> _Page:
    page = _Page()
    page.write(f"News of {news.day.isoformat()}.")
    for section in news.sections:
        page.write(f"\n\n{one_line(section.name).upper()}")
        for line in section.lines:
            _write_story(page, line, summaries=summaries)
    page.write("\n\nEach headline is the outlet's own. In brackets: who reports the story.")
    if page.leads_somewhere:
        page.write(" Tap a headline or an outlet to read it there.")
    if news.feeds_silent:
        page.write(f"\n{news.feeds_silent} of {news.feeds} feeds gave nothing: af news feeds")
    return page


def _written_news(news: News) -> Written:
    """With the line under each headline if the whole fits, and without if it does not."""
    whole = _news(news, summaries=True)
    if whole.length > MAX_MESSAGE_CHARS:
        whole = _news(news, summaries=False)
    return whole.written()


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


def _write_mail(page: _Page, heading: str, lines: tuple[MailLine, ...], count: int) -> None:
    if not lines:
        return
    page.write(f"\n\n{heading}:")
    for line in lines:
        page.write("\n- ")
        if line.name:
            page.write(f"{one_line(line.name)} (")
        page.write_inert(one_line(line.site) or "no readable address")
        if line.name:
            page.write(")")
        page.write(f", {one_line(line.kind)}" + (f", {line.at}" if line.at else ""))
    if count > len(lines):
        page.write(f"\n- and {count - len(lines)} more")


def _written_brief(brief: Brief) -> Written:
    page = _Page()
    page.write(
        f"Mail of {brief.day.isoformat()}.\n"
        f"Sorted {brief.sorted_today}."
        f" Waiting for your reply {brief.waiting_for_reply}."
        f" Urgent {brief.urgent}."
    )
    if brief.kinds:
        kinds = ", ".join(f"{one_line(one.kind)} {one.count}" for one in brief.kinds)
        page.write(f"\n\nBy kind: {kinds}.")
    _write_mail(page, "Urgent", brief.urgent_from, brief.urgent)
    _write_mail(page, "Waiting for your reply", brief.waiting_from, brief.waiting_for_reply)
    attention = _attention(brief)
    if attention:
        page.write("\n\nFor you:")
        page.write("".join(f"\n- {line}" for line in attention))
    page.write("\n\nThe whole of it: af digest")
    return page.written()
