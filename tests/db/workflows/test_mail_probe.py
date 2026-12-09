"""The check the owner runs inside a worker's container (apps/worker/mail_probe.py): it
reads a mailbox's newest messages through the mail tools and prints numbers, and nothing
out of a message. With `--change` it tries the three tools that change a message on the
one message its owner sent for that, and on no other."""

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import pytest
from pydantic import SecretStr

from apps.shared.settings import WorkerSettings
from apps.worker import mail_probe, mail_tools
from apps.worker.mail_messages import SyncMailbox, SyncOutcome
from apps.worker.mail_probe import (
    CHANGED,
    CHECK_SUBJECT,
    IN_SHADOW_MODE,
    NOTHING_TO_TRY,
    change,
    main,
    probe,
    run,
)
from core.domain.mail import MailProviderKind
from core.domain.space import Space
from integrations.mail.server import SERVER_NAME, mail_server
from integrations.mail.tools import MAIL_TOOLS
from integrations.mcp_client.client import McpToolExecutor, McpToolServer
from tests.db.conftest import Database
from tests.db.workflows.conftest import MailAuth
from tests.fixtures.gmail_fake import rate_limited

EXAMPLE = Path(__file__).resolve().parents[3] / "config.example"
# What must not come out of the check.
SUBJECT = "The door code is 4471"
SENDER = "Sam Secret <sam.secret@example.com>"
TEXT = "Use the side entrance after eight."
FILE = "codes-for-the-door.pdf"


@pytest.fixture
async def tools(mail_auth: MailAuth) -> AsyncIterator[McpToolExecutor]:
    """The worker's mail tools, reached the way a run reaches them."""
    served = McpToolServer.in_process(
        mail_auth.space, SERVER_NAME, MAIL_TOOLS, mail_server(mail_auth.tools)
    )
    async with served as server:
        yield McpToolExecutor(mail_auth.space, (server,))


def _deliver(mail: MailAuth, message_id: str, days_old: float, body: EmailMessage) -> None:
    mail.gmail.deliver(message_id, subject=SUBJECT, sender=SENDER, days_old=days_old, body=body)


async def test_the_check_says_how_each_message_was_read_and_nothing_out_of_it(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    box = mail_auth.add_mailbox()
    await mail_auth.authorise(box)
    plain = EmailMessage()
    plain.set_content(TEXT)
    page = EmailMessage()
    page.set_content(f"<p>{TEXT}</p><p>{'word ' * 9000}</p>", subtype="html")
    with_file = EmailMessage()
    with_file.set_content(TEXT)
    with_file.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename=FILE)
    _deliver(mail_auth, "m1", 3, plain)
    _deliver(mail_auth, "m2", 2, page)
    _deliver(mail_auth, "m3", 1, with_file)
    mail_auth.gmail.labels["Label_1"] = SUBJECT
    synced = await mail_auth.sync.sync(SyncMailbox(space=mail_auth.space, mailbox_id=box))
    assert synced.outcome is SyncOutcome.OK
    lines, went_well = await probe(tools, mail_auth.space, box, 2)
    assert went_well is True
    assert lines == [
        "mail.search: 2 messages, the newest first, and the copy holds more",
        f"  1  text from plain  {len(TEXT):>6} characters  1 files",
        "  2  text from html    30000 characters (cut)  0 files",
        "mail.get_message: 2 of 2 read",
        "mail.list_labels: 8 labels",
    ]
    everything, _ = await probe(tools, mail_auth.space, box, 10)
    assert everything[0] == "mail.search: 3 messages, the newest first"
    printed = "\n".join([*lines, *everything])
    for private in (SUBJECT, SENDER, "sam.secret", TEXT, FILE, "m1", "m3"):
        assert private not in printed


async def test_the_check_says_when_only_the_beginning_of_a_message_was_read(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    kept = [m for m in mail_auth.mailboxes if m.provider is not MailProviderKind.ICLOUD]
    mail_auth.mailboxes[:] = kept
    box = mail_auth.add_mailbox(MailProviderKind.ICLOUD)
    big = EmailMessage()
    big["Subject"] = SUBJECT
    big.set_content(TEXT)
    big.add_attachment(b"x" * 600_000, maintype="application", subtype="pdf", filename=FILE)
    mail_auth.imap.deliver(raw=big.as_bytes().replace(b"\n", b"\r\n"), flags=("\\Seen",))
    await mail_auth.sync.sync(SyncMailbox(space=mail_auth.space, mailbox_id=box))
    lines, went_well = await probe(tools, mail_auth.space, box, 5)
    assert went_well is True
    assert lines == [
        "mail.search: 1 messages, the newest first",
        f"  1  text from plain  {len(TEXT):>6} characters  1 files  only its beginning was read",
        "mail.get_message: 1 of 1 read",
        "mail.list_labels: 1 labels",
    ]


async def test_the_check_says_why_a_message_could_not_be_read(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    box = mail_auth.add_mailbox()
    await mail_auth.authorise(box)
    for number in (1, 2):
        mail_auth.gmail.deliver(f"m{number}", days_old=number, body=TEXT)
    await mail_auth.sync.sync(SyncMailbox(space=mail_auth.space, mailbox_id=box))
    # Deleted since the sync, and then the owner withdrew access altogether.
    mail_auth.gmail.delete("m1")
    lines, went_well = await probe(tools, mail_auth.space, box, 5)
    assert went_well is False
    assert lines[1:4] == [
        f"  1  NOT READ: {mail_tools.MESSAGE_GONE}",
        f"  2  text from plain  {len(TEXT):>6} characters  0 files",
        "mail.get_message: 1 of 2 read",
    ]
    mail_auth.google.invalidate()
    mail_auth.access._issued.clear()  # pyright: ignore[reportPrivateUsage]
    lines, went_well = await probe(tools, mail_auth.space, box, 5)
    assert went_well is False
    assert lines[-2:] == [
        "mail.get_message: 0 of 2 read",
        f"mail.list_labels: {mail_tools.ACCESS_REFUSED}",
    ]


async def test_the_check_of_a_mailbox_the_space_does_not_have_ends_at_once(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    lines, went_well = await probe(tools, mail_auth.space, "nobody", 5)
    assert (lines, went_well) == ([f"mail.search: {mail_tools.NO_SUCH_MAILBOX}"], False)


# The check that changes one message


async def _synced(mail: MailAuth, box: str) -> None:
    synced = await mail.sync.sync(SyncMailbox(space=mail.space, mailbox_id=box))
    assert synced.outcome is SyncOutcome.OK


UNTOUCHED = ["INBOX", "UNREAD", "CATEGORY_PERSONAL"]


async def test_in_shadow_mode_the_change_check_records_and_changes_nothing(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    box = mail_auth.add_mailbox()
    await mail_auth.authorise(box)
    mail_auth.gmail.deliver("m1", subject=CHECK_SUBJECT)
    await _synced(mail_auth, box)
    lines, went_well = await change(tools, mail_auth.space, box)
    assert went_well is True
    assert lines == [
        "mail.apply_labels: recorded only",
        "mail.mark_read: recorded only",
        "mail.archive: recorded only",
        *IN_SHADOW_MODE,
    ]
    assert "shadow: false" in IN_SHADOW_MODE[1]
    assert mail_auth.gmail.writes == []
    assert mail_auth.gmail.messages["m1"]["labelIds"] == UNTOUCHED


async def test_the_change_check_changes_the_one_message_sent_for_it_and_no_other(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    gmail = mail_auth.gmail
    box = mail_auth.add_mailbox(shadow=False)
    await mail_auth.authorise(box)
    # An older one of the same kind, the one to take, and messages that only look like it.
    gmail.deliver("older", subject=CHECK_SUBJECT, days_old=3)
    gmail.deliver("m1", subject="Agent-Factory Check", days_old=1)
    gmail.deliver("reply", subject=f"Re: {CHECK_SUBJECT}", days_old=0.5)
    gmail.deliver("about", subject=f"the {CHECK_SUBJECT} went well", days_old=0.4)
    gmail.deliver("private", subject=SUBJECT, sender=SENDER, days_old=0.3)
    gmail.deliver("sent", subject=CHECK_SUBJECT, labels=("SENT",), days_old=0.1)
    await _synced(mail_auth, box)
    lines, went_well = await change(tools, mail_auth.space, box)
    assert went_well is True
    assert lines == [
        "mail.apply_labels: applied",
        "mail.mark_read: applied",
        "mail.archive: applied",
        CHANGED,
    ]
    assert gmail.labels == {"Label_1": "AF/check"}
    assert gmail.messages["m1"]["labelIds"] == ["CATEGORY_PERSONAL", "Label_1"]
    for other in ("older", "reply", "about", "private"):
        assert gmail.messages[other]["labelIds"] == UNTOUCHED, other
    assert gmail.messages["sent"]["labelIds"] == ["SENT"]
    assert gmail.count("messages.modify") == 3
    printed = "\n".join(lines)
    for private in (SUBJECT, SENDER, "sam.secret", "m1"):
        assert private not in printed


async def test_the_change_check_files_an_icloud_message_under_its_label(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    kept = [m for m in mail_auth.mailboxes if m.provider is not MailProviderKind.ICLOUD]
    mail_auth.mailboxes[:] = kept
    box = mail_auth.add_mailbox(MailProviderKind.ICLOUD, shadow=False)
    imap = mail_auth.imap
    other = imap.deliver(subject=SUBJECT)
    imap.deliver(subject=CHECK_SUBJECT)
    await _synced(mail_auth, box)
    lines, went_well = await change(tools, mail_auth.space, box)
    assert went_well is True
    assert lines == [
        "mail.apply_labels: applied",
        "mail.mark_read: applied",
        "mail.archive: applied, filed under AF/check",
        CHANGED,
    ]
    with imap.lock:
        assert list(imap.folders["INBOX"].messages) == [other]
        assert imap.folders["INBOX"].messages[other].flags == set()
        [filed] = imap.folders["AF/check"].messages.values()
        assert filed.flags == {"\\Seen"}
        assert {"EXPUNGE", "CLOSE"}.isdisjoint(imap.verbs())


async def test_the_change_check_without_a_message_sent_for_it_says_what_to_do(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    box = mail_auth.add_mailbox(shadow=False)
    await mail_auth.authorise(box)
    mail_auth.gmail.deliver("m1", subject=f"Re: {CHECK_SUBJECT}")
    await _synced(mail_auth, box)
    lines, went_well = await change(tools, mail_auth.space, box)
    assert (lines, went_well) == (list(NOTHING_TO_TRY), False)
    assert CHECK_SUBJECT in NOTHING_TO_TRY[0]
    assert mail_auth.gmail.writes == []
    lines, went_well = await change(tools, mail_auth.space, "nobody")
    assert (lines, went_well) == ([f"mail.search: {mail_tools.NO_SUCH_MAILBOX}"], False)


async def test_the_change_check_says_which_change_could_not_be_made(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    gmail = mail_auth.gmail
    box = mail_auth.add_mailbox(shadow=False)
    await mail_auth.authorise(box)
    gmail.deliver("m1", subject=CHECK_SUBJECT)
    await _synced(mail_auth, box)
    gmail.fail("messages.modify", rate_limited())
    lines, went_well = await change(tools, mail_auth.space, box)
    assert went_well is False
    # The other two were made, and nothing is said about how the mailbox looks now.
    assert lines == [
        f"mail.apply_labels: {mail_tools.RATE_LIMITED}",
        "mail.mark_read: applied",
        "mail.archive: applied",
    ]
    assert gmail.messages["m1"]["labelIds"] == ["CATEGORY_PERSONAL"]


def _settings(database: Database, space: Space = Space.PERSONAL) -> WorkerSettings:
    return WorkerSettings.model_validate(
        {
            "space": space,
            "database_url": SecretStr(database.space_url(space)),
            "redis_url": SecretStr("redis://:pw@127.0.0.1:1/0"),
            "config_dir": EXAMPLE,
        }
    )


async def test_the_check_builds_its_tools_from_the_workers_own_settings(database: Database) -> None:
    # The example configuration names this mailbox, and this worker was given no access
    # to it: its copy is searched, and its labels cannot be asked for.
    lines, went_well = await run(_settings(database), "personal_gmail", 3)
    assert went_well is False
    assert lines[0].startswith("mail.search: ")
    assert lines[-1] == f"mail.list_labels: {mail_tools.NOT_CONNECTED}"
    lines, went_well = await run(_settings(database), "synaption_workspace", 3)
    assert (lines, went_well) == ([f"mail.search: {mail_tools.NO_SUCH_MAILBOX}"], False)
    # Asked to try the changes, it looks for the message to try them on, and finds none.
    lines, went_well = await run(_settings(database), "personal_gmail", 3, changing=True)
    assert (lines, went_well) == (list(NOTHING_TO_TRY), False)


def test_the_command_prints_the_lines_and_ends_with_how_it_went(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], database: Database
) -> None:
    settings = _settings(database)
    monkeypatch.setenv("AF_SPACE", "personal")
    monkeypatch.setenv("AF_DATABASE_URL", settings.database_url.get_secret_value())
    monkeypatch.setenv("AF_REDIS_URL", "redis://:pw@127.0.0.1:1/0")
    monkeypatch.setenv("AF_CONFIG_DIR", str(EXAMPLE))
    asked: list[tuple[str, int, bool]] = []

    async def stood_in(
        _: WorkerSettings, mailbox_id: str, count: int, *, changing: bool
    ) -> tuple[list[str], bool]:
        asked.append((mailbox_id, count, changing))
        return ["one line", "another"], mailbox_id == "personal_gmail"

    logged: list[tuple[str, dict[str, str]]] = []
    monkeypatch.setattr(mail_probe, "run", stood_in)
    monkeypatch.setattr(
        mail_probe, "configure_logging", lambda level, **context: logged.append((level, context))
    )
    assert main(["personal_gmail"]) == 0
    # Only what nobody foresaw is logged: the rest is in what is printed.
    assert logged == [("ERROR", {"service": "mail-probe", "space": "personal"})]
    assert main(["personal_icloud", "--count", "3"]) == 1
    # Changing a message is asked for in so many words, and not otherwise.
    assert main(["personal_gmail", "--change"]) == 0
    assert asked == [
        ("personal_gmail", 10, False),
        ("personal_icloud", 3, False),
        ("personal_gmail", 10, True),
    ]
    assert capsys.readouterr().out == "one line\nanother\n" * 3
    with pytest.raises(SystemExit):
        main(["personal_gmail", "--count", "51"])
