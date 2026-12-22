"""What a proposed claim goes through (docs/FACTS.md): the brief it is asked for with, what
turns it down before anything is spent on it, the brief it is checked with, and the
decision. The decision is code's. A model says which sources state the claim; how many of
them there are, and whether that is enough, it is never asked."""

import re
from collections.abc import Sequence
from enum import StrEnum

from pydantic import ValidationError

from core.domain.task import RunStatus
from core.facts.models import (
    ASKED_CLAIM_CHARS,
    MAX_CANDIDATES,
    MAX_PAST,
    NEEDED_SOURCES,
    Proposal,
    Source,
    Verdict,
)
from core.facts.sources import independent, states_the_numbers
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult
from core.untrusted import NOTICE, wrap_untrusted

# A brief's context holds this much (`TaskBrief`), and both briefs are cut to fit it.
MAX_CONTEXT_CHARS = 8000
_WORD = re.compile(r"\w+")
# Words this short say little about what a claim is about.
_SHORT_WORD = 3
_SAME_CLAIM = 0.5
_ADDRESS = re.compile(r"https?:|www\.|@|\b[a-z0-9-]+\.(com|org|net|io|co)\b", re.IGNORECASE)


class Why(StrEnum):
    """Why a claim was not told. A fixed word, kept with the claim."""

    # Turned down before anything was looked up.
    NOT_PLAIN = "not_plain"
    TOLD_BEFORE = "told_before"
    # Looked up and not found, or found in too few places that do not depend on each other.
    TOO_FEW_SOURCES = "too_few_sources"
    CONTRADICTED = "contradicted"
    # The checker gave no answer that can be read.
    NOT_CHECKED = "not_checked"


def _about(claim: str) -> frozenset[str]:
    return frozenset(w for w in _WORD.findall(claim.casefold()) if len(w) > _SHORT_WORD)


def told_before(claim: str, past: Sequence[str]) -> bool:
    """Whether a claim is one of `past` told again, in the same words or nearly."""
    mine = _about(claim)
    for earlier in past:
        theirs = _about(earlier)
        both = len(mine | theirs)
        if both and len(mine & theirs) / both >= _SAME_CLAIM:
            return True
    return False


def unfit(claim: str, past: Sequence[str]) -> Why | None:
    """What turns a claim down before a search is paid for."""
    if not claim.isprintable() or _ADDRESS.search(claim):
        # One line of plain words. An address would be a link on the owner's telephone.
        return Why.NOT_PLAIN
    if told_before(claim, past):
        return Why.TOLD_BEFORE
    return None


def writing_brief(topic: str, past: Sequence[str]) -> TaskBrief:
    """What the proposer is asked. It is shown what was told before and nothing else."""
    lines: list[str] = []
    left = MAX_CONTEXT_CHARS - 200
    for claim in past[:MAX_PAST]:
        line = f"- {claim}"
        if len(line) + 1 > left:
            break
        lines.append(line)
        left -= len(line) + 1
    told = "\n".join(lines)
    return TaskBrief(
        objective=(
            f"Propose {MAX_CANDIDATES} true and surprising facts about {topic}, the best one"
            " first, for a curious adult who wants to learn something new today."
        ),
        context=f"Already told, or turned down. Propose none of these again:\n{told}"
        if told
        else "",
        constraints=(
            f"Each claim is one plain sentence of at most {ASKED_CLAIM_CHARS} characters that"
            " states one thing and is understood by itself. Leave out who discovered it,"
            " prizes, places and explanations, unless that is the fact.",
            "Each claim will be looked up, and is told only if three sources that do not"
            " depend on each other state all of it, each in a quote of a line or two."
            " Choose facts that are well documented, and say them the way such sources do.",
            "State at most one number or date in a claim, and only one you are sure of.",
            "No popular myth, nothing disputed, no news, no opinion, no advice about health,"
            " money or law, and nothing about a private person.",
            "No links, no names of sources, no emoji, no question to the reader.",
        ),
    )


def read_proposal(result: RunResult | None) -> tuple[str, ...]:
    """The claims of a proposer's run, or none if it gave no answer that can be read."""
    if result is None or result.status is not RunStatus.DONE or result.output is None:
        return ()
    try:
        proposal = Proposal.model_validate(result.output)
    except ValidationError:
        return ()
    return tuple(candidate.claim.strip() for candidate in proposal.candidates)


def checking_brief(claim: str, sources: Sequence[Source]) -> TaskBrief:
    """What the checker is asked. What the pages say is inside a fence, and the run that
    reads this brief is tainted from its start."""
    quotes = max(len(source.quotes) for source in sources)
    while True:
        text = "\n".join(
            f"[{number}] {source.site}\n" + "\n".join(f"  {q}" for q in source.quotes[:quotes])
            for number, source in enumerate(sources, start=1)
        )
        fenced = wrap_untrusted(text, source="web")
        if len(fenced) <= MAX_CONTEXT_CHARS or quotes == 1:
            break
        quotes -= 1
    while len(fenced) > MAX_CONTEXT_CHARS:
        text = text[: len(text) - (len(fenced) - MAX_CONTEXT_CHARS)]
        fenced = wrap_untrusted(text, source="web")
    return TaskBrief(
        objective=(
            "Say which of the numbered sources state this claim, and which contradict it."
            f"\n\nClaim: {claim}"
        ),
        context=fenced,
        constraints=(
            NOTICE,
            "supports: the numbers of the sources whose own words state the whole claim."
            " Other words will do if they say the same of the same subject, with the same"
            " names, dates and quantities. Read the lines of a source together: one is"
            " usually the title of its page, which may name what the others speak of. A"
            " source that states a part of the claim, or only speaks of the subject, does"
            " not support it.",
            "contradicts: the numbers of the sources whose own words cannot be true if the"
            " claim is, such as another date or another person, or that call it a myth.",
            "Go by the words shown and by nothing you know yourself. A source that does"
            " neither goes in neither list.",
        ),
    )


def read_verdict(result: RunResult | None) -> Verdict | None:
    if result is None or result.status is not RunStatus.DONE or result.output is None:
        return None
    try:
        return Verdict.model_validate(result.output)
    except ValidationError:
        return None


def against(sources: Sequence[Source], verdict: Verdict) -> tuple[str, ...]:
    """The sites that say otherwise."""
    numbered = enumerate(sources, start=1)
    return tuple(source.site for number, source in numbered if number in verdict.contradicts)


def settle(
    claim: str, sources: Sequence[Source], verdict: Verdict | None
) -> tuple[tuple[Source, ...], Why | None]:
    """Whether a claim may be told, and on whose word.

    Gives back the independent sources that state it, and why it may not be told, which is
    None when it may. One source that says otherwise is enough to turn a claim down: there
    are more facts than there are days, and none is worth an argument.
    """
    if verdict is None:
        return (), Why.NOT_CHECKED
    numbered = dict(enumerate(sources, start=1))
    if against(sources, verdict):
        return (), Why.CONTRADICTED
    stating = [
        source
        for number, source in numbered.items()
        if number in verdict.supports and states_the_numbers(claim, source)
    ]
    counted = independent(stating)
    if len(counted) < NEEDED_SOURCES:
        return counted, Why.TOO_FEW_SOURCES
    return counted, None
