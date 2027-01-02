"""One insert per space-scoped table, run as a space role. test_isolation checks this covers every
table the catalog reports, so a new table needs a seed here before its isolation is tested."""

import hashlib
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from itertools import count

import asyncpg

from core.domain.space import Space

Seed = Callable[[asyncpg.Connection, Space], Awaitable[None]]
BUDGET = json.dumps({"max_steps": 4, "max_tokens": 1000, "max_cost_usd": "0.1", "timeout_s": 60})


async def task(
    conn: asyncpg.Connection, space: Space, parent: uuid.UUID | None = None
) -> uuid.UUID:
    task_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tasks (id, space, origin, requested_by, agent_id, input, priority, budget,"
        " status, parent_task_id) VALUES ($1, $2, $3, 'owner', $4, '{}', 'normal', $5,"
        " 'pending', $6)",
        task_id,
        space.value,
        "agent" if parent else "api",
        f"email.{space.value}",
        BUDGET,
        parent,
    )
    return task_id


async def run(
    conn: asyncpg.Connection, space: Space, task_id: uuid.UUID | None = None
) -> uuid.UUID:
    task_id = task_id or await task(conn, space)
    run_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO runs (id, space, task_id, agent_id, status, started_at)"
        " VALUES ($1, $2, $3, $4, 'running', now())",
        run_id,
        space.value,
        task_id,
        f"email.{space.value}",
    )
    return run_id


async def step(conn: asyncpg.Connection, space: Space, run_id: uuid.UUID | None = None) -> None:
    run_id = run_id or await run(conn, space)
    await conn.execute(
        "INSERT INTO steps (id, space, run_id, step_no, kind, name, input, input_tokens,"
        " output_tokens, cost_usd, latency_ms) VALUES ($1, $2, $3, 0, 'tool', 'mail.search',"
        " '{}', 0, 0, 0, 5)",
        uuid.uuid4(),
        space.value,
        run_id,
    )


async def approval(
    conn: asyncpg.Connection,
    space: Space,
    task_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
) -> None:
    task_id = task_id or await task(conn, space)
    run_id = run_id or await run(conn, space, task_id)
    await conn.execute(
        "INSERT INTO approvals (id, space, task_id, run_id, call_id, tool, payload, status,"
        " requested_at, expires_at) VALUES ($1, $2, $3, $4, 'c1', 'mail.send_draft', '{}',"
        " 'pending', now(), now() + interval '1 day')",
        uuid.uuid4(),
        space.value,
        task_id,
        run_id,
    )


async def tool_effect(
    conn: asyncpg.Connection, space: Space, run_id: uuid.UUID | None = None
) -> str:
    run_id = run_id or await run(conn, space)
    key = f"{run_id}:0:mail.search"
    await conn.execute(
        "INSERT INTO tool_effects (space, idempotency_key, run_id, step_no, tool,"
        " arguments_sha256, status) VALUES ($1, $2, $3, 0, 'mail.search', $4, 'started')",
        space.value,
        key,
        run_id,
        hashlib.sha256(b"{}").digest(),
    )
    return key


async def finish_run(conn: asyncpg.Connection, run_id: uuid.UUID, status: str = "done") -> None:
    """End a run the way a worker does: status, time and result together."""
    await conn.execute(
        "UPDATE runs SET status = $2, finished_at = now(), result = '{}' WHERE id = $1",
        run_id,
        status,
    )


async def message_content(conn: asyncpg.Connection, space: Space) -> None:
    body = f"synthetic body {uuid.uuid4()}".encode()
    await conn.execute(
        "INSERT INTO message_content (space, content_hash, content) VALUES ($1, $2, $3)",
        space.value,
        hashlib.sha256(body).digest(),
        body,
    )


async def memory_item(conn: asyncpg.Connection, space: Space) -> None:
    content = f"synthetic fact {uuid.uuid4()}"
    await conn.execute(
        "INSERT INTO memory_items (id, space, kind, content, content_hash, source_kind,"
        " source_ref, created_by_agent, confidence, trust, embedding, embedding_model,"
        " embedding_dim) VALUES ($1, $2, 'fact', $3, $4, 'owner', 'seed', $5, 0.9, 'trusted',"
        " $6::vector, 'seed-model', 384)",
        uuid.uuid4(),
        space.value,
        content,
        hashlib.sha256(content.encode()).digest(),
        f"email.{space.value}",
        "[" + ",".join(["0.05"] * 384) + "]",
    )


async def memory_episode(
    conn: asyncpg.Connection, space: Space, run_id: uuid.UUID | None = None
) -> None:
    run_id = run_id or await run(conn, space)
    await conn.execute(
        "INSERT INTO memory_episodes (id, space, run_id, topic, summary, trust)"
        " VALUES ($1, $2, $3, 'seed', 'synthetic summary', 'trusted')",
        uuid.uuid4(),
        space.value,
        run_id,
    )


async def audit_event(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO audit_events (space, event_type, actor, payload)"
        " VALUES ($1, 'task_created', 'test', '{}')",
        space.value,
    )


async def _task(conn: asyncpg.Connection, space: Space) -> None:
    await task(conn, space)


async def _run(conn: asyncpg.Connection, space: Space) -> None:
    await run(conn, space)


async def _approval(conn: asyncpg.Connection, space: Space) -> None:
    await approval(conn, space)


async def _tool_effect(conn: asyncpg.Connection, space: Space) -> None:
    await tool_effect(conn, space)


async def _chain_head(conn: asyncpg.Connection, space: Space) -> None:
    # Heads are created by the migration; nobody inserts them. Appending moves the head.
    await audit_event(conn, space)


async def agent_pause(conn: asyncpg.Connection, space: Space, paused: bool = False) -> None:
    await conn.execute(
        "INSERT INTO agent_pauses (space, scope, paused, changed_by) VALUES ($1, $2, $3, 'owner')",
        space.value,
        f"seed.{space.value}",
        paused,
    )


async def _agent_pause(conn: asyncpg.Connection, space: Space) -> None:
    await agent_pause(conn, space)


ENVELOPE_COLUMNS = "key_version, wrapped_key, nonce, ciphertext"


def envelope_values() -> tuple[int, bytes, bytes, bytes]:
    """Random bytes in the shape of a stored secret. Nothing decrypts them."""
    return 1, os.urandom(60), os.urandom(12), os.urandom(48)


async def mailbox_credential(
    conn: asyncpg.Connection, space: Space, mailbox_id: str | None = None
) -> str:
    mailbox_id = mailbox_id or f"box_{uuid.uuid4().hex[:12]}"
    await conn.execute(
        f"INSERT INTO mailbox_credentials (space, mailbox_id, kind, scopes, {ENVELOPE_COLUMNS})"
        " VALUES ($1, $2, 'google_refresh_token', 'scope', $3, $4, $5, $6)",
        space.value,
        mailbox_id,
        *envelope_values(),
    )
    return mailbox_id


async def mailbox_auth_flow(
    conn: asyncpg.Connection, space: Space, minutes: int = 10
) -> tuple[uuid.UUID, bytes]:
    flow_id, state_hash = uuid.uuid4(), os.urandom(32)
    await conn.execute(
        "INSERT INTO mailbox_auth_flows (space, id, mailbox_id, state_hash, redirect_uri,"
        f" {ENVELOPE_COLUMNS}, expires_at) VALUES ($1, $2, 'personal_gmail', $3,"
        " 'http://127.0.0.1:53682', $4, $5, $6, $7, now() + make_interval(mins => $8))",
        space.value,
        flow_id,
        state_hash,
        *envelope_values(),
        minutes,
    )
    return flow_id, state_hash


async def _mailbox_credential(conn: asyncpg.Connection, space: Space) -> None:
    await mailbox_credential(conn, space)


async def _mailbox_auth_flow(conn: asyncpg.Connection, space: Space) -> None:
    await mailbox_auth_flow(conn, space)


async def mail_sync_state(
    conn: asyncpg.Connection, space: Space, mailbox_id: str | None = None
) -> str:
    mailbox_id = mailbox_id or f"box_{uuid.uuid4().hex[:12]}"
    await conn.execute(
        "INSERT INTO mail_sync_state (space, mailbox_id, phase) VALUES ($1, $2, 'full')",
        space.value,
        mailbox_id,
    )
    return mailbox_id


async def mail_message(
    conn: asyncpg.Connection,
    space: Space,
    mailbox_id: str | None = None,
    provider_id: str | None = None,
) -> tuple[str, str]:
    mailbox_id = mailbox_id or f"box_{uuid.uuid4().hex[:12]}"
    provider_id = provider_id or uuid.uuid4().hex
    await conn.execute(
        "INSERT INTO mail_messages (space, mailbox_id, provider_id, sender, recipients, subject,"
        " snippet, received_at, labels, in_inbox, in_sent, unread, size_bytes, seen_at)"
        " VALUES ($1, $2, $3, 'Sam Sender <sam@example.com>', '{alex.example@example.com}',"
        " 'A synthetic subject', 'A synthetic snippet', now(), '{INBOX}', true, false, true,"
        " 2048, now())",
        space.value,
        mailbox_id,
        provider_id,
    )
    return mailbox_id, provider_id


async def _mail_action(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO mail_actions (space, mailbox_id, provider_id, action, labels, shadow, last_at)"
        " VALUES ($1, $2, $3, 'mark_read', '{}', true, now())",
        space.value,
        f"box_{uuid.uuid4().hex[:12]}",
        uuid.uuid4().hex,
    )


# A day of its own for each seeded message: one space says one thing about one day. They
# start before any day tests/db/days.py gives out, and before what a test adds to one.
_FIRST_DAY = date(1900, 1, 1)
_DAYS = count()


# A number of its own for each seeded message of the owner's.
_UPDATES = count(1)


async def _inbound_message(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO inbound_messages (space, id, channel, update_id, day, sent_at, text)"
        " VALUES ($1, $2, 'telegram', $3, $4, now(), 'help')",
        space.value,
        uuid.uuid4(),
        next(_UPDATES),
        date(2026, 1, 1),
    )


async def _outbound_message(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO outbound_messages (space, id, channel, kind, covers, text)"
        " VALUES ($1, $2, 'telegram', 'brief', $3, 'Mail of a day.')",
        space.value,
        uuid.uuid4(),
        _FIRST_DAY + timedelta(days=next(_DAYS)),
    )


async def _news_brief(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO news_briefs (space, id, day, slot) VALUES ($1, $2, $3, 0)",
        space.value,
        uuid.uuid4(),
        _FIRST_DAY + timedelta(days=next(_DAYS)),
    )


async def _market_brief(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO market_briefs (space, id, day, slot) VALUES ($1, $2, $3, 0)",
        space.value,
        uuid.uuid4(),
        _FIRST_DAY + timedelta(days=next(_DAYS)),
    )


async def _fact(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO facts (space, id, day, slot, topic) VALUES ($1, $2, $3, 0, 'history')",
        space.value,
        uuid.uuid4(),
        _FIRST_DAY + timedelta(days=next(_DAYS)),
    )


async def _mail_draft(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO mail_drafts (space, mailbox_id, draft_key, shadow, reply_to, body_hash,"
        " last_at) VALUES ($1, $2, $3, true, $4, $5, now())",
        space.value,
        f"box_{uuid.uuid4().hex[:12]}",
        uuid.uuid4().hex + uuid.uuid4().hex,
        uuid.uuid4().hex,
        hashlib.sha256(b"a synthetic draft").digest(),
    )


async def _mail_send(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO mail_sends (space, mailbox_id, draft_key, seal, asked_by)"
        " VALUES ($1, $2, $3, $4, 'owner')",
        space.value,
        f"box_{uuid.uuid4().hex[:12]}",
        uuid.uuid4().hex + uuid.uuid4().hex,
        uuid.uuid4().hex + uuid.uuid4().hex,
    )


async def _mail_triage(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO mail_triage (space, mailbox_id, provider_id, task_id) VALUES ($1, $2, $3, $4)",
        space.value,
        f"box_{uuid.uuid4().hex[:12]}",
        uuid.uuid4().hex,
        uuid.uuid4(),
    )


async def _job_scan(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO job_scan (space, mailbox_id, seen_until, last_id) VALUES ($1, $2, now(), 'm')",
        space.value,
        f"box_{uuid.uuid4().hex[:12]}",
    )


async def _job_application(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO job_applications (space, id, company, role)"
        " VALUES ($1, $2, 'Acme', 'Engineer')",
        space.value,
        uuid.uuid4(),
    )


async def _job_mail(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO job_mail (space, mailbox_id, provider_id, sent_by_owner, occurred_at)"
        " VALUES ($1, $2, $3, false, now())",
        space.value,
        f"box_{uuid.uuid4().hex[:12]}",
        uuid.uuid4().hex,
    )


async def _mail_sync_state(conn: asyncpg.Connection, space: Space) -> None:
    await mail_sync_state(conn, space)


async def _mail_message(conn: asyncpg.Connection, space: Space) -> None:
    await mail_message(conn, space)


async def mail_send_order(
    conn: asyncpg.Connection,
    space: Space,
    draft_key: str | None = None,
    seal: str | None = None,
) -> uuid.UUID:
    """The owner's order to send a draft, as the gateway writes it."""
    order_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO mail_send_orders (id, space, draft_key, seal, asked_by)"
        " VALUES ($1, $2, $3, $4, 'owner')",
        order_id,
        space.value,
        draft_key or uuid.uuid4().hex + uuid.uuid4().hex,
        seal or uuid.uuid4().hex + uuid.uuid4().hex,
    )
    return order_id


async def _mail_send_order(conn: asyncpg.Connection, space: Space) -> None:
    await mail_send_order(conn, space)


async def brain_order(
    conn: asyncpg.Connection,
    space: Space,
    entry_id: uuid.UUID | None = None,
    action: str = "keep",
    seal: str | None = None,
) -> uuid.UUID:
    """The owner's order to change his brain, as the gateway writes it."""
    order_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO brain_orders (id, space, entry_id, action, seal, asked_by)"
        " VALUES ($1, $2, $3, $4, $5, 'owner')",
        order_id,
        space.value,
        entry_id or uuid.uuid4(),
        action,
        seal or uuid.uuid4().hex + uuid.uuid4().hex,
    )
    return order_id


async def _brain_order(conn: asyncpg.Connection, space: Space) -> None:
    await brain_order(conn, space)


async def _brain_entry(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        f"INSERT INTO brain_entries (space, id, kind, areas, {ENVELOPE_COLUMNS})"
        " VALUES ($1, $2, 'preference', '{mail}', $3, $4, $5, $6)",
        space.value,
        uuid.uuid4(),
        *envelope_values(),
    )


async def trainer_user(conn: asyncpg.Connection, space: Space) -> uuid.UUID:
    user_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO trainer_users (space, id, channel, account) VALUES ($1, $2, 'telegram', $3)",
        space.value,
        user_id,
        uuid.uuid4().hex[:20],
    )
    return user_id


async def _trainer_user(conn: asyncpg.Connection, space: Space) -> None:
    await trainer_user(conn, space)


async def _trainer_profile(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        f"INSERT INTO trainer_profiles (space, user_id, version, cause, {ENVELOPE_COLUMNS})"
        " VALUES ($1, $2, 1, $3, $4, $5, $6, $7)",
        space.value,
        await trainer_user(conn, space),
        uuid.uuid4(),
        *envelope_values(),
    )


async def _trainer_sets(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO trainer_sets (space, id, user_id, day, cause, position,"
        f" {ENVELOPE_COLUMNS}) VALUES ($1, $2, $3, $4, $5, 0, $6, $7, $8, $9)",
        space.value,
        uuid.uuid4(),
        await trainer_user(conn, space),
        date(2026, 1, 1),
        uuid.uuid4(),
        *envelope_values(),
    )


async def _trainer_aerobic(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO trainer_aerobic (space, id, user_id, day, cause, position,"
        f" {ENVELOPE_COLUMNS}) VALUES ($1, $2, $3, $4, $5, 0, $6, $7, $8, $9)",
        space.value,
        uuid.uuid4(),
        await trainer_user(conn, space),
        date(2026, 1, 1),
        uuid.uuid4(),
        *envelope_values(),
    )


async def _trainer_measurement(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO trainer_measurements (space, id, user_id, day, cause, position,"
        f" {ENVELOPE_COLUMNS}) VALUES ($1, $2, $3, $4, $5, 0, $6, $7, $8, $9)",
        space.value,
        uuid.uuid4(),
        await trainer_user(conn, space),
        date(2026, 1, 1),
        uuid.uuid4(),
        *envelope_values(),
    )


async def _trainer_pending(conn: asyncpg.Connection, space: Space) -> None:
    await conn.execute(
        "INSERT INTO trainer_pending (space, id, user_id, cause, asked_at, expires_at,"
        f" {ENVELOPE_COLUMNS}) VALUES ($1, $2, $3, $4, now(), now() + interval '10 minutes',"
        " $5, $6, $7, $8)",
        space.value,
        uuid.uuid4(),
        await trainer_user(conn, space),
        uuid.uuid4(),
        *envelope_values(),
    )


# Tables only the gateway's role may insert into. They are seeded as that role.
GATEWAY_SEEDS: dict[str, Seed] = {
    "agent_pauses": _agent_pause,
    "mail_send_orders": _mail_send_order,
    "brain_orders": _brain_order,
}

SEEDS: dict[str, Seed] = {
    "tasks": _task,
    "runs": _run,
    "steps": step,
    "approvals": _approval,
    "tool_effects": _tool_effect,
    "message_content": message_content,
    "memory_items": memory_item,
    "memory_episodes": memory_episode,
    "audit_events": audit_event,
    "audit_chain_heads": _chain_head,
    "mailbox_credentials": _mailbox_credential,
    "mailbox_auth_flows": _mailbox_auth_flow,
    "mail_sync_state": _mail_sync_state,
    "mail_messages": _mail_message,
    "mail_actions": _mail_action,
    "mail_drafts": _mail_draft,
    "mail_sends": _mail_send,
    "mail_triage": _mail_triage,
    "job_scan": _job_scan,
    "job_applications": _job_application,
    "job_mail": _job_mail,
    "outbound_messages": _outbound_message,
    "inbound_messages": _inbound_message,
    "facts": _fact,
    "news_briefs": _news_brief,
    "market_briefs": _market_brief,
    "trainer_users": _trainer_user,
    "trainer_profiles": _trainer_profile,
    "trainer_measurements": _trainer_measurement,
    "trainer_sets": _trainer_sets,
    "trainer_aerobic": _trainer_aerobic,
    "brain_entries": _brain_entry,
    "trainer_pending": _trainer_pending,
}
