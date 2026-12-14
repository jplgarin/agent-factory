"""The sync of a mailbox (SPEC 5.2), with a mailbox and a store in memory: what it keeps,
how much it does in one run, how it continues after being cut off, the safe resync when
the provider has lost track of changes, and the passes that keep a mailbox up to date when
its provider keeps no record of changes at all."""

from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from core.mail.models import Changes, Listing, SyncPhase, SyncState
from core.mail.provider import (
    MailAuthError,
    MailError,
    MailRateLimitedError,
    MailUnavailableError,
    PageExpiredError,
)
from core.mail.sync import SyncLimits, SyncReport, sync_mailbox
from tests.unit.mail_fakes import NOW, FakeMailbox, MemoryStore, message

LATER = NOW + timedelta(minutes=5)


def mailbox(count: int = 5, page_size: int = 2) -> FakeMailbox:
    box = FakeMailbox(page_size=page_size)
    for n in range(count):
        box.deliver(message(f"m{n}", days_old=n + 1))
    return box


async def run(
    box: FakeMailbox,
    store: MemoryStore,
    state: SyncState | None = None,
    *,
    now: datetime = NOW,
    window: timedelta | None = None,
    max_fetches: int | None = None,
    max_pages: int | None = None,
) -> SyncReport:
    """One run of the sync, from the given state or from the one stored last."""
    if state is None:
        state = store.states[-1] if store.states else SyncState()
    limits = SyncLimits()
    limits = SyncLimits(
        window=window or limits.window,
        max_fetches=max_fetches or limits.max_fetches,
        max_pages=max_pages or limits.max_pages,
    )
    return await sync_mailbox(box, store, state, now=now, limits=limits)


async def until_caught_up(
    box: FakeMailbox,
    store: MemoryStore,
    *,
    max_fetches: int | None = None,
    max_pages: int | None = None,
) -> int:
    """Run until nothing is left to do, and return how many runs that took."""
    runs = 0
    while True:
        runs += 1
        report = await run(box, store, max_fetches=max_fetches, max_pages=max_pages)
        if not report.more:
            return runs
        assert runs < 50


async def until_caught_up_with(box: FakeMailbox, store: MemoryStore, *, window: timedelta) -> None:
    """The same, for a window the owner chose."""
    for _ in range(50):
        if not (await run(box, store, window=window)).more:
            return
    raise AssertionError("a sync that never ends")


# The first sync


async def test_the_first_sync_keeps_the_inbox_and_sent_mail_of_the_window() -> None:
    box = FakeMailbox(page_size=3)
    box.deliver(message("inbox-new", days_old=1))
    box.deliver(message("sent-new", days_old=2, inbox=False, sent=True))
    box.deliver(message("both", days_old=3, sent=True))
    box.deliver(message("inbox-old", days_old=31))
    box.deliver(message("draft", days_old=1, inbox=False))
    box.deliver(message("spam", days_old=1, inbox=False, labels=("SPAM",)))
    store = MemoryStore()
    report = await run(box, store)
    assert store.present() == {"inbox-new", "sent-new", "both"}
    assert (report.fetched, report.stored, report.gone, report.more) == (3, 3, 0, False)
    # Nothing outside the window or outside the two folders was even fetched.
    assert set(box.fetched) == {"inbox-new", "sent-new", "both"}
    assert report.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor="106")
    assert store.states[-1] == report.state


async def test_the_window_is_a_setting() -> None:
    box, store = mailbox(5), MemoryStore()
    await run(box, store, window=timedelta(days=2, hours=1))
    assert store.present() == {"m0", "m1"}


async def test_an_empty_mailbox_is_synced_at_once() -> None:
    box, store = FakeMailbox(), MemoryStore()
    report = await run(box, store)
    assert (report.fetched, report.more, report.state.phase) == (0, False, SyncPhase.INCREMENTAL)
    assert report.state.cursor == "100"


# Looking further back


async def test_asking_to_look_further_back_copies_the_mailbox_again_from_there() -> None:
    """What is older than the window was never in the copy, so nothing has ever looked at
    it. The owner raises the window, and the mailbox is copied again from the new day."""
    box, store = mailbox(6), MemoryStore()
    narrow, wide = timedelta(days=3, hours=1), timedelta(days=10)
    await until_caught_up(box, store)
    assert store.present() == {"m0", "m1", "m2", "m3", "m4", "m5"}

    # Narrower first: only the newest three are copied, and the state says three days.
    box, store = mailbox(6), MemoryStore()
    await until_caught_up_with(box, store, window=narrow)
    assert store.present() == {"m0", "m1", "m2"}
    assert store.states[-1].window_days == 3
    box.fetched.clear()

    report = await run(box, store, window=wide)
    assert report.widened is True
    assert report.state.window_days == 10
    while report.more:
        report = await run(box, store, window=wide)
    # The older mail is in the copy now, and what was there stays.
    assert store.present() == {f"m{n}" for n in range(6)}
    assert store.gone() == set()
    assert sorted(box.fetched) == ["m3", "m4", "m5"]

    # And it happens once: the next run follows changes as usual.
    box.fetched.clear()
    again = await run(box, store, window=wide)
    assert (again.widened, again.fetched, again.state.phase) == (
        False,
        0,
        SyncPhase.INCREMENTAL,
    )


@pytest.mark.parametrize("window", [timedelta(days=10), timedelta(days=3), timedelta(hours=1)])
async def test_the_same_window_or_a_narrower_one_copies_nothing_again(window: timedelta) -> None:
    """Lowering it is not a reason to look at anything: what is copied stays, and the
    sync goes on following changes."""
    box, store = mailbox(6), MemoryStore()
    await until_caught_up_with(box, store, window=timedelta(days=10))
    present = store.present()
    box.fetched.clear()
    report = await run(box, store, window=window)
    assert (report.widened, report.fetched, report.gone) == (False, 0, 0)
    assert store.present() == present


async def test_a_mailbox_without_a_record_of_changes_is_passed_over_from_the_new_day() -> None:
    box, store = plain_mailbox(6), MemoryStore()
    await until_caught_up_with(box, store, window=timedelta(days=3, hours=1))
    assert store.present() == {"m0", "m1", "m2"}
    report = await run(box, store, window=timedelta(days=10))
    assert report.widened is True
    while report.more:
        report = await run(box, store, window=timedelta(days=10))
    assert store.present() == {f"m{n}" for n in range(6)}
    assert store.gone() == set()


async def test_a_state_from_before_this_was_a_setting_says_thirty_days() -> None:
    """A mailbox copied before the window could be changed was copied from 30 days back,
    and its stored state is read as saying so."""
    assert SyncState().window_days == 30
    assert SyncState.model_validate({"phase": "incremental", "cursor": "1"}).window_days == 30
    with pytest.raises(ValidationError):
        SyncState(window_days=0)
    with pytest.raises(ValidationError):
        SyncState(window_days=3651)


# One run does a bounded amount of work


async def test_a_run_stops_at_the_end_of_the_page_on_which_it_reaches_its_limit() -> None:
    box, store = mailbox(9, page_size=2), MemoryStore()
    report = await run(box, store, max_fetches=3)
    # Two pages of two: the limit of three is reached on the second page, which is finished.
    assert (report.fetched, report.more) == (4, True)
    assert report.state.phase is SyncPhase.FULL
    assert report.state.page == "0:4"
    assert report.state.full_started_at == NOW
    assert store.states[-1] == report.state


async def test_runs_continue_where_the_last_one_stopped_and_fetch_nothing_twice() -> None:
    box, store = mailbox(9, page_size=2), MemoryStore()
    runs = await until_caught_up(box, store, max_fetches=3)
    assert runs == 3
    assert store.present() == {f"m{n}" for n in range(9)}
    assert sorted(box.fetched) == sorted(f"m{n}" for n in range(9))
    assert store.states[-1].phase is SyncPhase.INCREMENTAL


async def test_the_state_is_stored_after_every_page() -> None:
    box, store = mailbox(5, page_size=2), MemoryStore()
    await run(box, store)
    # The cursor first, then a state per page of the listing. Once the listing is done the
    # same run goes on to follow changes, which is one more page and one more state.
    assert [(s.phase, s.page) for s in store.states] == [
        (SyncPhase.FULL, None),
        (SyncPhase.FULL, "0:2"),
        (SyncPhase.FULL, "0:4"),
        (SyncPhase.INCREMENTAL, None),
        (SyncPhase.INCREMENTAL, None),
    ]
    assert {s.cursor for s in store.states} == {"105"}


async def test_an_incremental_sync_with_many_pages_is_bounded_too() -> None:
    box, store = mailbox(2, page_size=1), MemoryStore()
    await run(box, store)
    for n in range(6):
        box.change("m0", unread=n % 2 == 0)
    report = await run(box, store, max_pages=2)
    assert (report.more, report.state.page, report.fetched) == (True, "0:2", 2)
    assert await until_caught_up(box, store, max_pages=2) == 2
    assert store.states[-1] == SyncState(phase=SyncPhase.INCREMENTAL, cursor=str(box.sequence))


# Being cut off


@pytest.mark.parametrize(
    "failure",
    [MailUnavailableError("down"), MailRateLimitedError("slow down"), MailAuthError("refused")],
)
async def test_a_run_that_fails_keeps_what_it_stored_and_the_next_one_continues(
    failure: Exception,
) -> None:
    box, store = mailbox(6, page_size=2), MemoryStore()
    assert isinstance(failure, MailError)
    box.fail_at_fetch, box.failure = 4, failure
    with pytest.raises(type(failure)):
        await run(box, store)
    # One page is complete and stored, with its state. The second page was half done.
    assert store.present() == {"m0", "m1", "m2"}
    assert store.states[-1].page == "0:2"
    await run(box, store)
    assert store.present() == {f"m{n}" for n in range(6)}
    # The half page is listed again, and only the message that was missing is fetched.
    assert box.fetched.count("m2") == 1
    assert sorted(box.fetched) == sorted(f"m{n}" for n in range(6))


async def test_running_the_same_step_twice_changes_nothing() -> None:
    box, store = mailbox(4, page_size=2), MemoryStore()
    first = await run(box, store, SyncState())
    kept = {pid: row.message for pid, row in store.rows.items()}
    again = await run(box, store, SyncState(), now=LATER)
    assert {pid: row.message for pid, row in store.rows.items()} == kept
    assert again.state.phase is first.state.phase is SyncPhase.INCREMENTAL
    assert store.gone() == set()


# Following changes


async def test_what_arrives_while_the_first_sync_is_listing_is_not_missed() -> None:
    """The cursor is taken before the listing starts. A message that arrives during it is
    on a page already passed, and the incremental sync that follows picks it up."""
    box, store = mailbox(4, page_size=2), MemoryStore()
    first = await run(box, store, max_fetches=1)
    assert first.more
    box.deliver(message("late", days_old=0.5))
    box.change("m0", unread=False)
    await until_caught_up(box, store)
    assert "late" in store.present()
    assert store.rows["m0"].message.unread is False


async def test_new_mail_and_changes_are_followed() -> None:
    box, store = mailbox(4), MemoryStore()
    await run(box, store)
    box.fetched.clear()
    box.deliver(message("new", days_old=0))
    box.deliver(message("answer", days_old=0, inbox=False, sent=True))
    box.change("m0", unread=False)
    box.change("m1", in_inbox=False, labels=("AF/newsletters",))
    box.delete("m2")
    report = await run(box, store, now=LATER)
    assert store.present() == {"m0", "m1", "m3", "new", "answer"}
    assert store.gone() == {"m2"}
    assert store.rows["m0"].message.unread is False
    # An archived message keeps its record, with its new labels.
    assert store.rows["m1"].message.in_inbox is False
    assert store.rows["m1"].message.labels == ("AF/newsletters",)
    assert (report.fetched, report.stored, report.gone, report.more) == (4, 4, 1, False)
    assert set(box.fetched) == {"new", "answer", "m0", "m1"}
    assert report.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor=str(box.sequence))


async def test_nothing_new_costs_one_request_and_no_fetch() -> None:
    box, store = mailbox(3), MemoryStore()
    await run(box, store)
    box.fetched.clear()
    report = await run(box, store, now=LATER)
    assert (report.fetched, report.stored, report.gone, report.more) == (0, 0, 0, False)
    assert box.fetched == []


async def test_drafts_and_spam_that_appear_are_not_kept() -> None:
    box, store = mailbox(1), MemoryStore()
    await run(box, store)
    box.deliver(message("draft", inbox=False))
    box.deliver(message("spam", inbox=False, labels=("SPAM",)))
    report = await run(box, store, now=LATER)
    assert store.present() == {"m0"}
    assert (report.fetched, report.stored) == (2, 0)


async def test_a_message_that_comes_back_to_the_inbox_is_present_again() -> None:
    box, store = mailbox(2), MemoryStore()
    await run(box, store)
    box.delete("m0")
    await run(box, store, now=LATER)
    assert store.gone() == {"m0"}
    box.deliver(message("m0", days_old=1))
    await run(box, store, now=LATER + timedelta(minutes=5))
    assert store.present() == {"m0", "m1"}


async def test_a_message_deleted_between_the_change_and_the_fetch_is_gone() -> None:
    box, store = mailbox(2), MemoryStore()
    await run(box, store)
    box.change("m0", unread=False)
    del box.messages["m0"]
    report = await run(box, store, now=LATER)
    assert store.gone() == {"m0"}
    assert (report.fetched, report.gone) == (1, 1)


async def test_a_deletion_of_something_never_kept_counts_for_nothing() -> None:
    box, store = mailbox(1), MemoryStore()
    await run(box, store)
    box.deliver(message("draft", inbox=False))
    box.delete("draft")
    report = await run(box, store, now=LATER)
    assert (report.gone, store.gone()) == (0, set())


# The safe resync


async def test_when_the_provider_has_forgotten_the_changes_everything_is_looked_at_again() -> None:
    box, store = mailbox(4), MemoryStore()
    await run(box, store)
    # Things happen, and the provider's record of them is lost.
    box.deliver(message("new", days_old=0))
    box.change("m0", unread=False)
    box.change("m1", in_inbox=False)
    box.delete("m2")
    box.forget_history()
    box.fetched.clear()
    report = await run(box, store, now=LATER)
    assert (report.resynced, report.more) == (True, False)
    # The copy is right again: the new message, the read one, and the two that left.
    assert store.present() == {"m0", "m3", "new"}
    assert store.gone() == {"m1", "m2"}
    assert store.rows["m0"].message.unread is False
    assert report.gone == 2
    # It ends following changes again, from a cursor taken before the new listing.
    assert report.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor=str(box.sequence))
    # Every message still there was fetched once, to refresh it.
    assert sorted(box.fetched) == ["m0", "m3", "new"]


async def test_a_resync_does_not_mark_what_lies_outside_the_window() -> None:
    box, store = mailbox(2), MemoryStore()
    await run(box, store, window=timedelta(days=30))
    box.deliver(message("new", days_old=0))
    box.forget_history()
    # A narrower window now: the older message is not listed, and is left as it is.
    report = await run(box, store, now=LATER, window=timedelta(days=1, hours=12))
    # It was a resync, or this would show nothing.
    assert report.resynced is True
    assert store.gone() == set()
    assert store.present() == {"m0", "m1", "new"}


async def test_a_resync_that_is_cut_off_continues_as_a_full_sync() -> None:
    box, store = mailbox(6, page_size=2), MemoryStore()
    await run(box, store)
    box.change("m0", unread=False)
    box.forget_history()
    report = await run(box, store, now=LATER, max_fetches=1)
    assert (report.resynced, report.more, report.state.phase) == (True, True, SyncPhase.FULL)
    assert report.state.full_started_at == LATER
    # Nothing is marked as gone until the whole listing has been seen.
    assert store.gone() == set()
    await until_caught_up(box, store)
    assert store.present() == {f"m{n}" for n in range(6)}
    assert store.gone() == set()


async def test_a_clock_set_back_during_a_full_sync_marks_nothing_as_gone() -> None:
    """A full sync tells what it has seen by time. If the machine's clock jumps back between
    two of its runs, the messages of the later run must still count as seen."""
    box, store = mailbox(6, page_size=2), MemoryStore()
    first = await run(box, store, now=LATER, max_fetches=1)
    assert first.more
    earlier = LATER - timedelta(hours=1)
    while (await run(box, store, now=earlier)).more:
        pass
    assert store.present() == {f"m{n}" for n in range(6)}
    assert store.gone() == set()
    assert all(row.seen_at >= LATER for row in store.rows.values())


# A page token the provider no longer takes


async def test_a_refused_page_token_starts_the_listing_again_and_fetches_nothing_twice() -> None:
    """A first sync stopped half way, and by the time it continues the provider no longer
    takes the page token it stored. The listing starts again from its first page, and what
    was already copied is passed over."""
    box, store = mailbox(count=9, page_size=2), MemoryStore()
    first = await run(box, store, max_fetches=4)
    assert first.more
    stale = store.states[-1].page
    assert stale is not None
    started = store.states[-1].full_started_at
    box.expire_pages()

    report = await run(box, store, now=LATER)
    assert (report.relisted, report.resynced, report.more) == (1, False, False)
    assert store.present() == {f"m{n}" for n in range(9)}
    assert store.gone() == set()
    assert sorted(box.fetched) == sorted(f"m{n}" for n in range(9))
    assert report.state.phase is SyncPhase.INCREMENTAL
    # The same full sync went on: it kept its start, and with it what it had seen.
    starts = {state.full_started_at for state in store.states if state.phase is SyncPhase.FULL}
    assert starts == {started}
    # The first page was asked for twice: at the beginning, and right after the refusal.
    assert box.listed.count(None) == 2
    assert box.listed[box.listed.index(stale) + 1] is None


async def test_a_refused_page_token_while_following_changes_asks_again_from_the_cursor() -> None:
    box, store = mailbox(count=2, page_size=2), MemoryStore()
    await run(box, store)
    cursor = store.states[-1].cursor
    for n in range(7):
        box.deliver(message(f"new{n}", days_old=0))
    first = await run(box, store, max_fetches=4, now=LATER)
    assert first.more
    assert (store.states[-1].phase, store.states[-1].cursor) == (SyncPhase.INCREMENTAL, cursor)
    assert store.states[-1].page is not None
    box.expire_pages()

    report = await run(box, store, now=LATER + timedelta(minutes=5))
    assert (report.relisted, report.resynced, report.more) == (1, False, False)
    assert store.present() == {"m0", "m1", *(f"new{n}" for n in range(7))}
    assert (report.state.cursor, report.state.page) == (str(box.sequence), None)


async def test_the_refused_token_is_dropped_before_anything_else_can_go_wrong() -> None:
    """If the run fails right after the refusal, the next one must not offer the refused
    token again."""
    box, store = mailbox(count=9, page_size=2), MemoryStore()
    await run(box, store, max_fetches=4)
    stale = store.states[-1].page
    box.expire_pages()
    box.fail_at_fetch = len(box.fetched) + 1
    box.failure = MailUnavailableError("down")
    with pytest.raises(MailUnavailableError):
        await run(box, store, now=LATER)
    assert store.states[-1].page != stale
    listed = len(box.listed)
    done = await run(box, store, now=LATER)
    assert (done.relisted, done.more) == (0, False)
    assert stale not in box.listed[listed:]
    assert store.present() == {f"m{n}" for n in range(9)}


async def test_page_tokens_that_keep_being_refused_end_the_run_as_a_failure() -> None:
    """Starting the listing again and again would look like work and never end. A second
    refusal in one run is said, so that it shows where the owner looks."""
    box, store = mailbox(count=9, page_size=2), MemoryStore()
    await run(box, store, max_fetches=4)
    box.refuse_all_pages = True
    for _ in range(2):
        with pytest.raises(MailUnavailableError, match="keep being refused"):
            await run(box, store, now=LATER)
    # Nothing was lost, and nothing was marked as gone for not having been reached.
    assert len(store.present()) == 4
    assert store.gone() == set()
    box.refuse_all_pages = False
    assert not (await run(box, store, now=LATER)).more
    assert store.present() == {f"m{n}" for n in range(9)}


class RefusesEveryPage:
    """A provider that says a page token is refused although none was sent."""

    follows_changes = True
    ids_last = True

    async def current_cursor(self) -> str:
        return "1"

    async def list_recent(self, *, since: datetime, page: str | None) -> Listing:
        raise PageExpiredError("refused")

    async def fetch(self, provider_id: str) -> None:
        return None

    async def changes(self, *, cursor: str, page: str | None) -> Changes:
        raise PageExpiredError("refused")


@pytest.mark.parametrize("state", [SyncState(), SyncState(phase=SyncPhase.INCREMENTAL, cursor="1")])
async def test_a_refusal_of_a_first_page_is_not_answered_by_asking_the_same_again(
    state: SyncState,
) -> None:
    store = MemoryStore()
    with pytest.raises(MailUnavailableError, match="first page"):
        await sync_mailbox(RefusesEveryPage(), store, state, now=NOW)


# A provider that keeps no record of changes


def plain_mailbox(count: int = 5, page_size: int = 2) -> FakeMailbox:
    """A mailbox like an IMAP folder: it can be listed, and it cannot say what changed."""
    box = FakeMailbox(page_size=page_size, follows_changes=False, ids_last=False)
    for n in range(count):
        box.deliver(message(f"m{n}", days_old=n + 1))
    return box


async def test_the_first_pass_copies_the_window_and_asks_for_no_record_of_changes() -> None:
    box = FakeMailbox(page_size=3, follows_changes=False, ids_last=False)
    box.deliver(message("inbox-new", days_old=1))
    box.deliver(message("sent-new", days_old=2, inbox=False, sent=True))
    box.deliver(message("inbox-old", days_old=31))
    store = MemoryStore()
    report = await run(box, store)
    assert store.present() == {"inbox-new", "sent-new"}
    assert (report.fetched, report.stored, report.gone) == (2, 2, 0)
    # The mailbox is up to date as of this pass. `changes` would have failed the test.
    assert (report.more, report.resynced) == (False, False)
    assert report.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor="names-1")
    assert store.states[-1] == report.state


async def test_a_pass_over_a_mailbox_where_nothing_changed_fetches_nothing() -> None:
    box, store = plain_mailbox(5), MemoryStore()
    await run(box, store)
    fetched = len(box.fetched)
    report = await run(box, store, now=LATER)
    assert len(box.fetched) == fetched
    assert (report.fetched, report.stored, report.gone, report.more) == (0, 0, 0, False)
    assert store.present() == {f"m{n}" for n in range(5)}
    # It did look: every page of the window was listed again.
    assert box.listed == [None, "0:2", "0:4"] * 2


async def test_a_pass_fetches_only_what_is_new_or_in_a_different_state() -> None:
    box, store = plain_mailbox(5), MemoryStore()
    await run(box, store)
    box.fetched.clear()
    box.change("m3", unread=False)
    box.deliver(message("new", days_old=0.1))
    report = await run(box, store, now=LATER)
    assert sorted(box.fetched) == ["m3", "new"]
    assert (report.fetched, report.stored, report.gone) == (2, 2, 0)
    assert store.rows["m3"].message.unread is False
    assert store.present() == {"m0", "m1", "m2", "m3", "m4", "new"}


async def test_a_pass_marks_what_it_does_not_come_across_as_gone() -> None:
    box, store = plain_mailbox(5), MemoryStore()
    await run(box, store)
    box.delete("m1")
    # Moved out of the inbox: for a provider like this one it is no longer in the listing.
    box.change("m2", in_inbox=False)
    report = await run(box, store, now=LATER)
    assert store.gone() == {"m1", "m2"}
    assert (report.fetched, report.gone) == (0, 2)
    assert store.rows["m1"].gone_at == LATER


async def test_a_message_that_grows_older_than_the_window_leaves_the_copy() -> None:
    """Nothing would ever look at it again, so the copy would go on saying what was true
    the last time it was seen. With a record of changes it stays, because it is followed."""
    box, store = plain_mailbox(3), MemoryStore()
    await run(box, store, window=timedelta(days=3, hours=1))
    assert store.present() == {"m0", "m1", "m2"}
    report = await run(box, store, now=NOW + timedelta(days=1), window=timedelta(days=3, hours=1))
    assert store.gone() == {"m2"}
    assert (report.fetched, report.gone) == (0, 1)


async def test_a_message_that_comes_back_is_fetched_and_present_again() -> None:
    box, store = plain_mailbox(3), MemoryStore()
    await run(box, store)
    kept = box.messages["m1"]
    box.delete("m1")
    await run(box, store, now=LATER)
    assert store.gone() == {"m1"}
    box.fetched.clear()
    box.deliver(kept)
    await run(box, store, now=LATER + timedelta(minutes=5))
    # Its state is the one that was stored, and still it is not taken for unchanged.
    assert box.fetched == ["m1"]
    assert store.present() == {"m0", "m1", "m2"}


async def test_a_first_pass_is_bounded_and_continues_without_fetching_anything_twice() -> None:
    box, store = plain_mailbox(9), MemoryStore()
    first = await run(box, store, max_fetches=3)
    assert (first.fetched, first.more, first.state.phase) == (4, True, SyncPhase.FULL)
    assert first.state.cursor == "names-1"
    runs = 1 + await until_caught_up(box, store, max_fetches=3)
    assert runs == 3
    assert sorted(box.fetched) == sorted(f"m{n}" for n in range(9))
    assert store.gone() == set()


async def test_a_long_pass_is_bounded_and_marks_nothing_gone_before_it_has_seen_it_all() -> None:
    box, store = plain_mailbox(9), MemoryStore()
    await run(box, store)
    box.delete("m8")
    first = await run(box, store, now=LATER, max_pages=2)
    # Two pages listed, nothing to fetch, and seven messages not yet reached.
    assert (first.fetched, first.gone, first.more) == (0, 0, True)
    assert first.state.phase is SyncPhase.FULL
    assert first.state.full_started_at == LATER
    assert store.gone() == set()
    rest = await run(box, store, now=LATER + timedelta(minutes=1))
    assert (rest.fetched, rest.gone, rest.more) == (0, 1, False)
    # What the first run saw unchanged counts as seen by this pass.
    assert store.gone() == {"m8"}


async def test_a_pass_that_fails_keeps_what_it_stored_and_the_next_run_continues() -> None:
    box, store = plain_mailbox(5), MemoryStore()
    box.fail_at_fetch, box.failure = 4, MailUnavailableError("503")
    with pytest.raises(MailUnavailableError):
        await run(box, store)
    assert len(store.present()) == 3
    report = await run(box, store, now=LATER)
    assert store.present() == {f"m{n}" for n in range(5)}
    # The failed page is listed again, and only what it had not stored is fetched.
    assert report.fetched == 2
    assert store.gone() == set()


async def test_a_clock_set_back_during_a_pass_marks_nothing_as_gone() -> None:
    box, store = plain_mailbox(9), MemoryStore()
    await run(box, store)
    await run(box, store, now=LATER, max_pages=2)
    report = await run(box, store, now=LATER - timedelta(hours=1))
    assert (report.gone, report.more) == (0, False)
    assert store.gone() == set()


async def test_when_the_provider_names_its_messages_anew_everything_is_copied_again() -> None:
    """On an IMAP server a folder can be rebuilt, and then every message has a new number.
    The old ones cannot be found any more. The Message-ID header is what stays."""
    box, store = plain_mailbox(3), MemoryStore()
    await run(box, store)
    box.fetched.clear()
    box.rename_all()
    report = await run(box, store, now=LATER)
    assert report.resynced is True
    assert (report.fetched, report.stored, report.gone) == (3, 3, 3)
    assert store.present() == {"m0*", "m1*", "m2*"}
    assert store.gone() == {"m0", "m1", "m2"}
    assert {store.rows[pid].message.message_id for pid in store.present()} == {
        store.rows[pid].message.message_id for pid in store.gone()
    }
    assert report.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor="names-2")
    # The pass after it is an ordinary one.
    again = await run(box, store, now=LATER + timedelta(minutes=5))
    assert (again.resynced, again.fetched, again.gone) == (False, 0, 0)


async def test_a_pass_under_way_when_the_naming_changes_begins_again() -> None:
    """Where the pass stood was a place in the old naming. Going on from it could skip
    messages, so the run that finds the naming changed starts the pass afresh."""
    box, store = plain_mailbox(7), MemoryStore()
    await run(box, store)
    cut_off = await run(box, store, now=LATER, max_pages=2)
    assert (cut_off.more, cut_off.state.page) == (True, "0:4")
    box.fetched.clear()
    box.listed.clear()
    box.rename_all()
    again = await run(box, store, now=LATER + timedelta(minutes=1))
    assert again.resynced is True
    # Listed from its first page, everything copied under its new name, the old gone.
    assert box.listed[0] is None
    assert (again.fetched, again.gone, again.more) == (7, 7, False)
    assert store.present() == {f"m{n}*" for n in range(7)}
    assert again.state == SyncState(phase=SyncPhase.INCREMENTAL, cursor="names-2")


async def test_a_pass_under_way_goes_on_where_it_stood_while_the_naming_holds() -> None:
    box, store = plain_mailbox(7), MemoryStore()
    await run(box, store)
    await run(box, store, now=LATER, max_pages=2)
    box.listed.clear()
    rest = await run(box, store, now=LATER + timedelta(minutes=1))
    assert (rest.resynced, rest.fetched, rest.more) == (False, 0, False)
    assert box.listed == ["0:4", "0:6"]


async def test_a_resync_where_ids_do_not_last_leaves_nothing_older_in_the_copy() -> None:
    """A provider that keeps a record of changes and can still name its messages anew: an
    IMAP server with CONDSTORE. After that, a kept message from before the window names
    nothing any more. Where IDs last, as with Gmail, the same message stays."""
    for ids_last, left in ((False, {"m0*", "new*"}), (True, {"m0", "m1", "new"})):
        box = FakeMailbox(ids_last=ids_last)
        for n in range(2):
            box.deliver(message(f"m{n}", days_old=n + 1))
        store = MemoryStore()
        await run(box, store, window=timedelta(days=30))
        box.deliver(message("new", days_old=0))
        if ids_last:
            box.forget_history()
        else:
            box.rename_all()
        # A narrower window now: the older message is not listed.
        report = await run(box, store, now=LATER, window=timedelta(days=1, hours=12))
        assert report.resynced is True
        assert store.present() == left, ids_last
        assert report.state.phase is SyncPhase.INCREMENTAL


async def test_a_provider_with_a_record_of_changes_is_never_asked_to_pass_again() -> None:
    """The two ways must not mix: a moving cursor is no reason for Gmail to resync."""
    box, store = mailbox(5), MemoryStore()
    await run(box, store)
    listed = len(box.listed)
    box.deliver(message("new", days_old=0.1))
    report = await run(box, store, now=LATER)
    assert len(box.listed) == listed
    assert (report.resynced, report.fetched) == (False, 1)


def test_a_listing_says_the_state_of_every_message_or_of_none() -> None:
    assert Listing(ids=("a", "b")).stamps == ()
    assert Listing(ids=("a", "b"), stamps=("1", "2")).stamps == ("1", "2")
    with pytest.raises(ValidationError, match="one per ID"):
        Listing(ids=("a", "b"), stamps=("1",))
