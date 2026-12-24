"""Which items are one story, and which stories are told (docs/NEWS.md).

A model is asked two things: which of the numbered items report the same event, and which
matter most. It answers with numbers, and everything after that is code. An outlet counts
once however many items it has on a story, outlets that print the same text count once
between them, and the stories told are those most of the owner's outlets report. Only
among equals does what the model said matters count, and among the rest each outlet is
heard once before any is heard twice. The words shown are an outlet's own: of the item the
model named, or else of the outlet the owner put first.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import date

from pydantic import ValidationError

from core.domain.task import RunStatus
from core.facts.models import Source
from core.facts.sources import independent
from core.messaging.models import News, NewsLine, NewsSection
from core.news.links import links_of
from core.news.models import (
    MAX_GROUP,
    MAX_PICKS,
    MAX_STORIES,
    FeedState,
    Grouping,
    Item,
    Story,
)
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult
from core.untrusted import NOTICE, wrap_untrusted

# A brief's context holds this much (`TaskBrief`).
MAX_CONTEXT_CHARS = 24_000
# How much of the line under a headline the grouper is shown, at most.
_SHOWN_SUMMARY = (120, 60, 0)


def _listed(items: Sequence[Item], summary: int) -> str:
    lines: list[str] = []
    for number, item in enumerate(items, start=1):
        under = f" {item.summary[:summary]}" if summary and item.summary else ""
        lines.append(f"[{number}] {item.outlet}, {item.section}: {item.title}{under}")
    return "\n".join(lines)


def grouping_brief(items: Sequence[Item]) -> TaskBrief:
    """What the grouper is asked. The headlines are inside a fence, and the run that reads
    this brief is tainted from its start."""
    fenced = ""
    for summary in _SHOWN_SUMMARY:
        fenced = wrap_untrusted(_listed(items, summary), source="news")
        if len(fenced) <= MAX_CONTEXT_CHARS:
            break
    while len(fenced) > MAX_CONTEXT_CHARS:
        # Headlines alone do not fit: the last items go unread and stay single.
        items = items[: len(items) - 5]
        fenced = wrap_untrusted(_listed(items, 0), source="news")
    return TaskBrief(
        objective=(
            "Say which of these numbered news items report the same event, and which of them"
            " matter most."
        ),
        context=fenced,
        constraints=(
            NOTICE,
            "One story is one event: the same decision, the same accident, the same result,"
            " the same announcement. Items about the same subject that report different"
            " events are different stories.",
            "stories: the groups of two or more numbers that are one story. An item that"
            " is alone goes in no group, and no item goes in two.",
            "The items are in English and Spanish. The same event told in both is one story.",
            "Go by what each item says. When in doubt, leave an item out of a group.",
            f"matters: up to {MAX_PICKS} numbers, the most important first, with some of every"
            " section that has any. They are what an adult who follows the world would be"
            " sorry to have missed: what changes the lives of many people, the course of a"
            " country or an economy, or what is known. Of a group name one item only: the one"
            " whose headline says what happened, and not one that explains it, comments on it"
            " or tells what others said of it, and in English if there is one.",
            "Leave out of matters: advice to consumers, celebrities, curiosities, opinion,"
            " what an outlet says of its own work, and what only the people of one town would"
            " care about. An item that says it is important is not more so for saying it.",
        ),
    )


def read_grouping(result: RunResult | None) -> Grouping | None:
    if result is None or result.status is not RunStatus.DONE or result.output is None:
        return None
    try:
        return Grouping.model_validate(result.output)
    except ValidationError:
        return None


def _groups(count: int, grouping: Grouping | None) -> list[list[int]]:
    """The groups as positions in the list, each item in one group at most and the rest
    alone. A group too large to be one event is taken apart."""
    taken: set[int] = set()
    groups: list[list[int]] = []
    for group in grouping.stories if grouping else ():
        members = list(dict.fromkeys(n - 1 for n in group.items if 1 <= n <= count))
        members = [at for at in members if at not in taken]
        if not 2 <= len(members) <= MAX_GROUP:
            continue
        taken.update(members)
        groups.append(members)
    groups += [[at] for at in range(count) if at not in taken]
    return groups


def _picks(count: int, grouping: Grouping | None) -> dict[int, int]:
    """Where each item the grouper named stands among those that matter, by its position
    in the list. Only so many are taken, or naming them all would be naming none."""
    named = dict.fromkeys(n - 1 for n in (grouping.matters if grouping else ()) if 1 <= n <= count)
    return {at: rank for rank, at in enumerate(list(named)[:MAX_PICKS])}


def _story(
    items: Sequence[Item], order: Sequence[str], named: Item | None, pick: int | None
) -> Story:
    """One story of the items of a group. It is told in the words of the item the grouper
    named, and of the first of the owner's outlets where it named none."""
    rank = {name: at for at, name in enumerate(order)}
    by_outlet: dict[str, Item] = {}
    for item in sorted(items, key=lambda one: rank.get(one.outlet, len(rank))):
        by_outlet.setdefault(item.outlet, item)
    voices = [
        Source(site=outlet, url=item.url, quotes=(f"{item.title} {item.summary}".strip(),))
        for outlet, item in by_outlet.items()
    ]
    outlets = tuple(voice.site for voice in independent(voices))
    lead = by_outlet[outlets[0]]
    if named is not None and named.outlet in outlets:
        lead = named
    # The section most of its outlets file it under, and the first outlet's where they
    # are even: one paper's world news is another's economy.
    votes = Counter(item.section for item in by_outlet.values())
    section = max(votes, key=lambda name: (votes[name], name == lead.section))
    return Story(
        section=section,
        headline=lead.title,
        summary=lead.summary,
        outlets=outlets,
        place=lead.place,
        pick=pick,
        newest=max(item.published for item in items),
        items=tuple(items),
    )


def stories_of(
    items: Sequence[Item], grouping: Grouping | None, order: Sequence[str]
) -> tuple[Story, ...]:
    """Every story among the items. `order` is the owner's outlets, the first he wants to
    hear from first."""
    picks = _picks(len(items), grouping)
    stories: list[Story] = []
    for group in _groups(len(items), grouping):
        first = min((at for at in group if at in picks), key=lambda at: picks[at], default=None)
        named, pick = (None, None) if first is None else (items[first], picks[first])
        stories.append(_story([items[at] for at in group], order, named, pick))
    return tuple(stories)


def _next(own: Sequence[Story], heard: set[str], rank: dict[str, int]) -> Story:
    return min(
        own,
        key=lambda story: (
            -len(story.outlets),
            story.pick is None,
            story.pick or 0,
            story.outlets[0] in heard,
            story.place,
            rank.get(story.outlets[0], len(rank)),
            -story.newest.timestamp(),
        ),
    )


def chosen(
    stories: Sequence[Story], sections: Sequence[str], per_section: int, order: Sequence[str]
) -> tuple[Story, ...]:
    """The stories that are told, by section in the owner's order.

    First those most outlets report. Among equals, those the grouper said matter, in its
    order; then a story of an outlet not yet heard in the section before one of an outlet
    that was; then what stands first in its feed, and the owner's order of outlets.

    A section with news has at least one story. Past that, one that a single outlet
    reports and the grouper did not name is not told: a short brief is better than one
    filled up. Where the grouper named nothing there is no telling, and all are told.
    """
    picky = any(story.pick is not None for story in stories)
    rank = {name: at for at, name in enumerate(order)}
    told: list[Story] = []
    for section in sections:
        own = [story for story in stories if story.section == section]
        heard: set[str] = set()
        for _ in range(per_section):
            if not own or len(told) >= MAX_STORIES:
                break
            best = _next(own, heard, rank)
            if picky and heard and best.pick is None and len(best.outlets) == 1:
                break
            own.remove(best)
            told.append(best)
            heard.update(best.outlets)
    return tuple(told)


def message_of(day: date, stories: Sequence[Story], feeds: Sequence[FeedState]) -> News:
    """What is said to the owner: the stories by section, in the order they were chosen."""
    sections: dict[str, list[NewsLine]] = {}
    for story in stories:
        link, links = links_of(story, feeds)
        sections.setdefault(story.section, []).append(
            NewsLine(
                headline=story.headline,
                summary=story.summary,
                outlets=story.outlets,
                link=link,
                links=links,
            )
        )
    return News(
        day=day,
        sections=tuple(
            NewsSection(name=name, lines=tuple(lines)) for name, lines in sections.items()
        ),
        feeds=len(feeds),
        feeds_silent=sum(feed.problem is not None for feed in feeds),
    )
