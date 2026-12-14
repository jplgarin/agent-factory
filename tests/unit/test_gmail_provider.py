"""The Gmail adapter (SPEC 1, 5.2) against a fake of the API with the shapes of Google's
reference. The sync tests the plan names for Gmail are here: a first sync, following
changes, and the safe full resync when the history ID has expired."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from core.mail.models import MAX_HEADER_CHARS, SenderCheck, SyncPhase, SyncState
from core.mail.provider import (
    CursorExpiredError,
    MailAuthError,
    MailRateLimitedError,
    MailUnavailableError,
    PageExpiredError,
)
from core.mail.sync import SyncLimits, SyncReport, sync_mailbox
from integrations.mail.gmail import (
    HISTORY_PAGE_SIZE,
    LIST_PAGE_SIZE,
    GmailProvider,
    parse_message,
)
from tests.fixtures.gmail_fake import (
    NOW,
    TOKEN,
    FakeGmail,
    not_enabled,
    rate_limited,
    stale_page,
    too_many_requests,
)
from tests.unit.mail_fakes import MemoryStore

# A `users.messages` resource in `metadata` format, as the reference describes it.
RESOURCE: dict[str, Any] = {
    "id": "19a1b2c3d4e5f607",
    "threadId": "19a1b2c3d4e5f600",
    "labelIds": ["UNREAD", "IMPORTANT", "CATEGORY_PERSONAL", "INBOX"],
    "snippet": "Hi Alex, here&#39;s the &quot;plan&quot; for Friday &amp; Saturday.",
    "historyId": "8841234",
    "internalDate": "1796644800000",
    "sizeEstimate": 15360,
    "payload": {
        "mimeType": "multipart/alternative",
        "headers": [
            {"name": "From", "value": '"Sender, Sam" <sam@example.com>'},
            {
                "name": "To",
                "value": 'Alex Example <alex.example@example.com>, "Lee, Kim" <kim@example.org>',
            },
            {"name": "CC", "value": "pat@example.net"},
            {"name": "Subject", "value": "Plan for the weekend"},
            {"name": "Message-Id", "value": "<CAF=abc123@mail.example>"},
        ],
    },
}


class Tokens:
    """Stands in for the worker's token source: counts how often a new one is asked for."""

    def __init__(self, *tokens: str) -> None:
        self.tokens = list(tokens) or [TOKEN]
        self.asked: list[bool] = []

    async def __call__(self, refused_before: bool) -> str:
        self.asked.append(refused_before)
        return self.tokens[min(sum(self.asked), len(self.tokens) - 1)]


def provider(gmail: FakeGmail, tokens: Tokens | None = None) -> GmailProvider:
    return GmailProvider(gmail.client(), tokens or Tokens())


# Reading a message


def test_a_message_is_read_from_its_headers_and_labels() -> None:
    message = parse_message(RESOURCE)
    assert message.provider_id == "19a1b2c3d4e5f607"
    assert message.thread_id == "19a1b2c3d4e5f600"
    assert message.message_id == "<CAF=abc123@mail.example>"
    assert message.sender == '"Sender, Sam" <sam@example.com>'
    # A comma inside a quoted name does not split a recipient.
    assert message.recipients == (
        "Alex Example <alex.example@example.com>",
        '"Lee, Kim" <kim@example.org>',
        "pat@example.net",
    )
    assert message.subject == "Plan for the weekend"
    assert message.snippet == 'Hi Alex, here\'s the "plan" for Friday & Saturday.'
    assert message.received_at == datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    assert message.labels == ("UNREAD", "IMPORTANT", "CATEGORY_PERSONAL", "INBOX")
    assert (message.in_inbox, message.in_sent, message.unread) == (True, False, True)
    assert message.size_bytes == 15360


def test_a_message_with_almost_nothing_in_it_is_still_read() -> None:
    bare = {"id": "abc", "internalDate": "1796644800000"}
    message = parse_message(bare)
    assert (message.sender, message.subject, message.snippet) == ("", "", "")
    assert (message.recipients, message.labels, message.message_id) == ((), (), None)
    assert (message.in_inbox, message.in_sent, message.unread) == (False, False, False)
    sent = parse_message(bare | {"labelIds": ["SENT"]})
    assert (sent.in_inbox, sent.in_sent, sent.unread) == (False, True, False)


def test_a_sender_with_a_name_too_long_to_keep_keeps_its_address() -> None:
    """The address comes last in a sender line. Cut at its end, a line with a name of a
    thousand characters would be kept without it."""
    name = "Northbank Security " + "y" * 1500
    posing = RESOURCE | {
        "payload": {"headers": [{"name": "From", "value": f"{name} <someone@collector.example>"}]}
    }
    sender = parse_message(posing).sender
    assert len(sender) <= MAX_HEADER_CHARS
    assert sender.endswith("<someone@collector.example>")
    assert sender.startswith("Northbank Security y")


def test_headers_as_long_as_their_sender_made_them_are_cut() -> None:
    """A header is text from outside. However long, it becomes a record of bounded size."""
    huge = RESOURCE | {
        "snippet": "s" * 5000,
        "labelIds": [f"Label_{n}" for n in range(500)],
        "payload": {
            "headers": [
                {"name": "From", "value": "f" * 5000},
                {"name": "To", "value": ", ".join(f"r{n}@example.com" for n in range(400))},
                {"name": "Subject", "value": "x" * 5000},
                {"name": "Message-ID", "value": "<" + "m" * 5000 + ">"},
                {"name": "Subject", "value": "a second subject"},
            ]
        },
    }
    message = parse_message(huge)
    assert (len(message.sender), len(message.subject), len(message.snippet)) == (1000, 1000, 500)
    assert (len(message.recipients), len(message.labels)) == (50, 100)
    assert message.message_id is not None
    assert len(message.message_id) == 1000
    # The first of a repeated header counts.
    assert message.subject == "x" * 1000


def test_text_no_database_could_store_does_not_stop_a_message_from_being_read() -> None:
    """A NUL character and half of a character pair are both things a sender can put into a
    header. Neither can be written to the database as it is. They are taken out here, so
    that one message cannot stop the sync of the whole mailbox."""
    hostile = RESOURCE | {
        "snippet": "before\x00after \ud83d",
        "payload": {
            "headers": [
                {"name": "From", "value": "Sam\x00 Sender <sam@example.com>"},
                {"name": "To", "value": "alex\udc00@example.com"},
                {"name": "Subject", "value": "Half a pair \ud83d and a NUL \x00 here"},
                {"name": "Message-ID", "value": "<id\x00@mail.example>"},
            ]
        },
    }
    message = parse_message(hostile)
    kept = (message.sender, message.subject, message.snippet, message.message_id or "")
    for text in (*kept, *message.recipients):
        assert "\x00" not in text
        # Raises if anything in it could not be written as UTF-8.
        text.encode("utf-8")
    assert message.sender == "Sam Sender <sam@example.com>"
    assert message.subject == "Half a pair ? and a NUL  here"
    assert message.message_id == "<id@mail.example>"


@pytest.mark.parametrize("message_id", ["", "has space", "a/b", "m" * 201, "id\x00"])
def test_a_message_whose_id_gmail_would_not_give_out_is_not_read(message_id: str) -> None:
    with pytest.raises(ValueError, match="not a message ID"):
        parse_message(RESOURCE | {"id": message_id})


def test_a_thread_or_label_that_is_not_one_of_gmails_ids_is_left_out() -> None:
    odd = RESOURCE | {
        "threadId": "not an id",
        "labelIds": ["INBOX", "has space", "L\x00", "Label_7"],
    }
    message = parse_message(odd)
    assert (message.thread_id, message.labels) == (None, ("INBOX", "Label_7"))
    assert parse_message(RESOURCE | {"threadId": 7}).thread_id is None


def test_a_header_or_label_that_is_not_text_is_left_out() -> None:
    odd = RESOURCE | {
        "labelIds": ["INBOX", 7, None],
        "payload": {
            "headers": [
                {"name": "Subject"},
                {"value": "no name"},
                {"name": 3, "value": "a number for a name"},
                {"name": "From", "value": "Sam Sender <sam@example.com>"},
            ]
        },
    }
    message = parse_message(odd)
    assert (message.subject, message.sender) == ("", "Sam Sender <sam@example.com>")
    assert message.labels == ("INBOX",)


async def test_a_message_is_fetched_as_metadata_only() -> None:
    gmail = FakeGmail()
    gmail.deliver("m1", cc="pat@example.net")
    fetched = await provider(gmail).fetch("m1")
    assert fetched is not None
    assert (fetched.provider_id, fetched.subject) == ("m1", "Lunch on Friday?")
    assert fetched.snippet == "Are you free on Friday? I'd like to try the new place."
    assert fetched.recipients == ("alex.example@example.com", "pat@example.net")
    ((_, params),) = gmail.calls
    # No body is asked for: the cheaper format, and only the headers that are kept.
    assert params["format"] == ["metadata"]
    assert params["metadataHeaders"] == [
        "From",
        "To",
        "Cc",
        "Subject",
        "Message-ID",
        "Authentication-Results",
    ]
    # Gmail wrote nothing about this sender, so there is no verdict to keep.
    assert fetched.sender_check is None


def results(dmarc: str, server: str = "mx.google.com") -> tuple[str, str]:
    return (
        "Authentication-Results",
        f"{server};\r\n       spf=pass smtp.mailfrom=sam@example.com;\r\n"
        f"       dmarc={dmarc} (p=NONE sp=NONE dis=NONE) header.from=example.com",
    )


@pytest.mark.parametrize(
    ("headers", "found"),
    [
        ((results("pass"),), SenderCheck.PASSED),
        ((results("fail"),), SenderCheck.FAILED),
        ((results("none"),), SenderCheck.SILENT),
        # Gmail's own is the topmost. One the message brought with it stands below.
        ((results("fail"), results("pass")), SenderCheck.FAILED),
        # None by Gmail at all: what another server wrote, or says it wrote, is not read.
        ((results("pass", server="mail.example.net"),), None),
        ((results("pass", server="mail.example.net"), results("pass")), None),
    ],
)
async def test_what_gmail_found_out_about_the_sender_is_kept_as_one_word(
    headers: tuple[tuple[str, str], ...], found: SenderCheck | None
) -> None:
    gmail = FakeGmail()
    gmail.deliver("m1", extra_headers=headers)
    fetched = await provider(gmail).fetch("m1")
    assert fetched is not None
    assert fetched.sender_check is found


async def test_a_pass_for_another_domain_than_the_senders_is_not_one() -> None:
    gmail = FakeGmail()
    gmail.deliver("m1", sender="Example Bank <eve@example.net>", extra_headers=(results("pass"),))
    fetched = await provider(gmail).fetch("m1")
    assert fetched is not None
    assert fetched.sender_check is SenderCheck.SILENT


async def test_a_message_that_no_longer_exists_is_none() -> None:
    assert await provider(FakeGmail()).fetch("gone") is None


@pytest.mark.parametrize("provider_id", ["../profile", "a/b", "a?format=raw", "", "x" * 201, "a b"])
async def test_an_id_that_gmail_would_not_give_out_never_reaches_a_url(provider_id: str) -> None:
    gmail = FakeGmail()
    assert await provider(gmail).fetch(provider_id) is None
    assert gmail.calls == []


async def test_a_message_that_cannot_be_read_is_not_stored_as_something_else() -> None:
    gmail = FakeGmail()
    gmail.fail("messages.get", httpx.Response(200, json={"id": "m1"}))
    with pytest.raises(MailUnavailableError):
        await provider(gmail).fetch("m1")


# Listing and following changes


async def test_the_listing_asks_for_the_inbox_and_sent_mail_since_a_moment() -> None:
    gmail = FakeGmail()
    for n in range(LIST_PAGE_SIZE + 3):
        gmail.deliver(f"m{n}", days_old=1 + n / 100)
    gmail.deliver("sent", labels=("SENT",), days_old=2)
    gmail.deliver("old", days_old=40)
    gmail.deliver("draft", labels=("DRAFT",))
    gmail.deliver("spam", labels=("SPAM",))
    since = NOW - timedelta(days=30)
    mail = provider(gmail)
    first = await mail.list_recent(since=since, page=None)
    second = await mail.list_recent(since=since, page=first.next_page)
    assert (len(first.ids), first.ids[0], second.next_page) == (LIST_PAGE_SIZE, "m0", None)
    assert set(first.ids) | set(second.ids) == {f"m{n}" for n in range(LIST_PAGE_SIZE + 3)} | {
        "sent"
    }
    (_, params), _ = gmail.calls
    # Seconds since 1970: Gmail reads a date as midnight in Pacific time.
    assert params["q"] == [f"(in:inbox OR in:sent) after:{int(since.timestamp())}"]
    assert params["maxResults"] == [str(LIST_PAGE_SIZE)]


async def test_an_empty_listing_has_no_messages_key_and_is_read_as_empty() -> None:
    listing = await provider(FakeGmail()).list_recent(since=NOW, page=None)
    assert (listing.ids, listing.next_page) == ((), None)


async def test_changes_are_read_from_every_kind_of_history_record() -> None:
    gmail = FakeGmail()
    gmail.deliver("kept")
    gmail.deliver("removed")
    mail = provider(gmail)
    cursor = await mail.current_cursor()
    assert cursor == str(gmail.history_id)
    gmail.deliver("new")
    gmail.relabel("kept", remove=("UNREAD",))
    gmail.relabel("kept", add=("STARRED",))
    gmail.deliver("short-lived")
    gmail.delete("short-lived")
    gmail.delete("removed")
    changes = await mail.changes(cursor=cursor, page=None)
    # Each message once. One that was added and then deleted for good is only removed.
    assert changes.changed == ("new", "kept")
    assert changes.removed == ("short-lived", "removed")
    assert (changes.next_page, changes.cursor) == (None, str(gmail.history_id))
    (_, params) = gmail.calls[-1]
    assert params["startHistoryId"] == [cursor]
    assert params["maxResults"] == [str(HISTORY_PAGE_SIZE)]


async def test_changes_come_in_pages_and_the_new_cursor_with_the_last() -> None:
    gmail = FakeGmail()
    mail = provider(gmail)
    cursor = await mail.current_cursor()
    for n in range(HISTORY_PAGE_SIZE + 2):
        gmail.deliver(f"m{n}")
    first = await mail.changes(cursor=cursor, page=None)
    assert (len(first.changed), first.cursor) == (HISTORY_PAGE_SIZE, None)
    assert first.next_page is not None
    second = await mail.changes(cursor=cursor, page=first.next_page)
    assert (len(second.changed), second.next_page) == (2, None)
    assert second.cursor == str(gmail.history_id)


async def test_no_changes_is_an_empty_page_with_the_current_cursor() -> None:
    gmail = FakeGmail()
    mail = provider(gmail)
    cursor = await mail.current_cursor()
    changes = await mail.changes(cursor=cursor, page=None)
    assert (changes.changed, changes.removed, changes.cursor) == ((), (), cursor)


async def test_an_expired_history_id_is_reported_as_such() -> None:
    gmail = FakeGmail()
    mail = provider(gmail)
    cursor = await mail.current_cursor()
    gmail.expire_history()
    with pytest.raises(CursorExpiredError):
        await mail.changes(cursor=cursor, page=None)


async def test_history_records_without_a_message_in_them_are_passed_over() -> None:
    gmail = FakeGmail()
    mail = provider(gmail)
    cursor = await mail.current_cursor()
    gmail.deliver("m1")
    gmail.history.append(
        {
            "id": str(gmail.history_id + 1),
            "messagesAdded": [{"message": {"threadId": "t"}}, {}, "not an entry"],
            "labelsAdded": [{"message": "not a message"}],
        }
    )
    changes = await mail.changes(cursor=cursor, page=None)
    assert (changes.changed, changes.removed) == (("m1",), ())


@pytest.mark.parametrize("token", [7, "", "p" * 2001])
async def test_a_page_token_that_could_not_be_stored_is_refused_where_it_arrives(
    token: object,
) -> None:
    """Where a listing continues is stored between runs. A token that would not fit is
    turned down as an unusable answer, not when the state is saved."""
    body = {"messages": [{"id": "m1", "threadId": "t1"}], "nextPageToken": token}
    gmail = FakeGmail()
    gmail.fail("messages.list", httpx.Response(200, json=body))
    with pytest.raises(MailUnavailableError):
        await provider(gmail).list_recent(since=NOW, page=None)
    gmail.fail("history.list", httpx.Response(200, json={"historyId": "9", "nextPageToken": token}))
    with pytest.raises(MailUnavailableError):
        await provider(gmail).changes(cursor="1", page=None)


@pytest.mark.parametrize("history_id", ["", None, "9" * 201])
async def test_a_history_id_that_could_not_be_stored_is_refused_too(history_id: object) -> None:
    gmail = FakeGmail()
    gmail.fail("getProfile", httpx.Response(200, json={"historyId": history_id}))
    with pytest.raises(MailUnavailableError):
        await provider(gmail).current_cursor()
    gmail.fail("history.list", httpx.Response(200, json={"historyId": "9" * 201}))
    with pytest.raises(MailUnavailableError):
        await provider(gmail).changes(cursor="1", page=None)


async def test_a_listing_gmail_says_does_not_exist_is_an_unusable_answer() -> None:
    gmail = FakeGmail()
    gmail.fail("messages.list", httpx.Response(404, json={}))
    with pytest.raises(MailUnavailableError):
        await provider(gmail).list_recent(since=NOW, page=None)


# When Gmail says no


async def test_a_refused_access_token_is_replaced_once_and_the_request_repeated() -> None:
    gmail = FakeGmail()
    gmail.deliver("m1")
    tokens = Tokens("ya29.expired", TOKEN)
    assert await provider(gmail, tokens).fetch("m1") is not None
    # Asked once as usual, then once more saying the last one was refused.
    assert tokens.asked == [False, True]
    assert gmail.count("messages.get") == 2


async def test_a_token_gmail_keeps_refusing_means_the_mailbox_needs_authorising() -> None:
    gmail = FakeGmail()
    tokens = Tokens("ya29.revoked", "ya29.revoked-too")
    with pytest.raises(MailAuthError, match="authError"):
        await provider(gmail, tokens).current_cursor()
    assert tokens.asked == [False, True]
    # Twice and no more: a refused credential is not tried in a loop.
    assert gmail.count("getProfile") == 2


@pytest.mark.parametrize(
    "answer", [rate_limited(), rate_limited("rateLimitExceeded"), too_many_requests()]
)
async def test_being_told_to_slow_down_is_its_own_error(answer: httpx.Response) -> None:
    gmail = FakeGmail()
    gmail.fail("getProfile", answer)
    with pytest.raises(MailRateLimitedError):
        await provider(gmail).current_cursor()
    assert gmail.count("getProfile") == 1


async def test_an_api_that_is_not_enabled_is_named_and_is_not_a_refused_credential() -> None:
    """The likely first mistake: the Gmail API was not enabled in the project. The owner
    needs to see that word, and the stored token must not be thrown away for it."""
    gmail = FakeGmail()
    gmail.fail("getProfile", not_enabled())
    with pytest.raises(MailUnavailableError, match="accessNotConfigured"):
        await provider(gmail).current_cursor()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, json={"error": {"code": 500, "errors": [{"reason": "backendError"}]}}),
        httpx.Response(503, text="<html>Service Unavailable</html>"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["not", "an", "object"]),
        httpx.Response(200, json={"emailAddress": "x"}),
        httpx.ConnectError("no route"),
        httpx.ReadTimeout("too slow"),
    ],
)
async def test_no_usable_answer_is_unavailable_and_nothing_else(
    answer: httpx.Response | Exception,
) -> None:
    gmail = FakeGmail()
    gmail.fail("getProfile", answer)
    with pytest.raises(MailUnavailableError) as raised:
        await provider(gmail).current_cursor()
    assert not isinstance(raised.value, MailAuthError | MailRateLimitedError)


async def test_an_error_carries_googles_word_for_it_and_never_its_message() -> None:
    gmail = FakeGmail()
    body = {
        "error": {
            "code": 403,
            "message": "Mail for someone@example.com is disabled by the administrator",
            "errors": [{"reason": "domainPolicy", "message": "private detail"}],
        }
    }
    gmail.fail("getProfile", httpx.Response(403, json=body))
    gmail.fail(
        "getProfile", httpx.Response(403, json={"error": {"errors": [{"reason": "a b; DROP"}]}})
    )
    mail = provider(gmail)
    with pytest.raises(MailUnavailableError) as first:
        await mail.current_cursor()
    assert str(first.value) == "domainPolicy"
    # A reason that is not one of Google's plain words is not passed on at all.
    with pytest.raises(MailUnavailableError) as second:
        await mail.current_cursor()
    assert str(second.value) == "http_403"


# The sync through the adapter


async def synced(gmail: FakeGmail, store: MemoryStore, minutes: int = 0) -> SyncReport:
    """One run of the sync through the adapter, from the state stored last."""
    state = store.states[-1] if store.states else SyncState()
    now = NOW + timedelta(minutes=minutes)
    return await sync_mailbox(provider(gmail), store, state, now=now, limits=SyncLimits())


async def test_a_gmail_mailbox_is_synced_and_then_followed() -> None:
    gmail, store = FakeGmail(), MemoryStore()
    gmail.deliver("in1", days_old=1)
    gmail.deliver("in2", days_old=3)
    gmail.deliver("out", labels=("SENT",), days_old=2)
    gmail.deliver("old", days_old=45)
    gmail.deliver("draft", labels=("DRAFT",))
    first = await synced(gmail, store)
    assert store.present() == {"in1", "in2", "out"}
    assert first.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor=str(gmail.history_id))
    # One profile, one listing, three messages, one look at the history.
    assert [
        gmail.count(m) for m in ("getProfile", "messages.list", "messages.get", "history.list")
    ] == [1, 1, 3, 1]

    gmail.deliver("new")
    gmail.relabel("in1", remove=("UNREAD",))
    gmail.relabel("in2", remove=("INBOX",), add=("Label_7",))
    gmail.delete("out")
    second = await synced(gmail, store, minutes=5)
    assert store.present() == {"in1", "in2", "new"}
    assert store.gone() == {"out"}
    assert store.rows["in1"].message.unread is False
    assert store.rows["in2"].message.in_inbox is False
    assert "Label_7" in store.rows["in2"].message.labels
    assert (second.fetched, second.gone, second.resynced) == (3, 1, False)
    # Following changes never lists the mailbox again.
    assert gmail.count("messages.list") == 1

    third = await synced(gmail, store, minutes=10)
    assert (third.fetched, third.stored, third.gone) == (0, 0, 0)


async def test_an_expired_history_id_leads_to_a_safe_full_resync() -> None:
    """SPEC 5.2: when Gmail has forgotten the history, everything is looked at again, and
    the copy ends up right: nothing missing, nothing left that is no longer there."""
    gmail, store = FakeGmail(), MemoryStore()
    for n in range(4):
        gmail.deliver(f"m{n}", days_old=n + 1)
    await synced(gmail, store)
    gmail.deliver("new")
    gmail.relabel("m0", remove=("UNREAD",))
    gmail.relabel("m1", remove=("INBOX",))
    gmail.delete("m2")
    gmail.expire_history()
    report = await synced(gmail, store, minutes=5)
    assert (report.resynced, report.more) == (True, False)
    assert store.present() == {"m0", "m3", "new"}
    assert store.gone() == {"m1", "m2"}
    assert store.rows["m0"].message.unread is False
    assert report.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor=str(gmail.history_id))
    assert gmail.count("messages.list") == 2
    # And it follows changes again from there.
    gmail.deliver("after")
    await synced(gmail, store, minutes=10)
    assert "after" in store.present()
    assert gmail.count("messages.list") == 2


async def test_a_large_mailbox_is_synced_over_several_runs_within_the_quota() -> None:
    """A user may spend 6,000 quota units a minute, and a metadata fetch costs 20. One run
    stays far below that, however many messages there are."""
    gmail, store = FakeGmail(), MemoryStore()
    for n in range(260):
        gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    runs, worst = 0, 0
    while True:
        before = gmail.count("messages.get")
        report = await synced(gmail, store, minutes=5 * runs)
        runs += 1
        worst = max(worst, gmail.count("messages.get") - before)
        if not report.more:
            break
    assert len(store.present()) == 260
    assert gmail.count("messages.get") == 260
    # At most the limit of 100 plus the rest of the page it was reached on.
    assert worst <= 100 + LIST_PAGE_SIZE
    assert worst * 20 < 6000
    assert runs == 3


async def test_being_rate_limited_in_the_middle_loses_nothing() -> None:
    gmail, store = FakeGmail(), MemoryStore()
    for n in range(LIST_PAGE_SIZE + 10):
        gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    # The 56th fetch is refused: the first page is done and stored, the second is not.
    gmail.fail_call("messages.get", LIST_PAGE_SIZE + 6, rate_limited())
    with pytest.raises(MailRateLimitedError):
        await synced(gmail, store)
    assert len(store.present()) == LIST_PAGE_SIZE + 5
    await synced(gmail, store, minutes=5)
    assert len(store.present()) == LIST_PAGE_SIZE + 10
    # Only the five that were missing were fetched again, plus the one that was refused.
    assert gmail.count("messages.get") == LIST_PAGE_SIZE + 6 + 5


# A page token Gmail no longer takes


async def test_a_refused_request_that_carried_a_page_token_is_a_listing_to_start_again() -> None:
    """Google does not say whether a page token can stop working, or what it answers when
    one has. The rule here does not depend on it: a refused request that carried a page
    token means the listing starts again, which is always safe."""
    gmail = FakeGmail()
    mail = provider(gmail)
    gmail.fail("messages.list", stale_page())
    with pytest.raises(PageExpiredError):
        await mail.list_recent(since=NOW, page="50")
    gmail.fail("messages.list", httpx.Response(404, json={}))
    with pytest.raises(PageExpiredError):
        await mail.list_recent(since=NOW, page="50")
    gmail.fail("history.list", stale_page())
    with pytest.raises(PageExpiredError):
        await mail.changes(cursor="1", page="25")


async def test_the_same_refusal_without_a_page_token_is_not() -> None:
    gmail = FakeGmail()
    mail = provider(gmail)
    gmail.fail("messages.list", stale_page())
    with pytest.raises(MailUnavailableError, match="invalidArgument"):
        await mail.list_recent(since=NOW, page=None)
    gmail.fail("history.list", stale_page())
    with pytest.raises(MailUnavailableError, match="invalidArgument"):
        await mail.changes(cursor="1", page=None)
    gmail.deliver("m1")
    gmail.fail("messages.get", stale_page())
    with pytest.raises(MailUnavailableError, match="invalidArgument"):
        await mail.fetch("m1")
    # An old history ID stays what it is, with or without a page token.
    gmail.fail("history.list", httpx.Response(404, json={}))
    with pytest.raises(CursorExpiredError):
        await mail.changes(cursor="1", page="25")


async def test_a_first_sync_whose_page_token_went_stale_finishes_without_fetching_twice() -> None:
    gmail, store = FakeGmail(), MemoryStore()
    total = 2 * LIST_PAGE_SIZE + 30
    for n in range(total):
        gmail.deliver(f"m{n}", days_old=1 + n / 1000)
    first = await synced(gmail, store)
    assert first.more
    assert store.states[-1].page is not None
    # The next request with that token is refused, as after a long sleep of the machine.
    gmail.fail("messages.list", stale_page())
    done = await synced(gmail, store, minutes=120)
    assert (done.relisted, done.more) == (1, False)
    assert len(store.present()) == total
    assert store.gone() == set()
    assert gmail.count("messages.get") == total
    assert done.state.phase is SyncPhase.INCREMENTAL
