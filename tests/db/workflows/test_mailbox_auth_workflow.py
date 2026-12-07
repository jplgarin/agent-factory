"""The whole authorisation of a mailbox (ADR 0007): the owner's two requests go through the
real gateway, Temporal carries them to the space's worker, and the worker talks to a fake
Google. What matters most is what each party gets to see."""

import asyncio
import base64
from typing import Any

import httpx
import pytest

from apps.worker import mailbox_auth as mailbox_auth_module
from apps.worker.mailbox_messages import BEGIN_WORKFLOW, COMPLETE_WORKFLOW
from db.mailbox_credentials import AUTH_FLOWS_TABLE, CREDENTIALS_TABLE, state_hash
from integrations.crypto.envelope import Envelope
from tests.db.workflows.conftest import Harness, MailAuth
from tests.fixtures.google_fake import ACCESS_TOKEN, CLIENT_SECRET, REFRESH_TOKEN

REDIRECT = "http://127.0.0.1:53682"
BOX = "personal_gmail"
ADDRESS = "alex.example@example.com"


def _payloads(value: Any) -> list[str]:
    """Every payload in a workflow history, decoded: what Temporal stores of a workflow."""
    found: list[str] = []
    if isinstance(value, dict):
        data = value.get("data")
        if isinstance(data, str) and "metadata" in value:
            found.append(base64.b64decode(data).decode(errors="replace"))
        for inner in value.values():
            found += _payloads(inner)
    elif isinstance(value, list):
        for inner in value:
            found += _payloads(inner)
    return found


async def _histories(harness: Harness) -> dict[str, str]:
    """The stored payloads of the two authorisation workflows, by workflow type."""
    async with asyncio.timeout(30):
        while True:
            found: dict[str, str] = {}
            async for execution in harness.client.list_workflows(
                f"WorkflowType = '{BEGIN_WORKFLOW}' OR WorkflowType = '{COMPLETE_WORKFLOW}'"
            ):
                history = await harness.client.get_workflow_handle(
                    execution.id, run_id=execution.run_id
                ).fetch_history()
                found[execution.workflow_type] = "\n".join(_payloads(history.to_json_dict()))
            if len(found) == 2:
                return found
            await asyncio.sleep(0.2)


async def test_a_mailbox_is_authorised_through_the_gateway_and_no_secret_leaves_its_worker(
    harness: Harness, mail_auth: MailAuth, gateway: httpx.AsyncClient
) -> None:
    started = await gateway.post(
        "/oauth/google/start", json={"mailbox_id": BOX, "redirect_uri": REDIRECT}
    )
    assert started.status_code == 200, started.text
    flow = started.json()
    row = await harness.conn.fetchrow(
        "SELECT * FROM mailbox_auth_flows WHERE state_hash = $1", state_hash(flow["state"])
    )
    assert row is not None
    envelope = Envelope(row["key_version"], row["wrapped_key"], row["nonce"], row["ciphertext"])
    verifier = mail_auth.keys.open(
        envelope, table=AUTH_FLOWS_TABLE, record_id=str(row["id"])
    ).decode()

    answer = mail_auth.google.consent(flow["authorization_url"])
    assert answer["state"] == flow["state"]
    done = await gateway.post("/oauth/google/complete", json=answer)
    assert (done.status_code, done.json()) == (200, {"mailbox_id": BOX, "outcome": "authorised"})

    stored = await harness.conn.fetchrow(
        "SELECT * FROM mailbox_credentials WHERE mailbox_id = $1", BOX
    )
    assert stored is not None
    kept = Envelope(
        stored["key_version"], stored["wrapped_key"], stored["nonce"], stored["ciphertext"]
    )
    opened = mail_auth.keys.open(kept, table=CREDENTIALS_TABLE, record_id=BOX)
    assert opened.decode() == REFRESH_TOKEN

    # What the owner's machine saw: the consent address and a confirmation.
    seen_by_owner = started.text + done.text
    # What Temporal keeps: the state, the consent address and the single-use code.
    histories = await _histories(harness)
    assert flow["state"] in histories[BEGIN_WORKFLOW]
    assert answer["code"] in histories[COMPLETE_WORKFLOW]
    kept_by_temporal = "\n".join(histories.values())
    # Neither holds the verifier, a token, the client secret or the mailbox's address.
    for secret in (verifier, REFRESH_TOKEN, ACCESS_TOKEN, CLIENT_SECRET, ADDRESS):
        assert secret not in seen_by_owner
        assert secret not in kept_by_temporal
    # A code that was used is worth nothing: the same request again finds no authorisation.
    again = await gateway.post("/oauth/google/complete", json=answer)
    assert (again.status_code, again.json()["detail"]["outcome"]) == (404, "unknown_flow")
    assert len(mail_auth.google.exchanges) == 1


async def test_consent_by_another_account_is_refused_through_the_gateway(
    harness: Harness, mail_auth: MailAuth, gateway: httpx.AsyncClient
) -> None:
    before = await harness.conn.fetchval(
        "SELECT updated_at FROM mailbox_credentials WHERE mailbox_id = $1", BOX
    )
    started = await gateway.post(
        "/oauth/google/start", json={"mailbox_id": BOX, "redirect_uri": REDIRECT}
    )
    mail_auth.google.account = "someone.else@example.com"
    answer = mail_auth.google.consent(started.json()["authorization_url"])
    refused = await gateway.post("/oauth/google/complete", json=answer)
    assert refused.status_code == 409
    assert refused.json() == {"detail": {"outcome": "wrong_account", "mailbox_id": BOX}}
    # The answer names no account, and nothing was stored or changed.
    assert "someone.else" not in refused.text
    assert mail_auth.google.revoked == [REFRESH_TOKEN]
    after = await harness.conn.fetchval(
        "SELECT updated_at FROM mailbox_credentials WHERE mailbox_id = $1", BOX
    )
    assert after == before


async def test_a_mailbox_that_is_not_the_spaces_is_refused_by_its_worker(
    harness: Harness, gateway: httpx.AsyncClient
) -> None:
    """The gateway does not know which mailboxes exist. The worker of the token's space
    does, and it has no mailbox of the other space."""
    for mailbox_id, status, outcome in (
        ("synaption_workspace", 404, "unknown_mailbox"),
        ("personal_icloud", 409, "not_a_google_mailbox"),
    ):
        response = await gateway.post(
            "/oauth/google/start", json={"mailbox_id": mailbox_id, "redirect_uri": REDIRECT}
        )
        assert response.status_code == status
        assert response.json() == {"detail": {"outcome": outcome, "mailbox_id": mailbox_id}}


async def test_a_completion_that_fails_inside_the_worker_is_tried_once_and_not_claimed(
    harness: Harness,
    mail_auth: MailAuth,
    gateway: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Google's code works once. If the worker fails after the exchange, a second attempt
    could only be refused, and the owner would be told the authorisation never existed. So
    there is one attempt, the token is withdrawn, and the owner is told to start again."""

    async def fails(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("the database went away")

    started = await gateway.post(
        "/oauth/google/start", json={"mailbox_id": BOX, "redirect_uri": REDIRECT}
    )
    answer = mail_auth.google.consent(started.json()["authorization_url"])
    monkeypatch.setattr(mailbox_auth_module, "store_credential", fails)
    response = await gateway.post("/oauth/google/complete", json=answer)
    assert response.status_code == 503
    assert response.json() == {"detail": "the space's worker did not answer; start again"}
    assert len(mail_auth.google.exchanges) == 1
    assert mail_auth.google.revoked == [REFRESH_TOKEN]
