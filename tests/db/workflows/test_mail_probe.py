"""The check the owner runs inside a worker's container (apps/worker/mail_probe.py): it
reads a mailbox's newest messages through the mail tools and prints numbers, and nothing
out of a message. With `--change` it tries the three tools that change a message on the
one message its owner sent for that, and on no other. With `--draft` it writes a reply to
that message into the drafts, and sends nothing."""

import json
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default
from pathlib import Path

import pytest
from pydantic import SecretStr

from apps.shared.settings import WorkerSettings
from apps.worker import mail_probe, mail_tools
from apps.worker.mail_messages import SyncMailbox, SyncOutcome
from apps.worker.mail_probe import (
    CHANGED,
    CHECK_DRAFT,
    CHECK_SUBJECT,
    DRAFTED,
    IN_SHADOW_MODE,
    NOT_FOUND_AGAIN,
    NOTHING_TO_TRY,
    change,
    draft,
    main,
    probe,
    run,
)
from core.domain.mail import MailProviderKind
from core.domain.space import Space
from core.runtime.ports import ToolOutput
from core.runtime.state import CallTool
from integrations.mail.server import SERVER_NAME, ToolAnswer, mail_server
from integrations.mail.tools import MAIL_TOOLS, CreateDraftInput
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


# The check that writes one draft

MADE = [
    "mail.create_draft: applied",
    "asked again: the same draft",
    "found again in the mailbox: yes",
    DRAFTED,
]


async def test_in_shadow_mode_the_draft_check_records_and_asks_the_mailbox_nothing(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    box = mail_auth.add_mailbox()
    await mail_auth.authorise(box)
    mail_auth.gmail.deliver("m1", subject=CHECK_SUBJECT)
    await _synced(mail_auth, box)
    asked = len(mail_auth.gmail.calls)
    lines, went_well = await draft(tools, mail_auth.space, box, mail_auth.tools.draft_found)
    assert went_well is True
    assert lines == ["mail.create_draft: recorded only", *IN_SHADOW_MODE]
    assert len(mail_auth.gmail.calls) == asked
    assert mail_auth.gmail.drafts == {}


async def test_the_draft_check_writes_one_reply_to_the_message_sent_for_it_and_sends_nothing(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    gmail = mail_auth.gmail
    box = mail_auth.add_mailbox(shadow=False)
    await mail_auth.authorise(box)
    gmail.deliver("older", subject=CHECK_SUBJECT, days_old=3)
    gmail.deliver("m1", subject="Agent-Factory Check", sender=SENDER, days_old=1)
    gmail.deliver("reply", subject=f"Re: {CHECK_SUBJECT}", days_old=0.5)
    gmail.deliver("private", subject=SUBJECT, sender=SENDER, days_old=0.3)
    await _synced(mail_auth, box)
    lines, went_well = await draft(tools, mail_auth.space, box, mail_auth.tools.draft_found)
    assert (lines, went_well) == (MADE, True)
    # One draft, in answer to that one message, with the text of the check.
    [(written, thread)] = gmail.drafts.values()
    assert (str(written["In-Reply-To"]), thread) == ("<m1@mail.example>", "threadm1")
    assert written.get_all("To") == ["sam.secret@example.com"]
    assert written.get_content().strip() == CHECK_DRAFT
    assert "Nothing was sent" in CHECK_DRAFT
    assert [method for method, _ in gmail.writes] == ["drafts.create"]
    for message in ("older", "m1", "reply", "private"):
        assert gmail.messages[message]["labelIds"] == UNTOUCHED, message
    # Run again, as the owner may: the same lines, and no second draft.
    lines, went_well = await draft(tools, mail_auth.space, box, mail_auth.tools.draft_found)
    assert (lines, went_well) == (MADE, True)
    assert len(gmail.drafts) == 1
    printed = "\n".join(lines)
    for private in (SUBJECT, SENDER, "sam.secret", "m1", "r1"):
        assert private not in printed


async def test_the_draft_check_says_when_the_mailbox_does_not_find_the_draft_again(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    gmail = mail_auth.gmail
    box = mail_auth.add_mailbox(shadow=False)
    await mail_auth.authorise(box)
    gmail.deliver("m1", subject=CHECK_SUBJECT)
    await _synced(mail_auth, box)

    async def not_there(wanted: CreateDraftInput) -> ToolAnswer:
        assert (wanted.mailbox_id, wanted.message_id, wanted.body) == (box, "m1", CHECK_DRAFT)
        return ToolAnswer(f'{{"mailbox_id":"{box}","found":false}}')

    lines, went_well = await draft(tools, mail_auth.space, box, not_there)
    assert went_well is False
    assert lines == [
        "mail.create_draft: applied",
        "asked again: the same draft",
        "found again in the mailbox: no",
        NOT_FOUND_AGAIN,
    ]
    # The mailbox could not be asked at all: that is said in the tool's own sentence.
    gmail.fail("drafts.list", rate_limited())
    lines, went_well = await draft(tools, mail_auth.space, box, mail_auth.tools.draft_found)
    assert went_well is False
    assert lines[2:] == [f"could not look for it in the mailbox: {mail_tools.RATE_LIMITED}"]
    assert len(gmail.drafts) == 1


class Scripted:
    """Stands in for the worker's tools: it finds the message and then answers each call
    for a draft with the next of the answers it was given."""

    def __init__(self, *answers: ToolOutput) -> None:
        self.answers = list(answers)

    async def execute(self, command: CallTool) -> ToolOutput:
        if command.tool == "mail.search":
            found = {"id": "m1", "subject": CHECK_SUBJECT}
            return ToolOutput(text=json.dumps({"messages": [found], "more": False}))
        assert command.tool == "mail.create_draft", command.tool
        return self.answers.pop(0)


async def test_the_draft_check_says_when_asking_again_did_not_give_the_same_draft() -> None:
    async def unasked(_: CreateDraftInput) -> ToolAnswer:
        raise AssertionError("the mailbox is not asked once something went wrong")

    def made(draft_id: str) -> ToolOutput:
        return ToolOutput(text=json.dumps({"applied": True, "draft_id": draft_id}))

    refused = ToolOutput(text=mail_tools.NO_ANSWER, is_error=True, error_type="tool_error")
    lines, went_well = await draft(Scripted(made("a"), refused), Space.PERSONAL, "box", unasked)
    assert (lines, went_well) == (
        ["mail.create_draft: applied", f"asked again: {mail_tools.NO_ANSWER}"],
        False,
    )

    async def there(_: CreateDraftInput) -> ToolAnswer:
        return ToolAnswer('{"mailbox_id":"box","found":true}')

    lines, went_well = await draft(Scripted(made("a"), made("b")), Space.PERSONAL, "box", there)
    assert went_well is False
    assert lines[1] == "asked again: ANOTHER DRAFT"


async def test_the_draft_check_says_why_no_draft_could_be_written(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    gmail = mail_auth.gmail
    box = mail_auth.add_mailbox(shadow=False)
    await mail_auth.authorise(box)
    asked = mail_auth.tools.draft_found
    # No message was sent for it.
    gmail.deliver("m1", subject=f"Re: {CHECK_SUBJECT}")
    await _synced(mail_auth, box)
    assert await draft(tools, mail_auth.space, box, asked) == (list(NOTHING_TO_TRY), False)
    lines, went_well = await draft(tools, mail_auth.space, "nobody", asked)
    assert (lines, went_well) == ([f"mail.search: {mail_tools.NO_SUCH_MAILBOX}"], False)
    # Gmail did not make it.
    gmail.deliver("m2", subject=CHECK_SUBJECT)
    await _synced(mail_auth, box)
    gmail.fail("drafts.create", rate_limited())
    lines, went_well = await draft(tools, mail_auth.space, box, asked)
    assert (lines, went_well) == ([f"mail.create_draft: {mail_tools.RATE_LIMITED}"], False)
    assert gmail.drafts == {}


async def test_the_draft_check_writes_one_draft_into_an_icloud_mailbox(
    mail_auth: MailAuth, tools: McpToolExecutor
) -> None:
    kept = [m for m in mail_auth.mailboxes if m.provider is not MailProviderKind.ICLOUD]
    mail_auth.mailboxes[:] = kept
    box = mail_auth.add_mailbox(MailProviderKind.ICLOUD, shadow=False)
    imap = mail_auth.imap
    other = imap.deliver(subject=SUBJECT)
    sent_for_it = imap.deliver(subject=CHECK_SUBJECT)
    await _synced(mail_auth, box)
    lines, went_well = await draft(tools, mail_auth.space, box, mail_auth.tools.draft_found)
    assert (lines, went_well) == (MADE, True)
    with imap.lock:
        [written] = imap.folders["Drafts"].messages.values()
        assert written.flags == {"\\Draft", "\\Seen"}
        kept_as = message_from_bytes(written.raw or b"", policy=default)
        assert isinstance(kept_as, EmailMessage)
        assert kept_as.get_content().strip() == CHECK_DRAFT
        # Both messages of the inbox are where they were, as they were.
        assert {u: m.flags for u, m in imap.folders["INBOX"].messages.items()} == {
            other: set(),
            sent_for_it: set(),
        }
        assert {"EXPUNGE", "CLOSE", "UID STORE", "UID COPY"}.isdisjoint(imap.verbs())
    # Run again: the same lines, and no second draft.
    lines, went_well = await draft(tools, mail_auth.space, box, mail_auth.tools.draft_found)
    assert (lines, went_well) == (MADE, True)
    with imap.lock:
        assert len(imap.folders["Drafts"].messages) == 1
    # A server that marks no folder for drafts is given none.
    with imap.lock:
        imap.folders["Drafts"].marks = ()
    lines, went_well = await draft(tools, mail_auth.space, box, mail_auth.tools.draft_found)
    assert (lines, went_well) == (
        [*MADE[:2], f"could not look for it in the mailbox: {mail_tools.NO_DRAFTS_FOLDER}"],
        False,
    )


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
    # And the same when it is asked to write a draft.
    lines, went_well = await run(_settings(database), "personal_gmail", 3, drafting=True)
    assert (lines, went_well) == (list(NOTHING_TO_TRY), False)


def test_the_command_prints_the_lines_and_ends_with_how_it_went(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], database: Database
) -> None:
    settings = _settings(database)
    monkeypatch.setenv("AF_SPACE", "personal")
    monkeypatch.setenv("AF_DATABASE_URL", settings.database_url.get_secret_value())
    monkeypatch.setenv("AF_REDIS_URL", "redis://:pw@127.0.0.1:1/0")
    monkeypatch.setenv("AF_CONFIG_DIR", str(EXAMPLE))
    asked: list[tuple[str, int, bool, bool]] = []

    async def stood_in(
        _: WorkerSettings, mailbox_id: str, count: int, *, changing: bool, drafting: bool
    ) -> tuple[list[str], bool]:
        asked.append((mailbox_id, count, changing, drafting))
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
    # Changing a message is asked for in so many words, and not otherwise. So is writing
    # a draft, and the two are not asked for together.
    assert main(["personal_gmail", "--change"]) == 0
    assert main(["personal_gmail", "--draft"]) == 0
    assert asked == [
        ("personal_gmail", 10, False, False),
        ("personal_icloud", 3, False, False),
        ("personal_gmail", 10, True, False),
        ("personal_gmail", 10, False, True),
    ]
    assert capsys.readouterr().out == "one line\nanother\n" * 4
    with pytest.raises(SystemExit):
        main(["personal_gmail", "--count", "51"])
    with pytest.raises(SystemExit):
        main(["personal_gmail", "--change", "--draft"])
