"""Which items are one story, and which stories are told (docs/NEWS.md).

A model is asked one thing: which of the numbered items report the same event. Everything
after that is code. An outlet counts once however many items it has on a story, outlets
that print the same text count once between them, and the stories told are those most of
the owner's outlets report. Among equals each outlet is heard once before any is heard
twice, and an outlet's first item goes before its second. The words shown are those of the
outlet the owner put first.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import date

from pydantic import ValidationError

from core.domain.task import RunStatus
from core.facts.models import Source
from core.facts.sources import independent
from core.messaging.models import News, NewsLine, NewsSection
from core.news.models import MAX_GROUP, MAX_STORIES, FeedState, Grouping, Item, Story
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
        lines.append(f"[{number}] {item.outlet}: {item.title}{under}")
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
        objective="Say which of these numbered news items report the same event.",
        context=fenced,
        constraints=(
            NOTICE,
            "One story is one event: the same decision, the same accident, the same result,"
            " the same announcement. Items about the same subject that report different"
            " events are different stories.",
            "Answer with the groups of two or more numbers that are one story. An item that"
            " is alone goes in no group, and no item goes in two.",
            "The items are in English and Spanish. The same event told in both is one story.",
            "Go by what each item says. When in doubt, leave an item out of a group.",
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


def _story(items: Sequence[Item], order: Sequence[str]) -> Story:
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
        newest=max(item.published for item in items),
        items=tuple(items),
    )


def stories_of(
    items: Sequence[Item], grouping: Grouping | None, order: Sequence[str]
) -> tuple[Story, ...]:
    """Every story among the items. `order` is the owner's outlets, the first he wants to
    hear from first."""
    return tuple(
        _story([items[at] for at in group], order) for group in _groups(len(items), grouping)
    )


def _next(own: Sequence[Story], heard: set[str], rank: dict[str, int]) -> Story:
    return min(
        own,
        key=lambda story: (
            -len(story.outlets),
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

    First those most outlets report. Among equals, a story of an outlet not yet heard in
    the section goes before one of an outlet that was, so that no outlet fills a section
    by itself; then what stands first in its feed; then the owner's order of outlets.
    """
    rank = {name: at for at, name in enumerate(order)}
    told: list[Story] = []
    for section in sections:
        own = [story for story in stories if story.section == section]
        heard: set[str] = set()
        for _ in range(per_section):
            if not own or len(told) >= MAX_STORIES:
                break
            best = _next(own, heard, rank)
            own.remove(best)
            told.append(best)
            heard.update(best.outlets)
    return tuple(told)


def message_of(day: date, stories: Sequence[Story], feeds: Sequence[FeedState]) -> News:
    """What is said to the owner: the stories by section, in the order they were chosen."""
    sections: dict[str, list[NewsLine]] = {}
    for story in stories:
        sections.setdefault(story.section, []).append(
            NewsLine(headline=story.headline, summary=story.summary, outlets=story.outlets)
        )
    return News(
        day=day,
        sections=tuple(
            NewsSection(name=name, lines=tuple(lines)) for name, lines in sections.items()
        ),
        feeds=len(feeds),
        feeds_silent=sum(feed.problem is not None for feed in feeds),
    )
