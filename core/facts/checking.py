"""What a proposed fact goes through (docs/FACTS.md): the brief it is asked for with, what
turns it down before anything is spent on it, the brief it is checked with, and the
decision. The decision is code's. A model says which sources state each sentence; how many
of them there are, and whether that is enough, it is never asked."""

import re
from collections.abc import Sequence
from enum import StrEnum

from pydantic import ValidationError

from core.domain.task import RunStatus
from core.facts.models import (
    ASKED_WORDS,
    MAX_CANDIDATES,
    MAX_DETAILS,
    MAX_PAST,
    NEEDED_SOURCES,
    Candidate,
    Judged,
    Proposal,
    Source,
    Verdict,
)
from core.facts.sources import answers_for_it, independent, states_the_numbers
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult
from core.untrusted import NOTICE, wrap_untrusted

# A brief's context holds this much (`TaskBrief`), and what the pages say is cut to it.
MAX_CONTEXT_CHARS = 24_000
# How much of what was told before the proposer is shown.
MAX_PAST_CHARS = 7800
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
    # Three state it, and none of them answers for what it writes.
    NO_SOLID_SOURCE = "no_solid_source"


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


def fit(candidate: Candidate, past: Sequence[str]) -> tuple[str, ...] | Why:
    """The sentences of a fact worth looking up, the claim first, or why there are none."""
    why = unfit(candidate.claim, past)
    if why is not None:
        return why
    kept = [candidate.claim]
    for detail in candidate.details:
        # The same thing said twice would be found twice and read twice.
        if unfit(detail, kept) is None:
            kept.append(detail)
    return tuple(kept)


def writing_brief(topic: str, past: Sequence[str]) -> TaskBrief:
    """What the proposer is asked. It is shown what was told before and nothing else."""
    lines: list[str] = []
    left = MAX_PAST_CHARS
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
            " first, for a curious adult who wants to learn something new today and to"
            " understand it."
        ),
        context=f"Already told, or turned down. Propose none of these again:\n{told}"
        if told
        else "",
        constraints=(
            "claim: the fact itself, in one short sentence that is understood by itself:"
            " who or what, and the one surprising thing that is true of it. Its year, its"
            " place and the people in it go in the details.",
            f"details: {MAX_DETAILS} sentences that give it depth, in the order they are"
            " told: how it came about, who was behind it, why it happens or how it works,"
            " what it changed, and what makes it stranger than it looks.",
            f"Each sentence states one thing in at most {ASKED_WORDS} words, with at most one"
            " number or date, and only one you are sure of. Two things joined by 'and', by"
            " 'which' or by a comma are two sentences: write them as two.",
            "Each sentence will be looked up by itself, and is told only if three sources"
            " that do not depend on each other state all of it, each in a passage of a few"
            " lines, and one of them is an encyclopedia, a university, a museum, a public"
            " body or a major newspaper. Choose a well documented subject, and what such"
            " sources would say of it.",
            "Any detail may be left out, so each is understood by whoever has read the claim"
            " and none of the others, and names what it speaks of. Together they still read"
            " as one text.",
            "No popular myth, nothing disputed, no news, no opinion, no advice about health,"
            " money or law, and nothing about a private person.",
            "No links, no names of sources, no emoji, no question to the reader.",
        ),
    )


def read_proposal(result: RunResult | None) -> tuple[Candidate, ...]:
    """The facts of a proposer's run, or none if it gave no answer that can be read."""
    if result is None or result.status is not RunStatus.DONE or result.output is None:
        return ()
    try:
        proposal = Proposal.model_validate(result.output)
    except ValidationError:
        return ()
    return tuple(
        Candidate(
            claim=one.claim.strip(),
            details=tuple(detail.strip() for detail in one.details if detail.strip()),
        )
        for one in proposal.candidates
    )


def numbered(statements: Sequence[str]) -> str:
    return "\n".join(f"{number}. {text}" for number, text in enumerate(statements, start=1))


def checking_brief(statements: Sequence[str], sources: Sequence[Source]) -> TaskBrief:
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
            "For each of these numbered sentences about one subject, say which of the"
            " numbered sources state it and which contradict it."
            f"\n\n{numbered(statements)}"
        ),
        context=fenced,
        constraints=(
            NOTICE,
            "Answer once for every sentence, with its number in statement. Judge each by"
            " itself; the first says what the others speak of.",
            "supports: the numbers of the sources whose own words state the whole sentence."
            " Other words will do if they say the same of the same subject, with the same"
            " names, dates and quantities. An exact figure states an estimate it is close"
            " to: 1,746 states about 1,700. Read the lines of a source together: one is"
            " usually the title of its page, which may name what the others speak of. A"
            " source that states a part of it, or only speaks of the subject, does"
            " not support it.",
            "contradicts: the numbers of the sources whose own words cannot be true if the"
            " sentence is, such as another date or another person, or that call it a myth."
            " A figure close to an estimate, or one that is less exact, contradicts nothing.",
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


def settle(
    statements: Sequence[str], sources: Sequence[Source], verdict: Verdict | None
) -> tuple[Judged, ...]:
    """What came of each sentence, in their order.

    A sentence may be told if three independent sources state it, one of them answers for
    what it writes, and none says otherwise. One that says otherwise is enough: there are
    more facts than there are days, and none is worth an argument.
    """
    return tuple(
        _settle_one(number, text, sources, verdict)
        for number, text in enumerate(statements, start=1)
    )


def _settle_one(
    number: int, text: str, sources: Sequence[Source], verdict: Verdict | None
) -> Judged:
    # A sentence answered twice is held to both answers: whatever either puts against it
    # counts, and only what both say for it.
    answers = [] if verdict is None else [a for a in verdict.statements if a.statement == number]
    if not answers:
        return Judged(text=text, why=Why.NOT_CHECKED.value)
    against: list[str] = []
    stating: list[Source] = []
    for at, source in enumerate(sources, start=1):
        if any(at in answer.contradicts for answer in answers):
            against.append(source.site)
        elif all(at in answer.supports for answer in answers) and states_the_numbers(text, source):
            stating.append(source)
    counted = tuple(source.site for source in independent(stating))
    why = None
    if against:
        why = Why.CONTRADICTED.value
    elif len(counted) < NEEDED_SOURCES:
        why = Why.TOO_FEW_SOURCES.value
    elif not any(answers_for_it(site) for site in counted):
        # Three blogs that agree are three sources and can all have copied one mistake in
        # their own words. One of the three has to be a place with a name to lose.
        why = Why.NO_SOLID_SOURCE.value
    return Judged(text=text, why=why, stated_by=counted, against=tuple(against))
