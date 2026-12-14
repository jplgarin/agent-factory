"""What is done with a message once it is sorted (SPEC 5.2).

The rules are the space's, and they are applied by code: the model's part ended with its
verdict. Each thing a rule can do is one of the three changes the owner can undo: a label,
marking as read, taking out of the inbox. No rule deletes, forwards or sends.
"""

from collections.abc import Mapping
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.domain.space import Space
from core.mail.models import MailAction
from core.mail.triage import CATEGORIES, MAX_PRIORITY, MIN_PRIORITY, Category, Verdict

LABEL_PREFIX = "AF/"
# Mail that asks for the owner himself is never taken out of his sight by a rule.
ALWAYS_IN_SIGHT = frozenset({Category.IMPORTANT})


class MailRules(BaseModel):
    """What a space has done to its sorted mail. Every sorted message gets the label of
    its category. The rest happens only to mail nobody is waiting for an answer to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Categories whose messages leave the inbox, if their priority is low enough.
    archive: tuple[Category, ...] = ()
    archive_up_to_priority: int = Field(default=2, ge=MIN_PRIORITY, le=MAX_PRIORITY)
    # Categories whose messages are marked as read, if their priority is low enough.
    # A notice the model called urgent stays unread, whatever its category.
    mark_read: tuple[Category, ...] = ()
    mark_read_up_to_priority: int = Field(default=3, ge=MIN_PRIORITY, le=MAX_PRIORITY)
    # A reply is drafted to a message whose sender expects one, from this priority up.
    # None: no reply is drafted in this space.
    draft_from_priority: int | None = Field(default=3, ge=MIN_PRIORITY, le=MAX_PRIORITY)

    @model_validator(mode="after")
    def _keeps_important_mail_in_sight(self) -> Self:
        if ALWAYS_IN_SIGHT & {*self.archive, *self.mark_read}:
            raise ValueError("important mail is neither archived nor marked as read")
        return self

    def fits(self, space: Space) -> bool:
        """Whether every category named is one of `space`'s."""
        return {*self.archive, *self.mark_read} <= set(CATEGORIES[space])


# What each space does unless its configuration says otherwise.
DEFAULT_RULES: Mapping[Space, MailRules] = {
    Space.PERSONAL: MailRules(
        archive=(Category.NEWSLETTERS, Category.PROMOTIONS),
        mark_read=(Category.NOTIFICATIONS,),
    ),
    Space.SYNAPTION: MailRules(archive=(Category.NEWSLETTERS,)),
}


def label_of(category: Category) -> str:
    """The label a message of `category` is given, such as AF/finance."""
    return f"{LABEL_PREFIX}{category.value}"


def planned(
    rules: MailRules, verdict: Verdict, *, stays_in_sight: bool = False
) -> tuple[MailAction, ...]:
    """What is done to a sorted message, in the order it is done. The label comes first:
    an iCloud mailbox files a message under it. Taking out of the inbox comes last: after
    it the copy of an iCloud mailbox no longer holds the message.

    `stays_in_sight` is code's own finding about the message, such as that it reads like
    a notice about an account's security (core.mail.notices). Such a message is labelled
    and nothing else, whatever its verdict and whatever the space's rules.
    """
    actions = [MailAction.APPLY_LABELS]
    if verdict.needs_reply or stays_in_sight:
        # Somebody is waiting, or it is not the model's to take away. The message stays
        # where the owner sees it, unread.
        return tuple(actions)
    if verdict.category in rules.mark_read and verdict.priority <= rules.mark_read_up_to_priority:
        actions.append(MailAction.MARK_READ)
    if verdict.category in rules.archive and verdict.priority <= rules.archive_up_to_priority:
        actions.append(MailAction.ARCHIVE)
    return tuple(actions)
