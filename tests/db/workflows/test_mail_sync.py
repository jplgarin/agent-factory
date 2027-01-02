"""The sync of a Google mailbox inside its space's worker (SPEC 5.2), with Google and Gmail
played by fakes and the real database behind it. An iCloud mailbox has its own tests in
test_icloud_sync.py.

A run says in one word how it ended, and that word is stored. A token Google refuses is
marked once and never tried again. Whatever goes wrong, what was stored stays and the next
run continues where this one stood.
"""

import asyncio
import json
import os
import uuid
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs
from temporalio.exceptions import ApplicationError

from apps.shared.settings import WorkerSettings
from apps.shared.space_config import ConfigFileError
from apps.worker.assembly import build_mail_sync
from apps.worker.mail_messages import (
    MailboxState,
    MailboxStatusRequest,
    MailboxSynced,
    SyncMailbox,
    SyncOutcome,
)
from apps.worker.mail_sync import EXPIRY_MARGIN_S, GoogleAccess, MailSyncActivities, NoAccessError
from core.domain.mail import Mailbox, MailProviderKind
from core.domain.space import Space
from core.mail.models import SyncPhase
from core.mail.sync import SyncLimits
from integrations.crypto.envelope import KeyRing, new_key_entry
from integrations.google.oauth import TOKEN_ENDPOINT, GoogleOAuth
from integrations.mail.gmail import LIST_PAGE_SIZE
from tests.db.workflows.conftest import Bench, MailAuth
from tests.fixtures import gmail_fake
from tests.fixtures.gmail_fake import ADDRESS, not_enabled, rate_limited, stale_page
from tests.fixtures.google_fake import CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN

OTHER_REFRESH_TOKEN = "1//synthetic-refresh-token-0002"


@pytest.fixture
def box(mail_auth: MailAuth) -> str:
    """A Gmail mailbox of the space that no other test has touched."""
    return mail_auth.add_mailbox()


@pytest.fixture
async def since(bench: Bench) -> int:
    """Where the audit log stood before the test. The tests share one database."""
    seq = await bench.conn.fetchval("SELECT coalesce(max(seq), 0) FROM audit_events")
    assert isinstance(seq, int)
    return seq


async def sync(
    mail: MailAuth, box: str, activities: MailSyncActivities | None = None
) -> MailboxSynced:
    return await (activities or mail.sync).sync(SyncMailbox(space=mail.space, mailbox_id=box))


def activities(mail: MailAuth, **changes: Any) -> MailSyncActivities:
    """The sync activities of the bench with something about them changed."""
    settings: dict[str, Any] = {
        "space": mail.space,
        "engine": mail.engine,
        "mailboxes": lambda: mail.mailboxes,
        "access": mail.access,
        "http": mail.gmail_http,
        "now": mail.clock,
    }
    return MailSyncActivities(**(settings | changes))


async def present(bench: Bench, box: str) -> set[str]:
    rows = await bench.conn.fetch(
        "SELECT provider_id FROM mail_messages WHERE mailbox_id = $1 AND gone_at IS NULL", box
    )
    return {row["provider_id"] for row in rows}


async def state(bench: Bench, box: str) -> asyncpg.Record | None:
    return await bench.conn.fetchrow("SELECT * FROM mail_sync_state WHERE mailbox_id = $1", box)


async def refused_at(bench: Bench, box: str) -> object:
    return await bench.conn.fetchval(
        "SELECT refused_at FROM mailbox_credentials WHERE mailbox_id = $1", box
    )


async def auth_events(bench: Bench, since: int) -> list[dict[str, Any]]:
    rows = await bench.conn.fetch(
        "SELECT actor, payload FROM audit_events WHERE event_type = 'mailbox_auth' AND seq > $1"
        " ORDER BY seq",
        since,
    )
    return [json.loads(row["payload"]) | {"actor": row["actor"]} for row in rows]


async def status_of(mail: MailAuth, box: str) -> MailboxState:
    states = await mail.sync.status(MailboxStatusRequest(space=mail.space))
    return next(found for found in states.mailboxes if found.mailbox_id == box)


# A mailbox that is authorised


async def test_a_mailbox_is_copied_into_the_database_and_then_followed(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    gmail = mail_auth.gmail
    for n in range(4):
        gmail.deliver(f"m{n}", days_old=n + 1, subject=f"Synthetic subject {n}")
    gmail.deliver("sent1", labels=("SENT",))
    gmail.deliver("draft1", labels=("DRAFT",))
    with capture_logs() as logs:
        first = await sync(mail_auth, box)
    assert first == MailboxSynced(outcome=SyncOutcome.OK, fetched=5, stored=5)
    assert await present(bench, box) == {"m0", "m1", "m2", "m3", "sent1"}
    row = await bench.row(
        "SELECT * FROM mail_messages WHERE mailbox_id = $1 AND provider_id = 'm2'", box
    )
    assert (row["subject"], row["sender"], row["in_inbox"], row["unread"]) == (
        "Synthetic subject 2",
        "Sam Sender <sam@example.com>",
        True,
        True,
    )
    after = await state(bench, box)
    assert after is not None
    assert (after["phase"], after["last_outcome"], after["last_detail"]) == (
        "incremental",
        "ok",
        None,
    )
    assert after["last_ok_at"] == after["last_run_at"] is not None

    gmail.deliver("m9", days_old=0)
    gmail.relabel("m0", remove=("UNREAD",))
    gmail.relabel("m1", remove=("INBOX",))
    gmail.delete("m3")
    with capture_logs() as more_logs:
        second = await sync(mail_auth, box)
    assert second == MailboxSynced(outcome=SyncOutcome.OK, fetched=3, stored=3, gone=1)
    assert await present(bench, box) == {"m0", "m1", "m2", "m9", "sent1"}
    rows = await bench.conn.fetch(
        "SELECT provider_id, unread, in_inbox FROM mail_messages WHERE mailbox_id = $1", box
    )
    kept = {r["provider_id"]: (r["unread"], r["in_inbox"]) for r in rows}
    assert (kept["m0"], kept["m1"]) == ((False, True), (True, False))
    # Google was asked for one access token, and it served both runs.
    assert mail_auth.google.refreshes == 1

    # What is written down about a run names the mailbox by its ID and counts. No token,
    # no address and nothing out of a message.
    said = json.dumps([*logs, *more_logs], default=str)
    assert '"mailbox_synced"' in said
    for private in (
        REFRESH_TOKEN,
        *mail_auth.google.live_access_tokens,
        ADDRESS,
        "Synthetic subject",
        "sam@example.com",
        "Lunch on Friday",
    ):
        assert private not in said, private
    assert private_free(first)
    assert private_free(second)


def private_free(synced: MailboxSynced) -> bool:
    dumped = synced.model_dump_json()
    return "ya29" not in dumped and "@" not in dumped and "1//" not in dumped


async def test_nothing_new_asks_for_the_changes_once_and_touches_no_message(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    mail_auth.gmail.deliver("m1")
    await sync(mail_auth, box)
    before = await bench.row("SELECT * FROM mail_messages WHERE mailbox_id = $1", box)
    calls = len(mail_auth.gmail.calls)
    assert await sync(mail_auth, box) == MailboxSynced(outcome=SyncOutcome.OK)
    assert [called for called, _ in mail_auth.gmail.calls[calls:]] == ["history.list"]
    assert await bench.row("SELECT * FROM mail_messages WHERE mailbox_id = $1", box) == before


async def test_asking_to_look_further_back_copies_the_mailbox_again_from_there(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    """The owner raises AF_MAIL_WINDOW_DAYS and starts the stack again. What is older
    than the window was never in the copy, so the mailbox is copied again from the new
    day on, once. Nothing already copied is lost."""
    await mail_auth.authorise(box)
    gmail = mail_auth.gmail
    gmail.deliver("new", days_old=1, subject="This week")
    gmail.deliver("spring", days_old=120, subject="Application received")
    assert await sync(mail_auth, box) == MailboxSynced(outcome=SyncOutcome.OK, fetched=1, stored=1)
    assert await present(bench, box) == {"new"}
    row = await state(bench, box)
    assert row is not None
    assert row["window_days"] == 30
    assert (await status_of(mail_auth, box)).window_days == 30

    further = activities(mail_auth, limits=SyncLimits(window=timedelta(days=240)))
    widened = await sync(mail_auth, box, further)
    # A pass reads what it comes across, so the message already in the copy is read again.
    assert (widened.outcome, widened.widened, widened.fetched) == (SyncOutcome.OK, True, 2)
    assert await present(bench, box) == {"new", "spring"}
    row = await state(bench, box)
    assert row is not None
    assert row["window_days"] == 240
    assert (await status_of(mail_auth, box)).window_days == 240

    # Once: the next run of the same worker follows changes as before.
    again = await sync(mail_auth, box, further)
    assert (again.widened, again.fetched) == (False, 0)
    # And a worker started again with the old setting copies nothing again and loses
    # nothing: what is in the copy stays.
    back = await sync(mail_auth, box)
    assert (back.widened, back.fetched, back.gone) == (False, 0, 0)
    assert await present(bench, box) == {"new", "spring"}


async def test_a_large_mailbox_takes_several_runs_and_each_says_there_is_more(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    total = 2 * LIST_PAGE_SIZE + 20
    for n in range(total):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    bounded = activities(mail_auth, limits=SyncLimits(max_fetches=LIST_PAGE_SIZE))
    first = await sync(mail_auth, box, bounded)
    assert (first.outcome, first.fetched) == (SyncOutcome.MORE, LIST_PAGE_SIZE)
    after = await state(bench, box)
    assert after is not None
    # A run that stopped at its limit did its work: it counts as a good run.
    assert (after["phase"], after["last_outcome"]) == ("full", "more")
    assert after["last_ok_at"] is not None
    outcomes = [(await sync(mail_auth, box, bounded)).outcome for _ in range(2)]
    assert outcomes == [SyncOutcome.MORE, SyncOutcome.OK]
    assert len(await present(bench, box)) == total
    assert mail_auth.gmail.count("messages.get") == total


async def test_an_expired_history_id_leads_to_a_full_resync(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    """Gmail keeps its record of changes for a limited time. When the stored `historyId`
    is older than that, `history.list` answers 404 and the window is looked at again."""
    await mail_auth.authorise(box)
    gmail = mail_auth.gmail
    for name in ("stays", "archived", "deleted"):
        gmail.deliver(name)
    await sync(mail_auth, box)
    gmail.relabel("archived", remove=("INBOX",))
    gmail.delete("deleted")
    gmail.deliver("arrived", days_old=0)
    gmail.expire_history()
    resynced = await sync(mail_auth, box)
    assert (resynced.outcome, resynced.resynced) == (SyncOutcome.OK, True)
    assert await present(bench, box) == {"stays", "arrived"}
    after = await state(bench, box)
    assert after is not None
    assert (after["phase"], after["cursor"]) == ("incremental", str(gmail.history_id))
    # And the changes after it are followed from the new cursor.
    gmail.deliver("later", days_old=0)
    assert (await sync(mail_auth, box)).resynced is False
    assert await present(bench, box) == {"stays", "arrived", "later"}


async def test_a_resync_of_gmail_leaves_what_is_older_than_the_window_in_the_copy(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    """A Gmail message keeps its ID for as long as it exists. One that was copied and has
    grown older than 30 days still names a real message, and is followed again after a
    resync. On an IMAP server it would have to go: there an ID can stop meaning anything."""
    await mail_auth.authorise(box)
    gmail = mail_auth.gmail
    for name in ("old_by_then", "also_old"):
        gmail.deliver(name)
    await sync(mail_auth, box)
    gmail.expire_history()
    # Forty days later nothing of it is inside the window any more.
    later = activities(mail_auth, now=lambda: gmail_fake.NOW + timedelta(days=40))
    resynced = await sync(mail_auth, box, later)
    assert (resynced.outcome, resynced.resynced, resynced.gone) == (SyncOutcome.OK, True, 0)
    assert await present(bench, box) == {"old_by_then", "also_old"}


async def test_a_resync_that_fails_right_after_it_began_is_still_reported_as_one(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    mail_auth.gmail.deliver("m1")
    await sync(mail_auth, box)
    mail_auth.gmail.expire_history()
    mail_auth.gmail.fail("getProfile", httpx.Response(503))
    failed = await sync(mail_auth, box)
    assert (failed.outcome, failed.resynced) == (SyncOutcome.UNAVAILABLE, True)
    after = await state(bench, box)
    assert after is not None
    assert after["phase"] == "full"
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK
    assert await present(bench, box) == {"m1"}


# Access tokens


async def test_an_access_token_is_kept_until_shortly_before_it_ends(
    mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    clock = {"now": 1000.0}
    access = GoogleAccess(
        space=mail_auth.space,
        engine=mail_auth.engine,
        keys=mail_auth.keys,
        google=GoogleOAuth(CLIENT_ID, CLIENT_SECRET, mail_auth.http),
        clock=lambda: clock["now"],
    )
    first = await access.token(box)
    lifetime = mail_auth.google.expires_in - EXPIRY_MARGIN_S
    clock["now"] += lifetime - 1
    assert await access.token(box) == first
    assert mail_auth.google.refreshes == 1
    clock["now"] += 1
    second = await access.token(box)
    assert second != first
    assert mail_auth.google.refreshes == 2
    # A token that was refused is not handed out again.
    assert await access.token(box, fresh=True) not in (first, second)
    assert mail_auth.google.refreshes == 3
    assert "ya29" not in repr(access)


async def test_each_mailbox_has_its_own_token_and_two_callers_ask_google_once(
    mail_auth: MailAuth, box: str
) -> None:
    other_box = mail_auth.add_mailbox()
    mail_auth.google.live_refresh_tokens.add(OTHER_REFRESH_TOKEN)
    await mail_auth.authorise(box)
    await mail_auth.authorise(other_box, OTHER_REFRESH_TOKEN)
    one, same, other = await asyncio.gather(
        mail_auth.access.token(box), mail_auth.access.token(box), mail_auth.access.token(other_box)
    )
    assert one == same != other
    assert mail_auth.google.refreshes == 2


async def test_a_token_gmail_no_longer_takes_is_replaced_once(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    mail_auth.gmail.deliver("m1")
    await sync(mail_auth, box)
    # Gmail stops accepting the token the worker holds, earlier than its stated end.
    mail_auth.google.live_access_tokens.clear()
    mail_auth.gmail.deliver("m2")
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK
    assert await present(bench, box) == {"m1", "m2"}
    assert mail_auth.google.refreshes == 2
    assert await refused_at(bench, box) is None


async def test_gmail_refusing_a_token_google_just_issued_is_not_held_against_the_credential(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    """Only Google's token endpoint decides that a refresh token is dead. A mail API that
    answers 401 twice is reported, and the next run tries again."""
    await mail_auth.authorise(box)
    refused = httpx.Response(401, json={"error": {"errors": [{"reason": "authError"}]}})
    mail_auth.gmail.fail("getProfile", refused, refused)
    failed = await sync(mail_auth, box)
    assert (failed.outcome, failed.detail) == (SyncOutcome.ACCESS_REFUSED, "authError")
    assert await refused_at(bench, box) is None
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK


# A mailbox that cannot be synced


async def test_a_mailbox_nobody_authorised_is_left_alone(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    assert await sync(mail_auth, box) == MailboxSynced(outcome=SyncOutcome.NOT_AUTHORISED)
    assert mail_auth.google.calls == 0
    assert mail_auth.google.refreshes == 0
    assert mail_auth.gmail.calls == []
    after = await state(bench, box)
    assert after is not None
    assert (after["phase"], after["last_outcome"], after["last_ok_at"]) == (
        "full",
        "not_authorised",
        None,
    )
    assert after["last_run_at"] is not None


async def test_a_token_google_refuses_is_marked_once_and_never_tried_again(
    bench: Bench, mail_auth: MailAuth, box: str, since: int
) -> None:
    """The owner withdrew access or changed the password (GOOGLE_OAUTH.md). The stored
    token is dead for good, so asking Google again would only repeat the refusal."""
    await mail_auth.authorise(box)
    mail_auth.gmail.deliver("m1")
    await sync(mail_auth, box)
    mail_auth.google.invalidate()
    # The token in memory still looks good to the worker. Gmail refuses it, and the new
    # one it then asks for is refused by Google.
    with capture_logs() as logs:
        refused = await sync(mail_auth, box)
    assert refused == MailboxSynced(outcome=SyncOutcome.CREDENTIAL_REFUSED)
    assert await refused_at(bench, box) is not None
    assert await auth_events(bench, since) == [
        {
            "mailbox_id": box,
            "stage": "token_refused",
            "google_error": "invalid_grant",
            "actor": "mail_sync",
        }
    ]
    assert [entry["event"] for entry in logs if entry["log_level"] == "error"] == [
        "mailbox_credential_refused"
    ]
    asked = mail_auth.google.refreshes
    for _ in range(3):
        assert (await sync(mail_auth, box)).outcome is SyncOutcome.CREDENTIAL_REFUSED
    assert mail_auth.google.refreshes == asked
    assert len(await auth_events(bench, since)) == 1
    # What was copied before stays, and the owner is told what to do.
    assert await present(bench, box) == {"m1"}
    told = await status_of(mail_auth, box)
    assert (told.authorised, told.needs_authorisation, told.last_outcome) == (
        True,
        True,
        "credential_refused",
    )
    assert told.last_ok_at is not None

    # Authorising the mailbox again is what makes it sync again.
    mail_auth.google.live_refresh_tokens.add(OTHER_REFRESH_TOKEN)
    await mail_auth.authorise(box, OTHER_REFRESH_TOKEN)
    mail_auth.gmail.deliver("m2")
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK
    assert await present(bench, box) == {"m1", "m2"}
    assert (await status_of(mail_auth, box)).needs_authorisation is False


async def test_a_refusal_of_the_projects_client_is_not_held_against_the_mailbox(
    bench: Bench, mail_auth: MailAuth, box: str, since: int
) -> None:
    await mail_auth.authorise(box)
    wrong_client = GoogleAccess(
        space=mail_auth.space,
        engine=mail_auth.engine,
        keys=mail_auth.keys,
        google=GoogleOAuth(CLIENT_ID, "not-the-client-secret", mail_auth.http),
    )
    broken = activities(mail_auth, access=wrong_client)
    for _ in range(2):
        failed = await sync(mail_auth, box, broken)
        assert (failed.outcome, failed.detail) == (SyncOutcome.CLIENT_REFUSED, "invalid_client")
    assert mail_auth.google.refreshes == 2
    assert await refused_at(bench, box) is None
    assert await auth_events(bench, since) == []
    # With the right client the same stored token works.
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK


@pytest.mark.parametrize("failure", ["down", 500, 503])
async def test_google_being_away_marks_nothing_and_the_next_run_tries_again(
    bench: Bench, mail_auth: MailAuth, box: str, failure: int | str
) -> None:
    await mail_auth.authorise(box)
    mail_auth.google.token_failure = failure
    failed = await sync(mail_auth, box)
    assert (failed.outcome, failed.detail) == (SyncOutcome.UNAVAILABLE, "token endpoint")
    assert await refused_at(bench, box) is None
    mail_auth.google.token_failure = None
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK


async def test_a_refusal_that_arrives_after_a_new_authorisation_marks_nothing(
    bench: Bench, mail_auth: MailAuth, box: str, since: int
) -> None:
    """Google refuses the old token at the very moment the owner authorises the mailbox
    again. The new token must not be marked as refused because of the old one."""
    await mail_auth.authorise(box)
    mail_auth.google.invalidate()
    mail_auth.google.live_refresh_tokens.add(OTHER_REFRESH_TOKEN)

    async def reauthorised_meanwhile(request: httpx.Request) -> httpx.Response:
        if (
            str(request.url) == TOKEN_ENDPOINT
            and OTHER_REFRESH_TOKEN not in request.content.decode()
        ):
            await mail_auth.authorise(box, OTHER_REFRESH_TOKEN)
        return mail_auth.google.answer(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reauthorised_meanwhile)) as http:
        racing = GoogleAccess(
            space=mail_auth.space,
            engine=mail_auth.engine,
            keys=mail_auth.keys,
            google=GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http),
        )
        failed = await sync(mail_auth, box, activities(mail_auth, access=racing))
        assert (failed.outcome, failed.detail) == (SyncOutcome.UNAVAILABLE, "credential replaced")
        assert await refused_at(bench, box) is None
        assert await auth_events(bench, since) == []
        assert (await sync(mail_auth, box, activities(mail_auth, access=racing))).outcome is (
            SyncOutcome.OK
        )


async def test_a_key_that_does_not_open_the_credential_asks_google_nothing(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    other_key = GoogleAccess(
        space=mail_auth.space,
        engine=mail_auth.engine,
        keys=KeyRing(mail_auth.space, {1: os.urandom(32)}),
        google=GoogleOAuth(CLIENT_ID, CLIENT_SECRET, mail_auth.http),
    )
    failed = await sync(mail_auth, box, activities(mail_auth, access=other_key))
    assert (failed.outcome, failed.detail) == (SyncOutcome.NOT_CONFIGURED, "key")
    assert mail_auth.google.refreshes == 0
    assert await refused_at(bench, box) is None


def test_access_is_built_only_with_the_spaces_own_key(mail_auth: MailAuth) -> None:
    with pytest.raises(ValueError, match="own space's key"):
        GoogleAccess(
            space=mail_auth.space,
            engine=mail_auth.engine,
            keys=KeyRing(Space.SYNAPTION, {1: os.urandom(32)}),
            google=GoogleOAuth(CLIENT_ID, CLIENT_SECRET, mail_auth.http),
        )


async def test_no_token_is_made_for_a_mailbox_that_holds_no_credential(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    with pytest.raises(NoAccessError) as refused:
        await mail_auth.access.token(box)
    assert refused.value.outcome is SyncOutcome.NOT_AUTHORISED
    assert mail_auth.google.refreshes == 0


async def test_a_worker_without_a_key_or_a_google_client_syncs_nothing(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    bare = activities(mail_auth, access=None)
    assert await sync(mail_auth, box, bare) == MailboxSynced(outcome=SyncOutcome.NOT_CONFIGURED)
    assert mail_auth.google.refreshes == 0
    after = await state(bench, box)
    assert after is not None
    assert after["last_outcome"] == "not_configured"


# A run that goes wrong half way


async def test_being_told_to_slow_down_ends_the_run_and_keeps_what_it_stored(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    total = LIST_PAGE_SIZE + 10
    for n in range(total):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    # The 56th fetch is refused: the first page is stored, the second is under way.
    mail_auth.gmail.fail_call("messages.get", LIST_PAGE_SIZE + 6, rate_limited())
    limited = await sync(mail_auth, box)
    assert (limited.outcome, limited.detail) == (SyncOutcome.RATE_LIMITED, "userRateLimitExceeded")
    assert len(await present(bench, box)) == LIST_PAGE_SIZE + 5
    after = await state(bench, box)
    assert after is not None
    assert (after["phase"], after["last_outcome"], after["last_detail"], after["last_ok_at"]) == (
        "full",
        "rate_limited",
        "userRateLimitExceeded",
        None,
    )
    done = await sync(mail_auth, box)
    assert (done.outcome, done.fetched) == (SyncOutcome.OK, 5)
    assert len(await present(bench, box)) == total
    cleared = await state(bench, box)
    assert cleared is not None
    assert (cleared["last_outcome"], cleared["last_detail"]) == ("ok", None)


async def test_a_page_token_that_went_stale_while_the_machine_slept_does_not_stop_the_copy(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    """A first sync is half way when the machine is suspended. When it wakes, Gmail may no
    longer take the page token that was stored. The listing starts again, nothing copied is
    fetched a second time, and nothing is marked as gone."""
    await mail_auth.authorise(box)
    total = 2 * LIST_PAGE_SIZE + 20
    for n in range(total):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.MORE
    before = await state(bench, box)
    assert before is not None
    assert before["page"] is not None
    mail_auth.gmail.fail("messages.list", stale_page())
    with capture_logs() as logs:
        done = await sync(mail_auth, box)
    assert (done.outcome, done.fetched) == (SyncOutcome.OK, 20)
    assert len(await present(bench, box)) == total
    assert mail_auth.gmail.count("messages.get") == total
    gone = await bench.conn.fetchval(
        "SELECT count(*) FROM mail_messages WHERE mailbox_id = $1 AND gone_at IS NOT NULL", box
    )
    assert gone == 0
    after = await state(bench, box)
    assert after is not None
    assert (after["phase"], after["full_started_at"]) == ("incremental", None)
    assert [entry["event"] for entry in logs] == ["mailbox_listing_restarted", "mailbox_synced"]


async def test_page_tokens_that_keep_being_refused_are_shown_as_a_failure(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    for n in range(2 * LIST_PAGE_SIZE + 20):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    await sync(mail_auth, box)
    # The stored token is refused, and so is the first one handed out after starting again.
    mail_auth.gmail.fail("messages.list", stale_page())
    mail_auth.gmail.fail_call(
        "messages.list", mail_auth.gmail.count("messages.list") + 3, stale_page()
    )
    failed = await sync(mail_auth, box)
    assert (failed.outcome, failed.detail) == (
        SyncOutcome.UNAVAILABLE,
        "page tokens keep being refused",
    )
    told = await status_of(mail_auth, box)
    assert (told.last_outcome, told.last_detail) == (
        "unavailable",
        "page tokens keep being refused",
    )
    # What was copied stays, and the next run gets through.
    assert len(await present(bench, box)) == 2 * LIST_PAGE_SIZE
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK


async def test_a_gmail_api_that_is_not_enabled_is_named_for_the_owner(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    """The likeliest mistake when a Google Cloud project is set up: the Gmail API was not
    enabled in it. The owner sees Google's own word for it, and the credential is fine."""
    await mail_auth.authorise(box)
    mail_auth.gmail.fail("getProfile", not_enabled())
    failed = await sync(mail_auth, box)
    assert (failed.outcome, failed.detail) == (SyncOutcome.UNAVAILABLE, "accessNotConfigured")
    assert await refused_at(bench, box) is None
    told = await status_of(mail_auth, box)
    assert (told.last_outcome, told.last_detail) == ("unavailable", "accessNotConfigured")


async def test_a_run_that_takes_too_long_is_ended_and_the_next_one_continues(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    for n in range(12):
        mail_auth.gmail.deliver(f"m{n}", days_old=1 + n / 1000)

    async def slow(request: httpx.Request) -> httpx.Response:
        if "/messages/" in request.url.path:
            await asyncio.sleep(0.05)
        return mail_auth.gmail.answer(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as http:
        hurried = activities(mail_auth, http=http, run_budget_s=0.3)
        ended = await sync(mail_auth, box, hurried)
    assert ended == MailboxSynced(outcome=SyncOutcome.TIMED_OUT)
    stored = len(await present(bench, box))
    assert 0 < stored < 12
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK
    assert len(await present(bench, box)) == 12
    # What the cut-off run had stored was not fetched a second time, except the one
    # message it was at.
    assert mail_auth.gmail.count("messages.get") <= 12 + 1


async def test_an_error_nobody_foresaw_is_reported_like_every_other_ending(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)
    mail_auth.gmail.deliver("m1")
    mail_auth.gmail.fail(
        "messages.list", RuntimeError("a bug, with alex.example@example.com in it")
    )
    with capture_logs() as logs:
        failed = await sync(mail_auth, box)
    assert (failed.outcome, failed.detail) == (SyncOutcome.FAILED, "RuntimeError")
    after = await state(bench, box)
    assert after is not None
    assert (after["last_outcome"], after["last_detail"]) == ("failed", "RuntimeError")
    assert [entry["event"] for entry in logs] == ["mailbox_sync_failed", "mailbox_synced"]
    # The log says what kind of error it was and where it was raised. It does not repeat
    # what the error said, which can quote whatever was being handled.
    said = logs[0]
    assert (said["error"], said["log_level"]) == ("RuntimeError", "error")
    assert "exc_info" not in said
    # This project's own lines on the way, by their path in the repository, and then the
    # line that raised it.
    places = [place.split(":")[0] for place in said["raised_at"]]
    assert places[:3] == ["apps/worker/mail_sync.py", "core/mail/sync.py", "core/mail/sync.py"]
    assert "integrations/mail/gmail.py" in places
    assert places[-1] == "tests/fixtures/gmail_fake.py"
    assert all(not place.startswith("/") for place in places)
    written = json.dumps(logs, default=str)
    assert "alex.example@example.com" not in written
    assert "a bug" not in written
    assert (await sync(mail_auth, box)).outcome is SyncOutcome.OK


# Which mailboxes are synced


async def test_only_the_spaces_configured_mailboxes_are_synced(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    unknown = "box_nobody_configured"
    assert await sync(mail_auth, unknown) == MailboxSynced(outcome=SyncOutcome.UNKNOWN_MAILBOX)
    # A mailbox taken out of the configuration is not synced any more, authorised or not.
    await mail_auth.authorise(box)
    mail_auth.mailboxes[:] = [m for m in mail_auth.mailboxes if m.id != box]
    assert await sync(mail_auth, box) == MailboxSynced(outcome=SyncOutcome.UNKNOWN_MAILBOX)
    assert mail_auth.google.refreshes == 0
    assert mail_auth.gmail.calls == []
    for mailbox_id in (unknown, box):
        assert await state(bench, mailbox_id) is None


async def test_a_mailboxes_file_that_cannot_be_read_syncs_nothing(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    await mail_auth.authorise(box)

    def unreadable() -> Sequence[Mailbox]:
        raise ConfigFileError("spaces/personal/mailboxes.yaml: not valid YAML")

    broken = activities(mail_auth, mailboxes=unreadable)
    assert await sync(mail_auth, box, broken) == MailboxSynced(outcome=SyncOutcome.NOT_CONFIGURED)
    assert mail_auth.google.refreshes == 0
    states = await broken.status(MailboxStatusRequest(space=mail_auth.space))
    assert (states.configured, states.mailboxes) == (False, ())


async def test_a_worker_syncs_and_answers_only_for_its_own_space(
    mail_auth: MailAuth, box: str
) -> None:
    with pytest.raises(ApplicationError, match="wrong_space"):
        await mail_auth.sync.sync(SyncMailbox(space=Space.SYNAPTION, mailbox_id=box))
    with pytest.raises(ApplicationError, match="wrong_space"):
        await mail_auth.sync.status(MailboxStatusRequest(space=Space.SYNAPTION))
    assert mail_auth.google.refreshes == 0


# What the owner is told


async def test_the_status_names_every_mailbox_of_the_space_and_nothing_private(
    bench: Bench, mail_auth: MailAuth, box: str
) -> None:
    waiting = mail_auth.add_mailbox()
    icloud = mail_auth.add_mailbox(MailProviderKind.ICLOUD)
    await mail_auth.authorise(box)
    for n in range(3):
        mail_auth.gmail.deliver(f"m{n}", subject="A synthetic subject nobody should see")
    await sync(mail_auth, box)
    mail_auth.gmail.delete("m0")
    await sync(mail_auth, box)
    await sync(mail_auth, waiting)

    states = await mail_auth.sync.status(MailboxStatusRequest(space=mail_auth.space))
    assert states.configured
    assert [found.mailbox_id for found in states.mailboxes] == [m.id for m in mail_auth.mailboxes]
    by_id = {found.mailbox_id: found for found in states.mailboxes}
    synced = by_id[box]
    assert (synced.provider, synced.authorised, synced.needs_authorisation) == (
        MailProviderKind.GMAIL,
        True,
        False,
    )
    # Two of the three are still there.
    assert (synced.phase, synced.last_outcome, synced.messages) == (
        SyncPhase.INCREMENTAL,
        "ok",
        2,
    )
    assert synced.last_ok_at == synced.last_run_at is not None
    assert by_id[waiting] == MailboxState(
        mailbox_id=waiting,
        provider=MailProviderKind.GMAIL,
        authorised=False,
        needs_authorisation=False,
        phase=SyncPhase.FULL,
        last_run_at=by_id[waiting].last_run_at,
        last_outcome="not_authorised",
    )
    # Nothing is stored for an iCloud mailbox: this worker was given its password.
    assert by_id[icloud] == MailboxState(
        mailbox_id=icloud,
        provider=MailProviderKind.ICLOUD,
        authorised=True,
        needs_authorisation=False,
    )
    assert mail_auth.imap.commands == []
    told = states.model_dump_json()
    for private in ("@", "synthetic subject", "Sam Sender", "ya29", "1//"):
        assert private not in told, private


# What a worker process is built with


@pytest.mark.parametrize(
    ("configured", "outcome"),
    [
        ({}, SyncOutcome.NOT_CONFIGURED),
        ({"kek": True}, SyncOutcome.NOT_CONFIGURED),
        ({"google": True}, SyncOutcome.NOT_CONFIGURED),
        # With both, the worker gets as far as looking for the mailbox's credential.
        ({"kek": True, "google": True}, SyncOutcome.NOT_AUTHORISED),
    ],
)
async def test_a_worker_needs_its_key_and_its_google_client_to_sync(
    bench: Bench, tmp_path: Path, configured: dict[str, bool], outcome: SyncOutcome
) -> None:
    box = f"box_{uuid.uuid4().hex[:12]}"
    folder = tmp_path / "spaces" / bench.space.value
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "mailboxes.yaml").write_text(
        f"mailboxes:\n  - id: {box}\n    provider: gmail\n    address: {box}@example.com\n"
    )
    more: dict[str, object] = {}
    if configured.get("kek"):
        more["kek"] = SecretStr(new_key_entry())
    if configured.get("google"):
        more |= {"google_client_id": CLIENT_ID, "google_client_secret": SecretStr(CLIENT_SECRET)}
    settings = WorkerSettings.model_validate(
        {
            "space": bench.space,
            "database_url": SecretStr(bench.database.space_url(bench.space)),
            "redis_url": SecretStr("redis://:pw@127.0.0.1:1/0"),
            "config_dir": tmp_path,
        }
        | more
    )
    async with httpx.AsyncClient() as http:
        built = build_mail_sync(settings, bench.engine, http)
        synced = await built.sync(SyncMailbox(space=bench.space, mailbox_id=box))
        assert synced == MailboxSynced(outcome=outcome)
        states = await built.status(MailboxStatusRequest(space=bench.space))
    assert [(found.mailbox_id, found.last_outcome) for found in states.mailboxes] == [
        (box, outcome.value)
    ]
