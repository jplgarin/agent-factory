from enum import StrEnum


class ToolEffectStatus(StrEnum):
    """Where a tool call stands in the journal of side effects (ADR 0001, decision 4).

    STARTED: the intent was written and the tool may or may not have run.
    FINISHED: the tool answered and its answer is stored.
    """

    STARTED = "started"
    FINISHED = "finished"
