"""Authorising a Google mailbox inside its space's worker (ADR 0007), with Google played by
a fake that checks what Google checks. Whatever goes wrong, nothing is stored and a grant
that was given is withdrawn."""

import json
import os
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import asyncpg
import pytest
from temporalio.exceptions import ApplicationError

from apps.shared.space_config import ConfigFileError
from apps.worker import mailbox_auth as mailbox_auth_module
from apps.worker.mailbox_auth import MailboxAuthActivities
from apps.worker.mailbox_messages import (
    AuthOutcome,
    BeginMailboxAuth,
    CompleteMailboxAuth,
    MailboxAuthBegun,
    MailboxAuthResult,
)
from core.domain.mail import Mailbox
from core.domain.space import Space
from db.engine import create_engine
from db.mailbox_credentials import AUTH_FLOWS_TABLE, CREDENTIALS_TABLE, state_hash
from integrations.crypto.envelope import Envelope, KeyRing
from integrations.google.oauth import GMAIL_MODIFY, GoogleOAuth, challenge_of
from tests.db.conftest import Database
from tests.db.workflows.conftest import Bench, MailAuth, mail_auth_for
from tests.fixtures.google_fake import ACCESS_TOKEN, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN

REDIRECT = "http://127.0.0.1:53682"
BOX = "personal_gmail"
ADDRESS = "alex.example@example.com"


async def begin(
    auth: MailAuth, mailbox_id: str = BOX, redirect_uri: str = REDIRECT, space: Space | None = None
) -> MailboxAuthBegun:
    return await auth.activities.begin(
        BeginMailboxAuth(
            space=space or Space.PERSONAL,
            mailbox_id=mailbox_id,
            redirect_uri=redirect_uri,
            requested_by="owner",
        )
    )


async def complete(auth: MailAuth, state: str, code: str = "code-1") -> MailboxAuthResult:
    return await auth.activities.complete(
        CompleteMailboxAuth(space=Space.PERSONAL, state=state, code=code, requested_by="owner")
    )


async def agreed(auth: MailAuth, code: str = "code-1") -> str:
    """Begin an authorisation and have the owner give consent. Returns the state."""
    begun = await begin(auth)
    assert begun.refused is None
    assert begun.authorization_url is not None
    return auth.google.consent(begun.authorization_url, code)["state"]


async def credential(bench: Bench, mailbox_id: str = BOX) -> asyncpg.Record | None:
    return await bench.conn.fetchrow(
        "SELECT * FROM mailbox_credentials WHERE mailbox_id = $1", mailbox_id
    )


async def auth_events(bench: Bench, since: int) -> list[dict[str, Any]]:
    rows = await bench.conn.fetch(
        "SELECT actor, payload FROM audit_events WHERE event_type = 'mailbox_auth' AND seq > $1"
        " ORDER BY seq",
        since,
    )
    return [json.loads(row["payload"]) | {"actor": row["actor"]} for row in rows]


@pytest.fixture
async def since(bench: Bench) -> int:
    """Where the audit log stood before the test. The tests share one database."""
    seq = await bench.conn.fetchval("SELECT coalesce(max(seq), 0) FROM audit_events")
    assert isinstance(seq, int)
    return seq


@pytest.fixture(autouse=True)
async def _no_credential_left(bench: Bench, database: Database) -> None:
    """Each test starts with the mailbox not authorised."""
    owner = await database.connect("af_owner")
    try:
        await owner.execute("ALTER TABLE mailbox_credentials DISABLE ROW LEVEL SECURITY")
        await owner.execute("DELETE FROM mailbox_credentials WHERE mailbox_id = $1", BOX)
    finally:
        await owner.execute("ALTER TABLE mailbox_credentials ENABLE ROW LEVEL SECURITY")
        await owner.close()


# Beginning


async def test_beginning_returns_googles_consent_address_and_keeps_the_verifier_encrypted(
    bench: Bench, mail_auth: MailAuth, since: int
) -> None:
    begun = await begin(mail_auth)
    assert begun.refused is None
    assert begun.state is not None
    assert begun.authorization_url is not None
    assert begun.expires_at is not None
    query = dict(parse_qsl(urlsplit(begun.authorization_url).query))
    assert (query["client_id"], query["redirect_uri"], query["scope"], query["state"]) == (
        CLIENT_ID,
        REDIRECT,
        GMAIL_MODIFY,
        begun.state,
    )
    row = await bench.conn.fetchrow(
        "SELECT *, expires_at - created_at AS lifetime FROM mailbox_auth_flows"
        " WHERE state_hash = $1",
        state_hash(begun.state),
    )
    assert row is not None
    assert (row["mailbox_id"], row["redirect_uri"], row["consumed_at"]) == (BOX, REDIRECT, None)
    assert row["lifetime"].total_seconds() == 600
    assert row["expires_at"] == begun.expires_at
    # The verifier is in the row only encrypted, for this space and this flow. Opened, it is
    # the one whose challenge went to Google.
    envelope = Envelope(row["key_version"], row["wrapped_key"], row["nonce"], row["ciphertext"])
    verifier = mail_auth.keys.open(envelope, table=AUTH_FLOWS_TABLE, record_id=str(row["id"]))
    assert challenge_of(verifier.decode()) == query["code_challenge"]
    assert verifier.decode() not in begun.model_dump_json()
    assert verifier not in bytes(row["ciphertext"])
    assert mail_auth.google.calls == 0
    assert await auth_events(bench, since) == [
        {"mailbox_id": BOX, "stage": "begun", "flow_id": str(row["id"]), "actor": "owner"}
    ]


@pytest.mark.parametrize(
    ("mailbox_id", "redirect_uri", "refused"),
    [
        ("personal_icloud", REDIRECT, AuthOutcome.NOT_A_GOOGLE_MAILBOX),
        ("synaption_workspace", REDIRECT, AuthOutcome.UNKNOWN_MAILBOX),
        ("nobody", REDIRECT, AuthOutcome.UNKNOWN_MAILBOX),
        (BOX, "http://evil.example:53682", AuthOutcome.BAD_REDIRECT),
        (BOX, "https://127.0.0.1:53682", AuthOutcome.BAD_REDIRECT),
        (BOX, "http://127.0.0.1:53682/next", AuthOutcome.BAD_REDIRECT),
    ],
)
async def test_an_authorisation_that_cannot_begin_opens_nothing(
    bench: Bench, mail_auth: MailAuth, mailbox_id: str, redirect_uri: str, refused: AuthOutcome
) -> None:
    before = await bench.conn.fetchval("SELECT count(*) FROM mailbox_auth_flows")
    begun = await begin(mail_auth, mailbox_id, redirect_uri)
    assert begun == MailboxAuthBegun(refused=refused)
    assert await bench.conn.fetchval("SELECT count(*) FROM mailbox_auth_flows") == before
    assert mail_auth.google.calls == 0


async def test_a_worker_answers_only_for_its_own_space(mail_auth: MailAuth) -> None:
    with pytest.raises(ApplicationError, match="wrong_space"):
        await begin(mail_auth, space=Space.SYNAPTION)
    with pytest.raises(ApplicationError, match="wrong_space"):
        await mail_auth.activities.complete(
            CompleteMailboxAuth(
                space=Space.SYNAPTION, state="s" * 43, code="c", requested_by="owner"
            )
        )
    with pytest.raises(ValueError, match="its own space's key"):
        MailboxAuthActivities(
            space=Space.SYNAPTION,
            engine=mail_auth.activities._engine,  # pyright: ignore[reportPrivateUsage]
            mailboxes=list,
            keys=mail_auth.keys,
            google=None,
        )


# Completing


async def test_the_token_is_kept_encrypted_once_google_confirms_the_account_and_the_scope(
    bench: Bench, mail_auth: MailAuth, since: int
) -> None:
    state = await agreed(mail_auth)
    result = await complete(mail_auth, state)
    assert result == MailboxAuthResult(outcome=AuthOutcome.AUTHORISED, mailbox_id=BOX)
    row = await credential(bench)
    assert row is not None
    assert (row["kind"], row["scopes"], row["refused_at"]) == (
        "google_refresh_token",
        GMAIL_MODIFY,
        None,
    )
    envelope = Envelope(row["key_version"], row["wrapped_key"], row["nonce"], row["ciphertext"])
    opened = mail_auth.keys.open(envelope, table=CREDENTIALS_TABLE, record_id=BOX)
    assert opened.decode() == REFRESH_TOKEN
    # Nothing in the row is the token, and nothing withdrew the grant.
    assert REFRESH_TOKEN not in str(dict(row))
    assert REFRESH_TOKEN.encode() not in bytes(row["ciphertext"])
    assert mail_auth.google.revoked == []
    assert len(mail_auth.google.exchanges) == 1
    events = await auth_events(bench, since)
    assert [(e["stage"], e["actor"]) for e in events] == [
        ("begun", "owner"),
        ("authorised", "owner"),
    ]
    assert events[1] == {
        "mailbox_id": BOX,
        "stage": "authorised",
        "outcome": "authorised",
        "flow_id": events[0]["flow_id"],
        "key_version": 1,
        "actor": "owner",
    }
    # The log names the mailbox by its ID. No token and no address is in it.
    logged = json.dumps(events)
    for secret in (REFRESH_TOKEN, ACCESS_TOKEN, ADDRESS, "code-1"):
        assert secret not in logged


async def test_google_reporting_the_address_in_another_case_is_the_same_account(
    bench: Bench, mail_auth: MailAuth
) -> None:
    mail_auth.google.account = ADDRESS.upper()
    assert (await complete(mail_auth, await agreed(mail_auth))).outcome is AuthOutcome.AUTHORISED
    assert await credential(bench) is not None


REFUSALS: list[tuple[str, dict[str, Any], AuthOutcome, str | None]] = [
    # (what is wrong, how the fake Google differs, the outcome, what is withdrawn)
    (
        "another account",
        {"account": "someone.else@example.com"},
        AuthOutcome.WRONG_ACCOUNT,
        REFRESH_TOKEN,
    ),
    (
        "a longer address",
        {"account": ADDRESS + ".evil.example"},
        AuthOutcome.WRONG_ACCOUNT,
        REFRESH_TOKEN,
    ),
    (
        "more scopes",
        {"scope": f"{GMAIL_MODIFY} https://mail.google.com/"},
        AuthOutcome.WRONG_SCOPES,
        REFRESH_TOKEN,
    ),
    (
        "another scope",
        {"scope": "https://www.googleapis.com/auth/gmail.readonly"},
        AuthOutcome.WRONG_SCOPES,
        REFRESH_TOKEN,
    ),
    ("no scope", {"scope": ""}, AuthOutcome.WRONG_SCOPES, REFRESH_TOKEN),
    ("no refresh token", {"refresh_token": None}, AuthOutcome.NO_REFRESH_TOKEN, ACCESS_TOKEN),
    ("profile down", {"profile_failure": "down"}, AuthOutcome.GOOGLE_UNREACHABLE, REFRESH_TOKEN),
    ("profile error", {"profile_failure": 500}, AuthOutcome.GOOGLE_UNREACHABLE, REFRESH_TOKEN),
    ("token endpoint down", {"token_failure": "down"}, AuthOutcome.GOOGLE_UNREACHABLE, None),
    ("token endpoint error", {"token_failure": 503}, AuthOutcome.GOOGLE_UNREACHABLE, None),
]


@pytest.mark.parametrize(
    ("differs", "outcome", "withdrawn"),
    [pytest.param(d, o, w, id=name) for name, d, o, w in REFUSALS],
)
async def test_a_grant_that_is_not_what_was_asked_for_is_withdrawn_and_nothing_is_stored(
    bench: Bench,
    mail_auth: MailAuth,
    since: int,
    differs: dict[str, Any],
    outcome: AuthOutcome,
    withdrawn: str | None,
) -> None:
    state = await agreed(mail_auth)
    for name, value in differs.items():
        setattr(mail_auth.google, name, value)
    result = await complete(mail_auth, state)
    assert result == MailboxAuthResult(outcome=outcome, mailbox_id=BOX)
    assert await credential(bench) is None
    assert mail_auth.google.revoked == ([] if withdrawn is None else [withdrawn])
    refused = (await auth_events(bench, since))[-1]
    expected: dict[str, Any] = {
        "mailbox_id": BOX,
        "stage": "refused",
        "outcome": outcome.value,
        "actor": "owner",
    }
    if withdrawn is not None:
        expected["revoked"] = True
    assert refused == expected
    # Used up: the same state does not get a second try.
    again = await complete(mail_auth, state)
    assert again.outcome is AuthOutcome.UNKNOWN_FLOW
    assert len(mail_auth.google.exchanges) == 1


async def test_a_withdrawal_google_does_not_confirm_is_on_record(
    bench: Bench, mail_auth: MailAuth, since: int
) -> None:
    state = await agreed(mail_auth)
    mail_auth.google.account = "someone.else@example.com"
    mail_auth.google.revoke_failure = 503
    assert (await complete(mail_auth, state)).outcome is AuthOutcome.WRONG_ACCOUNT
    assert (await auth_events(bench, since))[-1]["revoked"] is False
    assert await credential(bench) is None


@pytest.mark.parametrize("wrong", ["code", "verifier"])
async def test_a_code_google_refuses_stores_nothing(
    bench: Bench, mail_auth: MailAuth, since: int, wrong: str
) -> None:
    """A code that was not issued for this consent, or a verifier that does not fit the
    challenge: Google says no, and its reason is logged as the short code it gives."""
    state = await agreed(mail_auth)
    if wrong == "verifier":
        # Someone replaced the stored verifier's flow with one of their own key.
        mail_auth.google._consents["code-1"].challenge = "x" * 43  # pyright: ignore[reportPrivateUsage]
    result = await complete(mail_auth, state, "code-1" if wrong == "verifier" else "code-9")
    assert result == MailboxAuthResult(outcome=AuthOutcome.GOOGLE_REFUSED, mailbox_id=BOX)
    assert await credential(bench) is None
    assert mail_auth.google.revoked == []
    assert (await auth_events(bench, since))[-1] == {
        "mailbox_id": BOX,
        "stage": "refused",
        "outcome": "google_refused",
        "google_error": "invalid_grant",
        "actor": "owner",
    }


async def test_a_state_nobody_began_with_reaches_neither_google_nor_the_store(
    bench: Bench, mail_auth: MailAuth, since: int
) -> None:
    await agreed(mail_auth)
    result = await complete(mail_auth, "state-" + "x" * 40)
    assert result == MailboxAuthResult(outcome=AuthOutcome.UNKNOWN_FLOW, mailbox_id=None)
    assert mail_auth.google.calls == 0
    assert await credential(bench) is None
    assert (await auth_events(bench, since))[-1] == {
        "mailbox_id": None,
        "stage": "refused",
        "outcome": "unknown_flow",
        "actor": "owner",
    }


async def test_an_authorisation_works_once(bench: Bench, mail_auth: MailAuth) -> None:
    state = await agreed(mail_auth)
    assert (await complete(mail_auth, state)).outcome is AuthOutcome.AUTHORISED
    stored = await credential(bench)
    again = await complete(mail_auth, state)
    assert again == MailboxAuthResult(outcome=AuthOutcome.UNKNOWN_FLOW, mailbox_id=None)
    assert len(mail_auth.google.exchanges) == 1
    assert await credential(bench) == stored


async def test_an_authorisation_past_its_ten_minutes_is_refused_before_google_is_asked(
    bench: Bench, mail_auth: MailAuth, database: Database
) -> None:
    state = await agreed(mail_auth)
    owner = await database.connect("af_owner")
    try:
        # Only a test moves time. The owner role owns the table and belongs to no space.
        await owner.execute("ALTER TABLE mailbox_auth_flows DISABLE ROW LEVEL SECURITY")
        await owner.execute(
            "UPDATE mailbox_auth_flows SET created_at = now() - interval '11 minutes',"
            " expires_at = now() - interval '1 second' WHERE state_hash = $1",
            state_hash(state),
        )
    finally:
        await owner.execute("ALTER TABLE mailbox_auth_flows ENABLE ROW LEVEL SECURITY")
        await owner.close()
    result = await complete(mail_auth, state)
    assert result == MailboxAuthResult(outcome=AuthOutcome.EXPIRED, mailbox_id=BOX)
    assert mail_auth.google.calls == 0
    assert await credential(bench) is None
    assert (await complete(mail_auth, state)).outcome is AuthOutcome.UNKNOWN_FLOW


async def test_a_state_of_one_space_completes_nothing_in_the_other(
    bench: Bench, mail_auth: MailAuth, database: Database
) -> None:
    """The synaption worker is handed the state and a valid code of a personal
    authorisation. It finds no such authorisation and asks Google nothing."""
    state = await agreed(mail_auth)
    engine = create_engine(database.space_url(Space.SYNAPTION))
    other = mail_auth_for(Space.SYNAPTION, engine, mail_auth.imap, mail_auth.smtp)
    other.google._consents = mail_auth.google._consents  # pyright: ignore[reportPrivateUsage]
    try:
        result = await other.activities.complete(
            CompleteMailboxAuth(
                space=Space.SYNAPTION, state=state, code="code-1", requested_by="owner"
            )
        )
        assert result.outcome is AuthOutcome.UNKNOWN_FLOW
        assert other.google.calls == 0
    finally:
        await other.http.aclose()
        await other.gmail_http.aclose()
        await engine.dispose()
    # It is still there for the space it belongs to.
    assert (await complete(mail_auth, state)).outcome is AuthOutcome.AUTHORISED
    assert await credential(bench) is not None


async def test_a_mailbox_taken_out_of_the_configuration_meanwhile_is_not_authorised(
    bench: Bench, mail_auth: MailAuth
) -> None:
    state = await agreed(mail_auth)
    mail_auth.mailboxes[:] = [m for m in mail_auth.mailboxes if m.id != BOX]
    result = await complete(mail_auth, state)
    assert result == MailboxAuthResult(outcome=AuthOutcome.UNKNOWN_MAILBOX, mailbox_id=BOX)
    assert mail_auth.google.calls == 0
    assert await credential(bench) is None


async def test_a_configuration_that_cannot_be_read_authorises_nothing(
    bench: Bench, mail_auth: MailAuth
) -> None:
    """The mailboxes file is broken, at the start or in the middle. The worker says it is
    not set up, and does not mistake that for a mailbox that does not exist."""
    state = await agreed(mail_auth)

    def broken() -> list[Mailbox]:
        raise ConfigFileError("spaces/personal/mailboxes.yaml: not valid YAML")

    unreadable = MailboxAuthActivities(
        space=Space.PERSONAL,
        engine=bench.engine,
        mailboxes=broken,
        keys=mail_auth.keys,
        google=GoogleOAuth(CLIENT_ID, CLIENT_SECRET, mail_auth.http),
    )
    begun = await unreadable.begin(
        BeginMailboxAuth(
            space=Space.PERSONAL, mailbox_id=BOX, redirect_uri=REDIRECT, requested_by="owner"
        )
    )
    assert begun == MailboxAuthBegun(refused=AuthOutcome.NOT_CONFIGURED)
    result = await unreadable.complete(
        CompleteMailboxAuth(space=Space.PERSONAL, state=state, code="code-1", requested_by="owner")
    )
    assert result == MailboxAuthResult(outcome=AuthOutcome.NOT_CONFIGURED, mailbox_id=BOX)
    assert mail_auth.google.calls == 0
    assert await credential(bench) is None


async def test_a_worker_whose_key_changed_meanwhile_cannot_complete(
    bench: Bench, mail_auth: MailAuth
) -> None:
    state = await agreed(mail_auth)
    restarted = MailboxAuthActivities(
        space=Space.PERSONAL,
        engine=bench.engine,
        mailboxes=lambda: mail_auth.mailboxes,
        keys=KeyRing(Space.PERSONAL, {1: os.urandom(32)}),
        google=GoogleOAuth(CLIENT_ID, CLIENT_SECRET, mail_auth.http),
    )
    result = await restarted.complete(
        CompleteMailboxAuth(space=Space.PERSONAL, state=state, code="code-1", requested_by="owner")
    )
    assert result == MailboxAuthResult(outcome=AuthOutcome.NOT_CONFIGURED, mailbox_id=BOX)
    assert mail_auth.google.calls == 0
    assert await credential(bench) is None


async def test_a_token_that_could_not_be_stored_is_withdrawn(
    bench: Bench, mail_auth: MailAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Google has issued the token and the database refuses the write. A token nobody has a
    record of must not stay valid."""
    state = await agreed(mail_auth)

    async def fails(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(mailbox_auth_module, "store_credential", fails)
    with pytest.raises(ConnectionError):
        await complete(mail_auth, state)
    assert mail_auth.google.revoked == [REFRESH_TOKEN]
    assert await credential(bench) is None


async def test_authorising_again_replaces_the_token_and_clears_a_refusal(
    bench: Bench, mail_auth: MailAuth
) -> None:
    assert (await complete(mail_auth, await agreed(mail_auth))).outcome is AuthOutcome.AUTHORISED
    await bench.conn.execute(
        "UPDATE mailbox_credentials SET refused_at = now() WHERE mailbox_id = $1", BOX
    )
    mail_auth.google.refresh_token = "1//synthetic-refresh-token-0002"
    state = await agreed(mail_auth, "code-2")
    assert (await complete(mail_auth, state, "code-2")).outcome is AuthOutcome.AUTHORISED
    row = await credential(bench)
    assert row is not None
    assert row["refused_at"] is None
    envelope = Envelope(row["key_version"], row["wrapped_key"], row["nonce"], row["ciphertext"])
    opened = mail_auth.keys.open(envelope, table=CREDENTIALS_TABLE, record_id=BOX)
    assert opened.decode() == "1//synthetic-refresh-token-0002"


async def test_each_beginning_is_an_authorisation_of_its_own(
    bench: Bench, mail_auth: MailAuth
) -> None:
    """A repeated activity, or the owner starting twice, opens two flows. Each state fits
    only its own verifier."""
    first = await begin(mail_auth)
    second = await begin(mail_auth)
    assert first.state != second.state
    assert first.authorization_url is not None
    assert second.authorization_url is not None
    mail_auth.google.consent(first.authorization_url, "code-a")
    mail_auth.google.consent(second.authorization_url, "code-b")
    # The second state with the first consent's code: Google refuses the verifier.
    assert second.state is not None
    assert first.state is not None
    crossed = await complete(mail_auth, second.state, "code-a")
    assert crossed.outcome is AuthOutcome.GOOGLE_REFUSED
    assert (await complete(mail_auth, first.state, "code-a")).outcome is AuthOutcome.AUTHORISED
