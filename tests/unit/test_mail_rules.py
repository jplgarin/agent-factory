"""What a space does with its sorted mail (SPEC 5.2, PLAN M5b-2): the rules, what they
plan for a verdict, and how a space's own rules are read from its configuration."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from apps.shared.mail_rules import load_mail_rules
from apps.shared.space_config import ConfigFileError
from core.domain.space import Space
from core.mail.models import MailAction
from core.mail.rules import DEFAULT_RULES, MailRules, label_of, planned
from core.mail.triage import CATEGORIES, Category, Verdict
from integrations.mail.tools import ApplyLabelsInput

EXAMPLE = Path(__file__).resolve().parents[2] / "config.example"
LABEL, READ, ARCHIVE = MailAction.APPLY_LABELS, MailAction.MARK_READ, MailAction.ARCHIVE
PERSONAL = DEFAULT_RULES[Space.PERSONAL]


def verdict(category: str, priority: int = 1, *, needs_reply: bool = False) -> Verdict:
    return Verdict.model_validate(
        {
            "category": category,
            "priority": priority,
            "needs_reply": needs_reply,
            "summary": "A synthetic message.",
            "confidence": 0.9,
        }
    )


def write(root: Path, text: str, space: Space = Space.PERSONAL) -> Path:
    folder = root / "spaces" / space.value
    folder.mkdir(parents=True)
    (folder / "mail_rules.yaml").write_text(text)
    return root


def test_what_each_space_does_unless_it_says_otherwise() -> None:
    shipped = MailRules(
        archive=(Category.NEWSLETTERS, Category.PROMOTIONS),
        archive_up_to_priority=2,
        mark_read=(Category.NOTIFICATIONS,),
    )
    assert shipped == PERSONAL
    assert DEFAULT_RULES[Space.SYNAPTION] == MailRules(archive=(Category.NEWSLETTERS,))
    assert set(DEFAULT_RULES) == set(Space)
    for space in Space:
        assert DEFAULT_RULES[space].fits(space)


@pytest.mark.parametrize(
    ("sorted_as", "plan"),
    [
        (verdict("newsletters"), (LABEL, ARCHIVE)),
        (verdict("promotions", 2), (LABEL, ARCHIVE)),
        # Not low enough to leave the inbox.
        (verdict("promotions", 3), (LABEL,)),
        (verdict("notifications", 3), (LABEL, READ)),
        # A notice called urgent stays unread: the owner has to see it.
        (verdict("notifications", 4), (LABEL,)),
        (verdict("notifications", 5), (LABEL,)),
        (verdict("finance"), (LABEL,)),
        (verdict("important"), (LABEL,)),
        (verdict("other"), (LABEL,)),
        # Somebody waits for an answer: it stays in the inbox, unread.
        (verdict("newsletters", needs_reply=True), (LABEL,)),
        (verdict("notifications", needs_reply=True), (LABEL,)),
    ],
)
def test_a_verdict_decides_which_of_three_changes_are_made(
    sorted_as: Verdict, plan: tuple[MailAction, ...]
) -> None:
    assert planned(PERSONAL, sorted_as) == plan


def test_the_label_comes_first_and_leaving_the_inbox_last() -> None:
    both = MailRules(archive=(Category.NEWSLETTERS,), mark_read=(Category.NEWSLETTERS,))
    assert planned(both, verdict("newsletters")) == (LABEL, READ, ARCHIVE)
    # With no rule at all a message still gets its label, and nothing else.
    assert planned(MailRules(), verdict("newsletters")) == (LABEL,)


def test_every_category_has_a_label_the_tools_take() -> None:
    for category in Category:
        label = label_of(category)
        assert label == f"AF/{category.value}"
        ApplyLabelsInput(mailbox_id="box", message_id="m1", labels=(label,))


@pytest.mark.parametrize(
    "rules",
    [
        {"archive": ["important"]},
        {"mark_read": ["important"]},
        {"archive": ["spam"]},
        {"archive_up_to_priority": 0},
        {"archive_up_to_priority": 6},
        {"mark_read_up_to_priority": 0},
        {"mark_read_up_to_priority": 6},
        {"delete": ["promotions"]},
        {"forward_to": "someone@example.com"},
    ],
)
def test_rules_can_only_do_what_can_be_undone_and_never_hide_important_mail(
    rules: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        MailRules.model_validate(rules)


def test_a_space_without_a_rules_file_has_the_shipped_rules(tmp_path: Path) -> None:
    for space in Space:
        assert load_mail_rules(tmp_path, space) is DEFAULT_RULES[space]
        # The example configuration ships none: the defaults are the example.
        assert load_mail_rules(EXAMPLE, space) is DEFAULT_RULES[space]


def test_a_space_can_state_its_own_rules(tmp_path: Path) -> None:
    text = "archive: [finance, newsletters]\narchive_up_to_priority: 3\nmark_read: []\n"
    assert load_mail_rules(write(tmp_path, text), Space.PERSONAL) == MailRules(
        archive=(Category.FINANCE, Category.NEWSLETTERS), archive_up_to_priority=3
    )
    # A file that names nothing switches everything but the label off.
    empty = tmp_path / "empty"
    assert load_mail_rules(write(empty, "{}\n"), Space.PERSONAL) == MailRules()
    # Replies are drafted from priority 3 up unless the file says from where, or never.
    assert load_mail_rules(tmp_path, Space.PERSONAL).draft_from_priority == 3
    never = load_mail_rules(
        write(tmp_path / "never", "draft_from_priority: null\n"), Space.PERSONAL
    )
    assert never.draft_from_priority is None
    urgent = load_mail_rules(write(tmp_path / "urgent", "draft_from_priority: 5\n"), Space.PERSONAL)
    assert urgent.draft_from_priority == 5


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("archive: [investors_grants]\n", "a category this space does not have"),
        ("archive: [important]\n", "value_error"),
        ("archive: finance\n", "archive"),
        ("delete: [promotions]\n", "delete"),
        ("- archive\n", "must be a YAML mapping"),
        ("archive: [\n", "not valid YAML"),
    ],
)
def test_a_rules_file_with_a_mistake_is_refused_and_names_the_problem(
    tmp_path: Path, text: str, problem: str
) -> None:
    with pytest.raises(ConfigFileError, match=problem) as refused:
        load_mail_rules(write(tmp_path, text), Space.PERSONAL)
    assert str(refused.value).startswith("spaces/personal/mail_rules.yaml: ")


def test_a_rules_file_that_is_not_text_is_refused(tmp_path: Path) -> None:
    root = write(tmp_path, "")
    (root / "spaces" / "personal" / "mail_rules.yaml").write_bytes(b"\xff\xfe\x00archive")
    with pytest.raises(ConfigFileError, match="not valid YAML"):
        load_mail_rules(root, Space.PERSONAL)


def test_the_categories_of_the_other_space_fit_there(tmp_path: Path) -> None:
    text = "archive: [vendors]\n"
    rules = load_mail_rules(write(tmp_path, text, Space.SYNAPTION), Space.SYNAPTION)
    assert rules.archive == (Category.VENDORS,)
    assert Category.VENDORS not in CATEGORIES[Space.PERSONAL]


def test_how_urgent_a_notice_may_be_and_still_be_marked_as_read_is_the_spaces_to_say() -> None:
    all_of_them = MailRules(mark_read=(Category.NOTIFICATIONS,), mark_read_up_to_priority=5)
    assert planned(all_of_them, verdict("notifications", 5)) == (LABEL, READ)
    none_but_bulk = MailRules(mark_read=(Category.NOTIFICATIONS,), mark_read_up_to_priority=1)
    assert planned(none_but_bulk, verdict("notifications", 2)) == (LABEL,)
    assert MailRules().mark_read_up_to_priority == 3
