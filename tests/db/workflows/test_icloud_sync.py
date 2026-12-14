"""The sync of an iCloud mailbox inside its space's worker (SPEC 5.2, ADR 0005, ADR 0006),
with an IMAP server on a local socket and the real database behind it.

The password is the worker's alone. A password the server refuses is noted once and not
tried again until the owner has it checked. A server that cannot be reached is not held
against the password.

The server of these tests announces what Apple's does, so its record of changes is
followed. The ones named `passes` run against a server that keeps none.
"""

import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from structlog.testing import capture_logs
from temporalio.exceptions import ApplicationError

from apps.shared.space_config import ConfigFileError
from apps.worker.mail_messages import (
    CheckMailbox,
    MailboxChecked,
    MailboxState,
    MailboxStatusRequest,
    MailboxSynced,
    SyncMailbox,
    SyncOutcome,
)
from apps.worker.mail_sync import SEVERAL_ICLOUD, ImapAccess, MailSyncActivities
from core.domain.mail import Mailbox, MailProviderKind
from core.domain.space import Space
from core.mail.models import SyncPhase
from core.mail.sync import SyncLimits
from integrations.mail.imap import ICLOUD, ImapServer, sent_key
from tests.db.workflows.conftest import Bench
from tests.fixtures.imap_fake import (
    ADDRESS,
    AFTER_LOGIN,
    NOW,
    PASSWORD,
    READING,
    SENT,
    WITHOUT_RECORD,
    FakeFolder,
    FakeImap,
    plain_connect,
)

SENT_KEY = sent_key(SENT)
WRONG = "wxyz-wxyz-wxyz-wxyz"
SUBJECT = "A synthetic subject nobody should see"


@pytest.fixture
def imap_server() -> Iterator[FakeImap]:
    with FakeImap() as fake:
        yield fake


@pytest.fixture
def plain_server() -> Iterator[FakeImap]:
    """A server that keeps no record of changes."""
    with FakeImap(after_login=WITHOUT_RECORD) as fake:
        yield fake


@dataclass
class Icloud:
    """A worker's sync with one iCloud mailbox that no other test has touched."""

    bench: Bench
    server: FakeImap
    box: str
    mailboxes: list[Mailbox]
    http: httpx.AsyncClient
    # Runs made so far. Each is five minutes after the one before, as with the schedule.
    runs: int = 0
    # Days that have passed since the first run.
    days: int = 0

    def worker(
        self, *, password: str | None = PASSWORD, read_s: float = 5.0, **changes: Any
    ) -> MailSyncActivities:
        """The sync activities of a worker that was given this password, or none."""
        access = None
        if password is not None:
            access = ImapAccess(
                password,
                server=ImapServer("127.0.0.1", self.server.port, ICLOUD.results_written_by),
                connect=plain_connect(read_s),
            )
        settings: dict[str, Any] = {
            "space": self.bench.space,
            "engine": self.bench.engine,
            "mailboxes": lambda: self.mailboxes,
            "access": None,
            "http": self.http,
            "imap": access,
            # The same day as the fake server's messages, and later with every run.
            "now": lambda: NOW + timedelta(days=self.days, minutes=5 * self.runs),
        }
        return MailSyncActivities(**(settings | changes))

    async def sync(self, worker: MailSyncActivities | None = None) -> MailboxSynced:
        request = SyncMailbox(space=self.bench.space, mailbox_id=self.box)
        try:
            return await (worker or self.worker()).sync(request)
        finally:
            self.runs += 1

    async def check(self, worker: MailSyncActivities | None = None) -> MailboxChecked:
        request = CheckMailbox(space=self.bench.space, mailbox_id=self.box, requested_by="owner")
        return await (worker or self.worker()).check(request)

    async def status(self, worker: MailSyncActivities | None = None) -> MailboxState:
        states = await (worker or self.worker()).status(
            MailboxStatusRequest(space=self.bench.space)
        )
        return next(found for found in states.mailboxes if found.mailbox_id == self.box)

    async def rows(self) -> dict[str, asyncpg.Record]:
        rows = await self.bench.conn.fetch(
            "SELECT * FROM mail_messages WHERE mailbox_id = $1", self.box
        )
        return {row["provider_id"]: row for row in rows}

    async def present(self) -> set[str]:
        return {pid for pid, row in (await self.rows()).items() if row["gone_at"] is None}

    async def refused_at(self) -> object:
        return await self.bench.conn.fetchval(
            "SELECT refused_at FROM mail_sync_state WHERE mailbox_id = $1", self.box
        )

    async def events(self, since: int) -> list[dict[str, Any]]:
        """What the audit log says about authorising this mailbox, since `since`."""
        rows = await self.bench.conn.fetch(
            "SELECT actor, payload FROM audit_events WHERE event_type = 'mailbox_auth'"
            " AND seq > $1 ORDER BY seq",
            since,
        )
        found = [json.loads(row["payload"]) | {"actor": row["actor"]} for row in rows]
        return [event for event in found if event["mailbox_id"] == self.box]


def _mailbox(space: Space, **more: Any) -> Mailbox:
    box = f"box_{uuid.uuid4().hex[:12]}"
    return Mailbox(id=box, space=space, provider=MailProviderKind.ICLOUD, address=ADDRESS, **more)


@pytest.fixture
async def icloud(bench: Bench, imap_server: FakeImap) -> AsyncIterator[Icloud]:
    mailbox = _mailbox(bench.space)
    async with httpx.AsyncClient() as http:
        yield Icloud(bench, imap_server, mailbox.id, [mailbox], http)


@pytest.fixture
async def passes(bench: Bench, plain_server: FakeImap) -> AsyncIterator[Icloud]:
    """The same, on a server that keeps no record of changes."""
    mailbox = _mailbox(bench.space)
    async with httpx.AsyncClient() as http:
        yield Icloud(bench, plain_server, mailbox.id, [mailbox], http)


@pytest.fixture
async def since(bench: Bench) -> int:
    """Where the audit log stood before the test. The tests share one database."""
    seq = await bench.conn.fetchval("SELECT coalesce(max(seq), 0) FROM audit_events")
    assert isinstance(seq, int)
    return seq


# A mailbox whose password the server takes


async def test_an_icloud_mailbox_is_copied_and_then_kept_up_to_date(icloud: Icloud) -> None:
    server = icloud.server
    kept = [server.deliver(subject=SUBJECT, days_old=days) for days in (3, 2, 1)]
    sent = server.deliver(SENT, sender=ADDRESS, to="sam@example.com")
    server.deliver(days_old=45)
    server.deliver("Archive")

    with capture_logs() as logs:
        first = await icloud.sync()
    assert first == MailboxSynced(outcome=SyncOutcome.OK, fetched=4, stored=4)
    assert await icloud.present() == {
        *(f"inbox.7.{uid}" for uid in kept),
        f"{SENT_KEY}.9.{sent}",
    }
    rows = await icloud.rows()
    newest = rows[f"inbox.7.{kept[-1]}"]
    assert (newest["subject"], newest["sender"]) == (SUBJECT, "Sam Sender <sam@example.com>")
    assert (newest["in_inbox"], newest["in_sent"], newest["unread"]) == (True, False, True)
    assert newest["received_at"] == NOW - timedelta(days=1)
    assert newest["stamp"] is not None
    assert rows[f"{SENT_KEY}.9.{sent}"]["in_sent"] is True
    state = await icloud.status()
    assert (state.authorised, state.needs_authorisation) == (True, False)
    assert (state.phase, state.last_outcome, state.messages) == (SyncPhase.INCREMENTAL, "ok", 4)

    # Nothing changed: the run asks where the two folders stand, and nothing else.
    before = len(server.commands)
    assert await icloud.sync() == MailboxSynced(outcome=SyncOutcome.OK)
    asked = server.commands[before:]
    assert [command.split(" ")[0] for command in asked if command != "CAPABILITY"] == [
        "LOGIN",
        "LIST",
        "STATUS",
        "STATUS",
        "LOGOUT",
    ]
    cursor = await icloud.bench.conn.fetchval(
        "SELECT cursor FROM mail_sync_state WHERE mailbox_id = $1", icloud.box
    )
    assert cursor == f"inbox.7.104.5.4;{SENT_KEY}.9.101.2.1"

    # Read and deleted in another mail program, and a new message arrived.
    server.flag("INBOX", kept[1], "\\Seen")
    server.remove("INBOX", kept[0])
    new = server.deliver(days_old=0.01)
    assert await icloud.sync() == MailboxSynced(outcome=SyncOutcome.OK, fetched=2, stored=2, gone=1)
    rows = await icloud.rows()
    assert rows[f"inbox.7.{kept[1]}"]["unread"] is False
    assert rows[f"inbox.7.{kept[0]}"]["gone_at"] is not None
    assert f"inbox.7.{new}" in await icloud.present()

    # Three runs, three logins, three logouts, and not one command that writes.
    assert (server.logins, server.count("LOGOUT")) == (3, 3)
    assert server.verbs() <= READING
    # Neither the password nor anything out of a message is in the worker's log.
    written = json.dumps(logs)
    for private in (PASSWORD, SUBJECT, "Sam Sender", "@example"):
        assert private not in written, private
    assert [entry["event"] for entry in logs] == ["mailbox_synced"]


async def test_what_icloud_found_out_about_a_sender_is_kept_with_the_copy(icloud: Icloud) -> None:
    def travelled(*results: str) -> bytes:
        lines = [f"Authentication-Results: {result}" for result in results]
        lines += ["From: Example Bank <security@example.com>", f"To: {ADDRESS}"]
        lines += [f"Subject: {SUBJECT}", "", "Hello."]
        return "\r\n".join(lines).encode()

    server = icloud.server
    failed = server.deliver(
        raw=travelled(
            "dmarc.icloud.com; dmarc=fail header.from=example.com",
            # What the message brought with it, under the server's own.
            "dmarc.icloud.com; dmarc=pass header.from=example.com",
        )
    )
    passed = server.deliver(raw=travelled("dmarc.icloud.com; dmarc=pass header.from=example.com"))
    unread = server.deliver(raw=travelled("mail.example.net; dmarc=pass header.from=example.com"))
    assert (await icloud.sync()).outcome is SyncOutcome.OK
    rows = await icloud.rows()
    assert {uid: rows[f"inbox.7.{uid}"]["sender_check"] for uid in (failed, passed, unread)} == {
        failed: "failed",
        passed: "passed",
        unread: None,
    }
    state = await icloud.status()
    assert (state.messages, state.sender_checks) == (3, {"failed": 1, "passed": 1})


async def test_a_large_mailbox_takes_several_runs_and_each_says_there_is_more(
    icloud: Icloud,
) -> None:
    for n in range(7):
        icloud.server.deliver(days_old=1 + n / 10)
    worker = icloud.worker(limits=SyncLimits(max_fetches=3))
    outcomes = []
    for _ in range(4):
        synced = await icloud.sync(worker)
        outcomes.append((synced.outcome, synced.fetched))
        if synced.outcome is SyncOutcome.OK:
            break
    # A page holds all seven, so the first run fetches them and stops at its end.
    assert outcomes[-1][0] is SyncOutcome.OK
    assert sum(fetched for _, fetched in outcomes) == 7
    assert len(await icloud.present()) == 7


async def test_a_folder_the_server_numbers_anew_is_copied_again_and_said_to_be(
    icloud: Icloud,
) -> None:
    icloud.server.deliver()
    icloud.server.deliver()
    await icloud.sync()
    icloud.server.rebuild("INBOX")
    again = await icloud.sync()
    assert again == MailboxSynced(
        outcome=SyncOutcome.OK, fetched=2, stored=2, gone=2, resynced=True
    )
    assert await icloud.present() == {"inbox.1007.1", "inbox.1007.2"}


async def test_an_icloud_copy_keeps_a_message_that_grows_older_than_thirty_days(
    icloud: Icloud,
) -> None:
    """What following the server's record is for: the copy knows what happens to a message
    for as long as it exists, and has no reason to let go of one that is still there."""
    aging = icloud.server.deliver(days_old=29)
    icloud.server.deliver(days_old=1)
    await icloud.sync()
    icloud.days = 15
    assert await icloud.sync() == MailboxSynced(outcome=SyncOutcome.OK)
    assert f"inbox.7.{aging}" in await icloud.present()
    # Read on a phone six weeks after it arrived: the copy hears of it.
    icloud.server.flag("INBOX", aging, "\\Seen")
    assert await icloud.sync() == MailboxSynced(outcome=SyncOutcome.OK, fetched=1, stored=1)
    assert (await icloud.rows())[f"inbox.7.{aging}"]["unread"] is False
    # And deleted two months after: the copy hears of that too.
    icloud.days = 60
    icloud.server.remove("INBOX", aging)
    assert await icloud.sync() == MailboxSynced(outcome=SyncOutcome.OK, gone=1)
    assert f"inbox.7.{aging}" not in await icloud.present()


async def test_a_copy_that_was_made_by_passes_is_taken_over_without_being_read_again(
    passes: Icloud,
) -> None:
    """The day following is installed on a machine whose copy was made by passes. The
    cursor in the database is not one of the record. Everything is looked at once, by its
    flags alone, and nothing is read or lost."""
    server = passes.server
    for days in (3, 2, 1):
        server.deliver(days_old=days)
    server.deliver(SENT)
    await passes.sync()
    before = await passes.rows()
    # The same server, now one that keeps a record of changes.
    server.after_login = AFTER_LOGIN
    mark = len(server.commands)
    taken = await passes.sync()
    assert taken == MailboxSynced(outcome=SyncOutcome.OK, resynced=True)
    assert not any("BODY" in command for command in server.commands[mark:])
    after = await passes.rows()
    assert set(after) == set(before)
    assert all(row["gone_at"] is None for row in after.values())
    cursor = await passes.bench.conn.fetchval(
        "SELECT cursor FROM mail_sync_state WHERE mailbox_id = $1", passes.box
    )
    assert cursor == f"inbox.7.103.4.3;{SENT_KEY}.9.101.2.1"
    # From here on it is followed.
    new = server.deliver(days_old=0.01)
    assert await passes.sync() == MailboxSynced(outcome=SyncOutcome.OK, fetched=1, stored=1)
    assert f"inbox.7.{new}" in await passes.present()


async def test_a_server_that_refuses_the_question_about_changes_is_looked_at_instead(
    icloud: Icloud,
) -> None:
    """Apple's server could not be tried while this was written. A server that announces
    the record and then refuses the question must not stop the copy: the same run goes
    on by looking at the mailbox, and the worker's log says what happened."""
    icloud.server.deliver()
    await icloud.sync()
    icloud.server.failing = {"UID SEARCH MODSEQ": "BAD Unknown search key"}
    new = icloud.server.deliver(days_old=0.01)
    with capture_logs() as logs:
        synced = await icloud.sync()
    assert synced == MailboxSynced(outcome=SyncOutcome.OK, fetched=1, stored=1, resynced=True)
    assert f"inbox.7.{new}" in await icloud.present()
    refused = [entry for entry in logs if entry["event"] == "mailbox_record_refused"]
    assert [(entry["log_level"], entry["mailbox_id"]) for entry in refused] == [
        ("warning", icloud.box)
    ]
    # Run after run it goes on working, and nothing is ever marked as gone for it.
    icloud.server.deliver(days_old=0.01)
    assert (await icloud.sync()).outcome is SyncOutcome.OK
    assert len(await icloud.present()) == 3


async def test_a_server_without_a_record_of_changes_is_kept_up_to_date_by_passes(
    passes: Icloud,
) -> None:
    server = passes.server
    kept = [server.deliver(days_old=days) for days in (29, 2, 1)]
    assert await passes.sync() == MailboxSynced(outcome=SyncOutcome.OK, fetched=3, stored=3)
    # Nothing changed: the pass looks at the flags and reads no message.
    before = len(server.commands)
    assert await passes.sync() == MailboxSynced(outcome=SyncOutcome.OK)
    asked = server.commands[before:]
    assert any(command.startswith("UID FETCH") for command in asked)
    assert not any("BODY" in command or command.startswith("STATUS") for command in asked)
    server.flag("INBOX", kept[1], "\\Seen")
    server.remove("INBOX", kept[2])
    assert await passes.sync() == MailboxSynced(outcome=SyncOutcome.OK, fetched=1, stored=1, gone=1)
    # Without a record nothing would look at an older message again: it leaves the copy.
    passes.days = 15
    assert await passes.sync() == MailboxSynced(outcome=SyncOutcome.OK, gone=1)
    assert await passes.present() == {f"inbox.7.{kept[1]}"}
    assert server.verbs() <= READING


async def test_a_pass_that_fails_is_not_taken_for_a_new_numbering(passes: Icloud) -> None:
    """Every pass begins as a full look, so a failed one must not be said to be a resync.
    Only a changed numbering is one, also when the run that found it then fails."""
    icloud = passes
    for _ in range(3):
        icloud.server.deliver()
    await icloud.sync()
    icloud.server.failing = {"UID FETCH": "NO [SERVERBUG] Internal error"}
    failed = await icloud.sync()
    assert failed == MailboxSynced(outcome=SyncOutcome.UNAVAILABLE, detail="no answer")
    icloud.server.rebuild("INBOX")
    renumbered = await icloud.sync()
    assert renumbered == MailboxSynced(
        outcome=SyncOutcome.UNAVAILABLE, detail="no answer", resynced=True
    )
    # Nothing was marked as gone by a pass that did not see the whole window.
    assert len(await icloud.present()) == 3
    icloud.server.failing = {}
    done = await icloud.sync()
    assert (done.outcome, done.fetched, done.gone) == (SyncOutcome.OK, 3, 3)
    assert await icloud.present() == {"inbox.1007.1", "inbox.1007.2", "inbox.1007.3"}


async def test_the_name_and_the_sent_folder_of_the_configuration_are_used(
    bench: Bench, icloud: Icloud
) -> None:
    icloud.server.login = "alex.example@example.org"
    icloud.server.deliver("Archive")
    named = _mailbox(bench.space, login="alex.example@example.org", sent_folder="Archive")
    icloud.mailboxes[:], icloud.box = [named], named.id
    assert (await icloud.sync()).outcome is SyncOutcome.OK
    assert await icloud.present() == {f"{sent_key('Archive')}.11.1"}
    assert (await icloud.check()).sent == "named"


# A password the server refuses


async def test_a_refused_password_is_noted_once_and_not_tried_again(
    icloud: Icloud, since: int
) -> None:
    icloud.server.deliver()
    worker = icloud.worker(password=WRONG)
    with capture_logs() as logs:
        first = await icloud.sync(worker)
        second = await icloud.sync(worker)
    assert first == MailboxSynced(
        outcome=SyncOutcome.CREDENTIAL_REFUSED, detail="AUTHENTICATIONFAILED"
    )
    # The second run asks the server nothing: a server counts the logins it refuses.
    assert second == MailboxSynced(outcome=SyncOutcome.CREDENTIAL_REFUSED)
    assert icloud.server.logins == 1
    marked = await icloud.refused_at()
    assert marked is not None
    assert await icloud.events(since) == [
        {
            "mailbox_id": icloud.box,
            "stage": "password_refused",
            "server_code": "AUTHENTICATIONFAILED",
            "actor": "mail_sync",
        }
    ]
    assert [entry["event"] for entry in logs].count("mailbox_credential_refused") == 1
    assert WRONG not in json.dumps(logs)
    state = await icloud.status(worker)
    assert (state.authorised, state.needs_authorisation) == (True, True)
    assert state.last_outcome == "credential_refused"
    assert await icloud.present() == set()

    # Putting the right password into .env starts the worker again. That alone tries
    # nothing: the refusal is kept in the database, and a check is what lifts it.
    restarted = icloud.worker()
    assert (await icloud.sync(restarted)).outcome is SyncOutcome.CREDENTIAL_REFUSED
    assert icloud.server.logins == 1
    assert await icloud.refused_at() == marked


async def test_a_check_tries_the_password_again_and_then_the_sync_goes_on(
    icloud: Icloud, since: int
) -> None:
    icloud.server.deliver()
    wrong = icloud.worker(password=WRONG)
    await icloud.sync(wrong)
    marked = await icloud.refused_at()

    # A check with the same wrong password: one more login, because the owner asked.
    refused = await icloud.check(wrong)
    assert refused == MailboxChecked(
        outcome=SyncOutcome.CREDENTIAL_REFUSED, detail="AUTHENTICATIONFAILED"
    )
    assert icloud.server.logins == 2
    assert await icloud.refused_at() == marked
    assert (await icloud.sync(wrong)).outcome is SyncOutcome.CREDENTIAL_REFUSED
    assert icloud.server.logins == 2

    # With the right one the server says yes, and the refusal is over.
    right = icloud.worker()
    checked = await icloud.check(right)
    assert checked == MailboxChecked(
        outcome=SyncOutcome.OK,
        capabilities=tuple(name.upper() for name in AFTER_LOGIN),
        sent="marked",
        follows_changes=True,
        drafts="marked",
    )
    assert await icloud.refused_at() is None
    assert (await icloud.status(right)).needs_authorisation is False
    assert await icloud.sync(right) == MailboxSynced(outcome=SyncOutcome.OK, fetched=1, stored=1)

    stages = [
        (event["stage"], event.get("outcome"), event["actor"])
        for event in await icloud.events(since)
    ]
    assert stages == [
        ("password_refused", None, "mail_sync"),
        ("checked", "credential_refused", "owner"),
        ("checked", "ok", "owner"),
    ]
    # A check only reads, and leaves no connection behind.
    assert icloud.server.verbs() <= READING
    assert icloud.server.count("LOGOUT") == 2


async def test_a_refusal_found_by_a_check_stops_the_sync_too(icloud: Icloud, since: int) -> None:
    """The first thing an owner does with a new password is to check it."""
    wrong = icloud.worker(password=WRONG)
    assert (await icloud.check(wrong)).outcome is SyncOutcome.CREDENTIAL_REFUSED
    assert await icloud.refused_at() is not None
    assert (await icloud.sync(wrong)).outcome is SyncOutcome.CREDENTIAL_REFUSED
    assert icloud.server.logins == 1
    assert [event["stage"] for event in await icloud.events(since)] == [
        "password_refused",
        "checked",
    ]


@pytest.mark.parametrize(
    ("trouble", "detail"),
    [
        ({"login_refusal": "[UNAVAILABLE] Try again later"}, "UNAVAILABLE"),
        ({"drop_at": "LOGIN"}, "no login"),
        ({"failing": {"LIST": "NO Busy"}}, "no answer"),
    ],
)
async def test_a_server_in_trouble_is_not_held_against_the_password(
    bench: Bench, since: int, trouble: dict[str, Any], detail: str
) -> None:
    with FakeImap(**trouble) as server:
        server.deliver()
        mailbox = _mailbox(bench.space)
        async with httpx.AsyncClient() as http:
            icloud = Icloud(bench, server, mailbox.id, [mailbox], http)
            worker = icloud.worker()
            for _ in range(2):
                synced = await icloud.sync(worker)
                assert synced == MailboxSynced(outcome=SyncOutcome.UNAVAILABLE, detail=detail)
            checked = await icloud.check(worker)
            assert checked == MailboxChecked(outcome=SyncOutcome.UNAVAILABLE, detail=detail)
            # Each run tried again, nothing was noted, and the server recovering is enough.
            assert server.count("LOGIN") == 3
            assert await icloud.refused_at() is None
            assert (await icloud.status(worker)).needs_authorisation is False
            server.login_refusal, server.drop_at, server.failing = None, None, {}
            assert (await icloud.sync(worker)).outcome is SyncOutcome.OK
            assert [event["stage"] for event in await icloud.events(since)] == ["checked"]


async def test_a_server_that_is_not_there_is_unavailable(bench: Bench) -> None:
    with FakeImap() as server:
        mailbox = _mailbox(bench.space)
        async with httpx.AsyncClient() as http:
            icloud = Icloud(bench, server, mailbox.id, [mailbox], http)
            worker = icloud.worker()
    synced = await icloud.sync(worker)
    assert synced == MailboxSynced(outcome=SyncOutcome.UNAVAILABLE, detail="no connection")
    assert await icloud.refused_at() is None


# A worker without what it needs


async def test_a_worker_that_was_given_no_password_asks_the_server_nothing(
    icloud: Icloud, since: int
) -> None:
    without = icloud.worker(password=None)
    assert await icloud.sync(without) == MailboxSynced(outcome=SyncOutcome.NOT_CONFIGURED)
    assert await icloud.check(without) == MailboxChecked(outcome=SyncOutcome.NOT_CONFIGURED)
    state = await icloud.status(without)
    assert (state.authorised, state.needs_authorisation, state.last_outcome) == (
        False,
        False,
        "not_configured",
    )
    assert icloud.server.commands == []
    assert await icloud.events(since) == []


async def test_two_icloud_mailboxes_cannot_share_the_one_password(
    bench: Bench, icloud: Icloud
) -> None:
    """A space is given one password. Tried on two mailboxes it would be a wrong password
    for one of them, every five minutes."""
    icloud.mailboxes.append(_mailbox(bench.space))
    worker = icloud.worker()
    assert await icloud.sync(worker) == MailboxSynced(
        outcome=SyncOutcome.NOT_CONFIGURED, detail=SEVERAL_ICLOUD
    )
    assert await icloud.check(worker) == MailboxChecked(
        outcome=SyncOutcome.NOT_CONFIGURED, detail=SEVERAL_ICLOUD
    )
    assert icloud.server.commands == []
    # A Google mailbox beside it does not count.
    icloud.mailboxes[1:] = [
        Mailbox(
            id="some_gmail",
            space=bench.space,
            provider=MailProviderKind.GMAIL,
            address="other@example.com",
        )
    ]
    assert (await icloud.sync(worker)).outcome is SyncOutcome.OK


async def test_without_a_folder_of_sent_mail_nothing_is_copied_and_the_check_says_why(
    bench: Bench,
) -> None:
    folders = {"INBOX": FakeFolder("INBOX"), "Sent Messages": FakeFolder("Sent Messages")}
    with FakeImap(folders=folders) as server:
        server.deliver()
        mailbox = _mailbox(bench.space)
        async with httpx.AsyncClient() as http:
            icloud = Icloud(bench, server, mailbox.id, [mailbox], http)
            synced = await icloud.sync()
            assert synced == MailboxSynced(outcome=SyncOutcome.UNAVAILABLE, detail="no sent folder")
            # Half a copy would look like a whole one.
            assert await icloud.present() == set()
            checked = await icloud.check()
            assert (checked.outcome, checked.sent) == (SyncOutcome.OK, "missing")
            assert checked.folders == ("INBOX", "Sent Messages")


# What a check is, and is not


async def test_a_check_is_for_an_icloud_mailbox_of_the_workers_own_space(
    bench: Bench, icloud: Icloud
) -> None:
    worker = icloud.worker()
    gmail = Mailbox(
        id="some_gmail",
        space=bench.space,
        provider=MailProviderKind.GMAIL,
        address="other@example.com",
    )
    icloud.mailboxes.append(gmail)

    def check(mailbox_id: str, space: Space = bench.space) -> CheckMailbox:
        return CheckMailbox(space=space, mailbox_id=mailbox_id, requested_by="owner")

    # A Google mailbox has no password: it is authorised in the browser.
    assert await worker.check(check("some_gmail")) == MailboxChecked(
        outcome=SyncOutcome.NOT_SUPPORTED
    )
    assert await worker.check(check("nobody")) == MailboxChecked(
        outcome=SyncOutcome.UNKNOWN_MAILBOX
    )
    other = next(space for space in Space if space is not bench.space)
    with pytest.raises(ApplicationError, match="wrong_space"):
        await worker.check(check(icloud.box, other))

    def unreadable() -> Sequence[Mailbox]:
        raise ConfigFileError("spaces/personal/mailboxes.yaml: not valid YAML")

    broken = icloud.worker(mailboxes=unreadable)
    assert await broken.check(check(icloud.box)) == MailboxChecked(
        outcome=SyncOutcome.NOT_CONFIGURED
    )
    assert icloud.server.commands == []


# Time


async def test_a_run_that_takes_too_long_is_ended_and_its_connection_is_not_left_open(
    icloud: Icloud,
) -> None:
    icloud.server.deliver()
    icloud.server.stall_at = "UID SEARCH"
    slow = icloud.worker(run_budget_s=0.3, read_s=30.0)
    started = time.monotonic()
    assert await icloud.sync(slow) == MailboxSynced(outcome=SyncOutcome.TIMED_OUT)
    # The run did not wait for the server's 30 seconds, and nothing is held against it.
    assert time.monotonic() - started < 5.0
    assert await icloud.refused_at() is None
    icloud.server.stall_at = None
    assert (await icloud.sync()).outcome is SyncOutcome.OK


async def test_a_check_that_takes_too_long_is_ended_and_judges_nothing(
    icloud: Icloud, since: int
) -> None:
    icloud.server.stall_at = "LOGIN"
    slow = icloud.worker(check_budget_s=0.3, read_s=30.0)
    started = time.monotonic()
    assert await icloud.check(slow) == MailboxChecked(outcome=SyncOutcome.TIMED_OUT)
    assert time.monotonic() - started < 5.0
    assert await icloud.refused_at() is None
    assert [(e["stage"], e["outcome"]) for e in await icloud.events(since)] == [
        ("checked", "timed_out")
    ]
