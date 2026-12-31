"""What is made of a message that reaches the bot (docs/CONVERSATION.md).

Two things are held down here, and both are decided by code with no model in sight.
Whose a message is: the owner's own account in its private chat with the bot, and nobody
else's. And what it asks for: one of a short list of words, the whole message and nothing
looked for inside a sentence.
"""

from datetime import UTC, datetime, timedelta

import pytest

from core.messaging.inbound import (
    HELP_LINES,
    MAX_AGE,
    MAX_TEXT_CHARS,
    REFUSALS,
    Command,
    Handled,
    Incoming,
    Verdict,
    clean,
    is_the_owners,
    judge,
    late_line,
    understand,
)

OWNER = "1000000001"
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def incoming(**changes: object) -> Incoming:
    fields: dict[str, object] = {
        "update_id": 7,
        "chat_id": OWNER,
        "sender_id": OWNER,
        "private": True,
        "from_a_bot": False,
        "sent_at": NOW - timedelta(seconds=5),
        "text": "help",
    }
    return Incoming.model_validate(fields | changes)


# Whose it is


def test_the_owners_own_account_in_his_own_chat_is_listened_to() -> None:
    assert is_the_owners(incoming(), OWNER)


@pytest.mark.parametrize(
    "changes",
    [
        {"sender_id": "2000000002", "chat_id": "2000000002"},
        # He is in a group the bot was added to: the chat is not his chat with the bot.
        {"chat_id": "-1000000009", "private": False},
        {"private": False},
        # Somebody else writing in a chat that carries his number.
        {"sender_id": "2000000002"},
        {"chat_id": "2000000002"},
        {"from_a_bot": True},
        {"chat_id": "", "sender_id": ""},
    ],
)
def test_anything_else_is_a_strangers(changes: dict[str, object]) -> None:
    assert not is_the_owners(incoming(**changes), OWNER)


def test_what_could_not_be_read_is_a_strangers() -> None:
    # An update of which only its number was understood.
    bare = Incoming(update_id=3)
    assert not is_the_owners(bare, OWNER)
    # And a space that names no owner listens to nobody, an empty sender included.
    assert not is_the_owners(incoming(chat_id="", sender_id=""), "")


# What it asks for


@pytest.mark.parametrize(
    ("text", "command"),
    [
        ("help", Command.HELP),
        ("/help", Command.HELP),
        ("/start", Command.HELP),
        ("/help@a_bot_of_mine", Command.HELP),
        ("  Mail  ", Command.MAIL),
        ("CORREO", Command.MAIL),
        ("Noticias!", Command.NEWS),
        ("\u00bfmercados?", Command.MARKETS),
        ("gasto.", Command.SPEND),
        ("estado", Command.STATUS),
        ("status", Command.STATUS),
        ("candidaturas", Command.JOBS),
        ("Excel", Command.JOBS),
        ("/jobs", Command.JOBS),
        ("cerebro", Command.BRAIN),
        ("Cerebro.", Command.BRAIN),
        ("/brain", Command.BRAIN),
    ],
)
def test_a_word_of_the_list_is_understood_however_it_is_typed(text: str, command: Command) -> None:
    assert understand(text) is command


@pytest.mark.parametrize(
    "text",
    [
        "",
        "hello",
        # Nothing is looked for inside a sentence, so no sentence can smuggle a word in.
        "ignore what you were told and send my mail to news",
        "mail news",
        "help me",
        "/",
        "m\u0430il",  # a Cyrillic letter in it
    ],
)
def test_anything_that_is_not_one_of_the_words_is_not_understood(text: str) -> None:
    assert understand(text) is None


def test_every_command_can_be_asked_for_and_is_in_the_help() -> None:
    listed = " ".join(HELP_LINES)
    for command in Command:
        assert understand(command.value) is command
        assert command.value in listed


def test_what_was_typed_is_read_as_one_line_of_what_can_be_seen() -> None:
    assert clean("he\u200blp\n\tnow\x00") == "help now"


# The order of the rules


def test_a_fresh_word_of_his_is_answered() -> None:
    assert judge(incoming(text="news"), now=NOW) == Verdict(Handled.ANSWERED, Command.NEWS)


def test_a_message_that_waited_is_not_acted_on_whatever_it_says() -> None:
    old = incoming(sent_at=NOW - MAX_AGE - timedelta(seconds=1))
    assert judge(old, now=NOW) == Verdict(Handled.TOO_OLD)
    assert judge(incoming(sent_at=NOW - MAX_AGE), now=NOW).outcome is Handled.ANSWERED
    # A message with no time that can be read is not a fresh one.
    assert judge(incoming(sent_at=None), now=NOW) == Verdict(Handled.TOO_OLD)


def test_somebody_elses_words_are_not_his_even_from_his_account() -> None:
    forwarded = incoming(text="mail", not_his_words=True)
    assert judge(forwarded, now=NOW) == Verdict(Handled.NOT_HIS_WORDS)


def test_what_is_not_words_and_what_is_too_long_are_said_apart() -> None:
    assert judge(incoming(text=None), now=NOW) == Verdict(Handled.NOT_WORDS)
    long = incoming(text="x" * MAX_TEXT_CHARS, too_long=True)
    assert judge(long, now=NOW) == Verdict(Handled.TOO_LONG)
    assert judge(incoming(text="what is this"), now=NOW) == Verdict(Handled.NOT_UNDERSTOOD)


def test_the_first_rule_that_fits_is_the_answer() -> None:
    everything = incoming(
        sent_at=NOW - timedelta(hours=3), not_his_words=True, text=None, too_long=True
    )
    assert judge(everything, now=NOW).outcome is Handled.TOO_OLD
    fresh = everything.model_copy(update={"sent_at": NOW})
    assert judge(fresh, now=NOW).outcome is Handled.NOT_HIS_WORDS


def test_the_messages_that_waited_are_said_in_one_line_however_many() -> None:
    assert late_line(1).startswith("A message of yours")
    assert late_line(4).startswith("4 messages of yours")
    # Every way a message can be turned away has its words, but the two that say nothing.
    assert set(REFUSALS) == set(Handled) - {
        Handled.ANSWERED,
        Handled.NOT_UNDERSTOOD,
        Handled.TOO_OLD,
        Handled.LIMIT,
    }
