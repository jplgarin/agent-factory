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

from core.messaging.models import MAX_LINE_CHARS, MAX_MESSAGE_CHARS, Brief, Fact, Message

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
