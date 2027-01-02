"""SQLAlchemy models. Row-level security, grants and triggers live in the migrations (ADR 0002)."""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    FetchedValue,
    Float,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from core.domain.approval import ApprovalStatus
from core.domain.effect import ToolEffectStatus
from core.domain.space import Space
from core.domain.step import StepKind
from core.domain.task import RunStatus, TaskOrigin, TaskPriority, TaskStatus
from core.memory.embedding import EMBEDDING_DIM
from core.memory.models import MemoryKind, SourceKind, Trust

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _enum[E: StrEnum](enum: type[E], name: str) -> Enum:
    return Enum(enum, name=name, values_callable=lambda members: [m.value for m in members])


SPACE = _enum(Space, "space")
RUN_STATUS = _enum(RunStatus, "run_status")
TRUST = _enum(Trust, "memory_trust")
JSON = JSONB(none_as_null=True)
TIMESTAMP = DateTime(timezone=True)
HASH_CHECK = "octet_length({}) = 32"
TRIGGER_SET = FetchedValue()


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class TaskRow(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        UniqueConstraint("space", "id"),
        ForeignKeyConstraint(["space", "parent_task_id"], ["tasks.space", "tasks.id"]),
        CheckConstraint(
            "(origin = 'agent') = (parent_task_id IS NOT NULL)", name="parent_iff_agent"
        ),
        CheckConstraint("parent_task_id <> id", name="not_own_parent"),
        CheckConstraint("agent_id LIKE ('%.' || space::text)", name="agent_in_space"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    origin: Mapped[TaskOrigin] = mapped_column(_enum(TaskOrigin, "task_origin"))
    requested_by: Mapped[str] = mapped_column(Text)
    agent_id: Mapped[str] = mapped_column(Text)
    input: Mapped[dict[str, Any]] = mapped_column(JSON)
    priority: Mapped[TaskPriority] = mapped_column(_enum(TaskPriority, "task_priority"))
    budget: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[TaskStatus] = mapped_column(_enum(TaskStatus, "task_status"))
    parent_task_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class RunRow(Base):
    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("space", "id"),
        ForeignKeyConstraint(["space", "task_id"], ["tasks.space", "tasks.id"]),
        CheckConstraint("agent_id LIKE ('%.' || space::text)", name="agent_in_space"),
        CheckConstraint("(status = 'running') = (finished_at IS NULL)", name="finished_iff_done"),
        CheckConstraint("(status = 'running') = (result IS NULL)", name="result_iff_finished"),
        CheckConstraint("transition_seq >= 0", name="transition_seq_non_negative"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    task_id: Mapped[UUID]
    agent_id: Mapped[str] = mapped_column(Text)
    status: Mapped[RunStatus] = mapped_column(RUN_STATUS)
    started_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    # Set once the run has read untrusted text (PLAN G7). A trigger refuses to clear it.
    tainted: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # How many transitions of the state machine have been recorded. Each is recorded once,
    # in order, whatever an activity retry does (docs/ORCHESTRATION.md).
    transition_seq: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class StepRow(Base):
    __tablename__ = "steps"
    __table_args__ = (
        UniqueConstraint("run_id", "step_no"),
        ForeignKeyConstraint(["space", "run_id"], ["runs.space", "runs.id"]),
        CheckConstraint("step_no >= 0", name="step_no_non_negative"),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND cost_usd >= 0 AND latency_ms >= 0",
            name="usage_non_negative",
        ),
        CheckConstraint(
            "CASE kind WHEN 'llm' THEN model IS NOT NULL AND prompt_version IS NOT NULL"
            " ELSE model IS NULL AND prompt_version IS NULL END",
            name="llm_fields",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    run_id: Mapped[UUID]
    step_no: Mapped[int] = mapped_column(Integer)
    kind: Mapped[StepKind] = mapped_column(_enum(StepKind, "step_kind"))
    name: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str | None] = mapped_column(Text)
    input: Mapped[dict[str, Any]] = mapped_column(JSON)
    output: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class ApprovalRow(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        ForeignKeyConstraint(["space", "task_id"], ["tasks.space", "tasks.id"]),
        ForeignKeyConstraint(["space", "run_id"], ["runs.space", "runs.id"]),
        CheckConstraint("expires_at > requested_at", name="expires_after_request"),
        CheckConstraint(
            "(status = 'pending') = (decided_at IS NULL)", name="decided_at_iff_resolved"
        ),
        CheckConstraint(
            "(status IN ('approved', 'rejected')) = (decided_by IS NOT NULL)",
            name="decided_by_iff_human",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    task_id: Mapped[UUID]
    run_id: Mapped[UUID]
    # The tool call the approval is for, as the model numbered it, and the tool it names.
    call_id: Mapped[str] = mapped_column(Text)
    tool: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[ApprovalStatus] = mapped_column(_enum(ApprovalStatus, "approval_status"))
    requested_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class ToolEffectRow(Base):
    """The journal of tool calls (ADR 0001, decision 4): the intent is written before the
    call and the result after it, so a repeated activity returns the stored result."""

    __tablename__ = "tool_effects"
    __table_args__ = (
        ForeignKeyConstraint(["space", "run_id"], ["runs.space", "runs.id"]),
        CheckConstraint(HASH_CHECK.format("arguments_sha256"), name="arguments_hash_size"),
        CheckConstraint(
            "(status = 'finished') = (finished_at IS NOT NULL AND output IS NOT NULL"
            " AND is_error IS NOT NULL AND untrusted IS NOT NULL)",
            name="result_iff_finished",
        ),
        CheckConstraint(
            "(full_chars IS NULL) = (full_sha256 IS NULL)"
            " AND (full_sha256 IS NULL OR octet_length(full_sha256) = 32)",
            name="full_output_described",
        ),
        CheckConstraint("step_no >= 0", name="step_no_non_negative"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(Text, primary_key=True)
    run_id: Mapped[UUID]
    step_no: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(Text)
    arguments_sha256: Mapped[bytes] = mapped_column(LargeBinary)
    status: Mapped[ToolEffectStatus] = mapped_column(_enum(ToolEffectStatus, "tool_effect_status"))
    output: Mapped[str | None] = mapped_column(Text)
    is_error: Mapped[bool | None] = mapped_column(Boolean)
    error_type: Mapped[str | None] = mapped_column(Text)
    untrusted: Mapped[bool | None] = mapped_column(Boolean)
    full_chars: Mapped[int | None] = mapped_column(Integer)
    full_sha256: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class AgentPauseRow(Base):
    """The log of pauses (SPEC 7). The latest row of a scope is what holds now. A scope is
    an agent instance ID, or `*` for every agent of the space."""

    __tablename__ = "agent_pauses"
    __table_args__ = (
        CheckConstraint("scope = '*' OR scope LIKE ('%.' || space::text)", name="scope_in_space"),
        CheckConstraint("char_length(changed_by) BETWEEN 1 AND 200", name="changed_by_length"),
        Index(None, "space", "scope", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    scope: Mapped[str] = mapped_column(Text)
    paused: Mapped[bool] = mapped_column(Boolean)
    changed_by: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class _EnvelopeColumns:
    """A secret as it is stored: encrypted outside the database (ADR 0005)."""

    key_version: Mapped[int] = mapped_column(Integer)
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)


def _envelope_checks() -> tuple[CheckConstraint, ...]:
    return (
        CheckConstraint("key_version >= 1", name="key_version_positive"),
        CheckConstraint("octet_length(wrapped_key) = 60", name="wrapped_key_length"),
        CheckConstraint("octet_length(nonce) = 12", name="nonce_length"),
        CheckConstraint("octet_length(ciphertext) BETWEEN 17 AND 8192", name="ciphertext_length"),
    )


MAILBOX_ID_CHECK = "mailbox_id ~ '^[a-z][a-z0-9_]{0,62}$'"


class MailboxCredentialRow(_EnvelopeColumns, Base):
    """The encrypted credential of one mailbox. Only its space's worker reads or writes it."""

    __tablename__ = "mailbox_credentials"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint("kind IN ('google_refresh_token')", name="kind_known"),
        CheckConstraint("char_length(scopes) BETWEEN 1 AND 2000", name="scopes_length"),
        *_envelope_checks(),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    # What the owner granted, as the provider reported it. Not a secret.
    scopes: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    # Set when the provider refuses the credential: the mailbox needs authorising again.
    refused_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class MailboxAuthFlowRow(_EnvelopeColumns, Base):
    """An authorisation under way (ADR 0007). The secret is the PKCE verifier. A trigger
    lets a flow be used once."""

    __tablename__ = "mailbox_auth_flows"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint(HASH_CHECK.format("state_hash"), name="state_hash_length"),
        CheckConstraint(
            r"redirect_uri ~ '^http://(127\.0\.0\.1|\[::1\]):[0-9]{1,5}$'",
            name="redirect_is_loopback",
        ),
        CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '15 minutes'",
            name="short_lived",
        ),
        *_envelope_checks(),
        UniqueConstraint("space", "state_hash"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text)
    state_hash: Mapped[bytes] = mapped_column(LargeBinary)
    redirect_uri: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    consumed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class MailSyncStateRow(Base):
    """Where the sync of one mailbox stands (core.mail.models.SyncState), and how its last
    run went."""

    __tablename__ = "mail_sync_state"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint("phase IN ('full', 'incremental')", name="phase_known"),
        CheckConstraint("phase = 'full' OR cursor IS NOT NULL", name="incremental_has_cursor"),
        CheckConstraint("window_days BETWEEN 1 AND 3650", name="window_days_range"),
        CheckConstraint(
            "char_length(cursor) <= 200 AND char_length(page) <= 2000"
            " AND char_length(last_outcome) <= 100 AND char_length(last_detail) <= 100",
            name="lengths",
        ),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    phase: Mapped[str] = mapped_column(Text)
    cursor: Mapped[str | None] = mapped_column(Text)
    page: Mapped[str | None] = mapped_column(Text)
    full_started_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    # How far back, in days, the full pass that led to this state looked.
    window_days: Mapped[int] = mapped_column(Integer, server_default=text("30"))
    last_run_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    # The last run that ended without an error.
    last_ok_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    last_outcome: Mapped[str | None] = mapped_column(Text)
    # The provider's own word for what went wrong, where it gave one.
    last_detail: Mapped[str | None] = mapped_column(Text)
    # When the server refused the credential of a mailbox whose credential is not kept in
    # the database. The sync leaves the mailbox alone until the owner has it checked.
    refused_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class MailMessageRow(Base):
    """One message of a mailbox, without its body (core.mail.models.MessageMeta). Sender,
    subject and snippet are text written by other people."""

    __tablename__ = "mail_messages"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint("char_length(provider_id) BETWEEN 1 AND 200", name="provider_id_length"),
        CheckConstraint(
            "char_length(sender) <= 1000 AND char_length(subject) <= 1000"
            " AND char_length(snippet) <= 500 AND char_length(message_id) <= 1000"
            " AND cardinality(recipients) <= 50 AND cardinality(labels) <= 100",
            name="lengths",
        ),
        CheckConstraint("size_bytes >= 0", name="size_not_negative"),
        CheckConstraint("char_length(stamp) <= 64", name="stamp_length"),
        CheckConstraint(
            "sender_check IN ('passed', 'failed', 'silent')", name="sender_check_known"
        ),
        Index(None, "space", "mailbox_id", "received_at"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider_id: Mapped[str] = mapped_column(Text, primary_key=True)
    thread_id: Mapped[str | None] = mapped_column(Text)
    message_id: Mapped[str | None] = mapped_column(Text)
    sender: Mapped[str] = mapped_column(Text)
    recipients: Mapped[list[str]] = mapped_column(ARRAY(Text))
    subject: Mapped[str] = mapped_column(Text)
    snippet: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    labels: Mapped[list[str]] = mapped_column(ARRAY(Text))
    in_inbox: Mapped[bool] = mapped_column(Boolean)
    in_sent: Mapped[bool] = mapped_column(Boolean)
    unread: Mapped[bool] = mapped_column(Boolean)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    # What the provider's listing says about the state of the message, where it does.
    stamp: Mapped[str | None] = mapped_column(Text)
    # What the provider's own check says about the address in `sender`
    # (core.mail.models.SenderCheck). NULL where it was not read.
    sender_check: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    # When a sync last stored or refreshed the row.
    seen_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    # Set when the message has left the inbox and sent mail for good, or was deleted.
    gone_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class MailActionRow(Base):
    """What a mail tool did to a message, or in shadow mode would have done (SPEC 5.2).
    The same thing on the same message is one row, however often it is asked for."""

    __tablename__ = "mail_actions"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint("char_length(provider_id) BETWEEN 1 AND 200", name="provider_id_length"),
        CheckConstraint("action IN ('mark_read', 'apply_labels', 'archive')", name="action_known"),
        CheckConstraint(
            "(action = 'apply_labels') = (cardinality(labels) > 0) AND cardinality(labels) <= 10",
            name="labels_for_labelling",
        ),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider_id: Mapped[str] = mapped_column(Text, primary_key=True)
    action: Mapped[str] = mapped_column(Text, primary_key=True)
    # In order, so that the same labels are the same row.
    labels: Mapped[list[str]] = mapped_column(ARRAY(Text), primary_key=True)
    # Recorded only: nothing was changed in the mailbox.
    shadow: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    first_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    last_at: Mapped[datetime] = mapped_column(TIMESTAMP)


class MailDraftRow(Base):
    """A reply a mail tool drafted, or in shadow mode would have drafted (SPEC 5.2). Its
    text is in `message_content`, under `body_hash`."""

    __tablename__ = "mail_drafts"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint("draft_key ~ '^[0-9a-f]{64}$'", name="draft_key_shape"),
        CheckConstraint("char_length(reply_to) BETWEEN 1 AND 200", name="reply_to_length"),
        CheckConstraint("octet_length(body_hash) = 32", name="body_hash_size"),
        CheckConstraint(
            "provider_draft_id IS NULL"
            " OR (NOT shadow AND char_length(provider_draft_id) BETWEEN 1 AND 200)",
            name="in_the_mailbox_only_if_made",
        ),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # The same for the same text in answer to the same message (core.mail.reply).
    draft_key: Mapped[str] = mapped_column(Text, primary_key=True)
    # Recorded only: the mailbox does not hold the draft.
    shadow: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    # The provider's ID of the message that is answered.
    reply_to: Mapped[str] = mapped_column(Text)
    body_hash: Mapped[bytes] = mapped_column(LargeBinary)
    # The provider's ID of the draft, once the mailbox holds it.
    provider_draft_id: Mapped[str | None] = mapped_column(Text)
    first_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    last_at: Mapped[datetime] = mapped_column(TIMESTAMP)


class MailSendRow(Base):
    """A draft the owner asked to have sent, and how far the send got (SPEC 5.1). The
    steps a row may take are kept by a trigger: `sent` is final, and a send that stays
    `asked` is one nobody knows the end of."""

    __tablename__ = "mail_sends"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint("draft_key ~ '^[0-9a-f]{64}$'", name="draft_key_shape"),
        CheckConstraint("seal ~ '^[0-9a-f]{64}$'", name="seal_shape"),
        CheckConstraint("char_length(asked_by) BETWEEN 1 AND 100", name="asked_by_length"),
        CheckConstraint("state IN ('asked', 'sent', 'not_sent')", name="state_known"),
        CheckConstraint("(state = 'asked') = (done_at IS NULL)", name="done_when_over"),
        CheckConstraint(
            "provider_message_id IS NULL"
            " OR (state = 'sent' AND char_length(provider_message_id) BETWEEN 1 AND 200)",
            name="message_only_if_sent",
        ),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    draft_key: Mapped[str] = mapped_column(Text, primary_key=True)
    # The word for what the owner was shown when he approved (core.mail.reply.seal).
    seal: Mapped[str] = mapped_column(Text)
    asked_by: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default=text("'asked'"))
    asked_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    done_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    # The provider's ID of the message that was sent, where it gave one.
    provider_message_id: Mapped[str | None] = mapped_column(Text)


class MailSendOrderRow(Base):
    """One order of the owner's to send one draft under one seal (SPEC 5.1). Only a
    space's gateway role writes one; a worker can mark one as used, once, and sends
    nothing without one."""

    __tablename__ = "mail_send_orders"
    __table_args__ = (
        CheckConstraint("draft_key ~ '^[0-9a-f]{64}$'", name="draft_key_shape"),
        CheckConstraint("seal ~ '^[0-9a-f]{64}$'", name="seal_shape"),
        CheckConstraint("char_length(asked_by) BETWEEN 1 AND 100", name="asked_by_length"),
        CheckConstraint("used_at IS NULL OR used_at >= asked_at", name="used_after_asked"),
        Index(None, "space", "draft_key", "asked_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    draft_key: Mapped[str] = mapped_column(Text)
    seal: Mapped[str] = mapped_column(Text)
    asked_by: Mapped[str] = mapped_column(Text)
    asked_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    used_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class MailTriageRow(Base):
    """What the email agent said about one message of the copy (SPEC 5.2). `summary` is
    the model's words about text written by other people."""

    __tablename__ = "mail_triage"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint("char_length(provider_id) BETWEEN 1 AND 200", name="provider_id_length"),
        CheckConstraint("state IN ('asked', 'sorted', 'review', 'failed')", name="state_known"),
        CheckConstraint("attempts BETWEEN 0 AND 100", name="attempts"),
        CheckConstraint("(state = 'asked') = (decided_at IS NULL)", name="decided_when"),
        CheckConstraint(
            "(category IS NULL) = (priority IS NULL)"
            " AND (category IS NULL) = (needs_reply IS NULL)"
            " AND (category IS NULL) = (summary IS NULL)"
            " AND (category IS NULL) = (confidence IS NULL)",
            name="verdict_whole",
        ),
        CheckConstraint(
            "(state IN ('sorted', 'review')) = (category IS NOT NULL)",
            name="verdict_when_answered",
        ),
        CheckConstraint(
            "category IS NULL OR (category ~ '^[a-z][a-z_]{0,39}$' AND priority BETWEEN 1 AND 5"
            " AND char_length(summary) <= 400 AND confidence BETWEEN 0 AND 1)",
            name="verdict_shape",
        ),
        CheckConstraint("reason IS NULL OR reason ~ '^[a-z][a-z0-9_]{0,59}$'", name="reason_shape"),
        CheckConstraint(
            "(state <> 'sorted' OR reason IS NULL)"
            " AND (state NOT IN ('review', 'failed') OR reason IS NOT NULL)",
            name="reason_when",
        ),
        CheckConstraint("acted_at IS NULL OR state = 'sorted'", name="acted_only_if_sorted"),
        CheckConstraint("(acted_at IS NULL) = (applied IS NULL)", name="applied_when_acted"),
        CheckConstraint(
            "actions <@ ARRAY['apply_labels', 'mark_read', 'archive']"
            " AND cardinality(actions) <= 3",
            name="actions_known",
        ),
        CheckConstraint(
            "acted_at IS NOT NULL OR cardinality(actions) = 0", name="actions_when_acted"
        ),
        CheckConstraint("act_tries BETWEEN 0 AND 100", name="act_tries"),
        CheckConstraint(
            "act_note IS NULL OR act_note ~ '^[a-z][a-z0-9_]{0,59}$'", name="act_note_shape"
        ),
        CheckConstraint(
            "draft_state IS NULL OR draft_state IN ('asked', 'drafted', 'failed')",
            name="draft_state_known",
        ),
        CheckConstraint("draft_state IS NULL OR state = 'sorted'", name="draft_only_if_sorted"),
        CheckConstraint(
            "(draft_state IS NULL) = (draft_task_id IS NULL)"
            " AND (draft_state IS NULL) = (draft_asked_at IS NULL)",
            name="draft_asked_whole",
        ),
        CheckConstraint(
            "(draft_state = 'drafted') = (draft_key IS NOT NULL)", name="draft_key_when_drafted"
        ),
        CheckConstraint(
            "draft_key IS NULL OR draft_key ~ '^[0-9a-f]{64}$'", name="draft_key_shape"
        ),
        CheckConstraint("draft_tries BETWEEN 0 AND 100", name="draft_tries"),
        CheckConstraint(
            "draft_reason IS NULL OR draft_reason ~ '^[a-z][a-z0-9_]{0,59}$'",
            name="draft_reason_shape",
        ),
        CheckConstraint(
            "(draft_state = 'failed') = (draft_reason IS NOT NULL)",
            name="draft_reason_when_failed",
        ),
        Index(None, "space", "decided_at"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider_id: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, server_default=text("'asked'"))
    # How often the message was given to the agent.
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    # The task the latest run for this message is recorded under.
    task_id: Mapped[UUID]
    category: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[int | None] = mapped_column(SmallInteger)
    needs_reply: Mapped[bool | None] = mapped_column(Boolean)
    summary: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    # Why a message is left for the owner, or why no verdict came. A fixed label.
    reason: Mapped[str | None] = mapped_column(Text)
    asked_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    # When the space's rules were applied to the message, and which changes that was.
    acted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    actions: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    # True if the changes were made in the mailbox, False if they were only recorded
    # because it was in shadow mode.
    applied: Mapped[bool | None] = mapped_column(Boolean)
    # How often applying the rules failed, and a fixed word where there is one to say.
    act_tries: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    act_note: Mapped[str | None] = mapped_column(Text)
    # The reply drafted to the message: how far that got, the task of the latest attempt,
    # and the draft that came of it (`mail_drafts.draft_key`). One per message.
    draft_state: Mapped[str | None] = mapped_column(Text)
    draft_task_id: Mapped[UUID | None]
    draft_tries: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    draft_key: Mapped[str | None] = mapped_column(Text)
    draft_reason: Mapped[str | None] = mapped_column(Text)
    draft_asked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class JobScanRow(Base):
    """How far the job tracker has looked through one mailbox's copy (SPEC 5.4)."""

    __tablename__ = "job_scan"
    __table_args__ = (CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),)

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # The last message looked at: when the copy first saw it, and its ID.
    seen_until: Mapped[datetime] = mapped_column(TIMESTAMP)
    last_id: Mapped[str] = mapped_column(Text)


class JobApplicationRow(Base):
    """One job application. How it stands is worked out from its messages in `job_mail`
    and is not stored. Company and role are a model's words about mail."""

    __tablename__ = "job_applications"
    __table_args__ = (
        CheckConstraint(
            "char_length(company) <= 120 AND char_length(role) <= 120",
            name="lengths",
        ),
        CheckConstraint(
            "owner_status IS NULL OR owner_status IN ('applied', 'acknowledged',"
            " 'assessment', 'interview', 'offer', 'rejected', 'no_response')",
            name="owner_status_known",
        ),
        CheckConstraint(
            "(owner_status IS NULL) = (owner_status_at IS NULL)",
            name="owner_status_together",
        ),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    company: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    needs_review: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # What the owner said this application is, which wins over what the messages say,
    # and when he said it. NULL in both: he has said nothing (migration 0021).
    owner_status: Mapped[str | None] = mapped_column(Text)
    owner_status_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class JobMailRow(Base):
    """A message that may be about a job application: how far reading it got, what the
    job reader said, and the application it belongs to."""

    __tablename__ = "job_mail"
    __table_args__ = (
        CheckConstraint(MAILBOX_ID_CHECK, name="mailbox_id_shape"),
        CheckConstraint("char_length(provider_id) BETWEEN 1 AND 200", name="provider_id_length"),
        CheckConstraint("state IN ('waiting', 'asked', 'read', 'failed')", name="state_known"),
        CheckConstraint("attempts BETWEEN 0 AND 100", name="attempts"),
        CheckConstraint("reason IS NULL OR reason ~ '^[a-z][a-z0-9_]{0,59}$'", name="reason_shape"),
        CheckConstraint(
            "(state = 'read') = (is_job IS NOT NULL) AND (is_job IS NULL) = (event IS NULL)"
            " AND (is_job IS NULL) = (confidence IS NULL)",
            name="reading_when_read",
        ),
        CheckConstraint(
            "event IS NULL OR event IN ('application_sent', 'application_confirmation',"
            " 'rejection', 'interview_invite', 'assessment', 'offer', 'recruiter_outreach',"
            " 'other')",
            name="event_known",
        ),
        CheckConstraint(
            "confidence IS NULL OR confidence BETWEEN 0 AND 1", name="confidence_range"
        ),
        CheckConstraint(
            "coalesce(char_length(company), 0) <= 120 AND coalesce(char_length(role), 0) <= 120"
            " AND coalesce(char_length(location), 0) <= 120"
            " AND coalesce(char_length(source), 0) <= 120"
            " AND coalesce(char_length(contact), 0) <= 120"
            " AND coalesce(char_length(link), 0) <= 500"
            " AND coalesce(char_length(reference), 0) <= 120"
            " AND coalesce(char_length(next_step), 0) <= 200"
            " AND coalesce(char_length(cv_file), 0) <= 200",
            name="lengths",
        ),
        CheckConstraint("application_id IS NULL OR state = 'read'", name="linked_when_read"),
        ForeignKeyConstraint(
            ["space", "application_id"], ["job_applications.space", "job_applications.id"]
        ),
        Index(None, "space", "state"),
        Index(None, "space", "application_id"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    mailbox_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider_id: Mapped[str] = mapped_column(Text, primary_key=True)
    thread_id: Mapped[str | None] = mapped_column(Text)
    sent_by_owner: Mapped[bool] = mapped_column(Boolean)
    # When the message was sent or received.
    occurred_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    state: Mapped[str] = mapped_column(Text, server_default=text("'waiting'"))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    task_id: Mapped[UUID | None]
    found_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    asked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    reason: Mapped[str | None] = mapped_column(Text)
    # The name of the CV the owner attached, for a message he sent.
    cv_file: Mapped[str | None] = mapped_column(Text)
    is_job: Mapped[bool | None] = mapped_column(Boolean)
    event: Mapped[str | None] = mapped_column(Text)
    company: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(Text)
    contact: Mapped[str | None] = mapped_column(Text)
    link: Mapped[str | None] = mapped_column(Text)
    reference: Mapped[str | None] = mapped_column(Text)
    next_step: Mapped[str | None] = mapped_column(Text)
    deadline: Mapped[date | None] = mapped_column(Date)
    confidence: Mapped[float | None] = mapped_column(Float)
    application_id: Mapped[UUID | None]
    needs_review: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class MessageContentRow(Base):
    """Email bodies, kept apart from the audit log so retention can delete them (PLAN G2)."""

    __tablename__ = "message_content"
    __table_args__ = (
        CheckConstraint("content_hash = sha256(content)", name="hash_matches_content"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    content_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class AuditEventRow(Base):
    """Append-only. A trigger assigns seq, occurred_at, prev_hash and hash (docs/DATABASE.md)."""

    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint(HASH_CHECK.format("prev_hash"), name="prev_hash_size"),
        CheckConstraint(HASH_CHECK.format("hash"), name="hash_size"),
        CheckConstraint("jsonb_typeof(payload::jsonb) = 'object'", name="payload_is_object"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, server_default=TRIGGER_SET)
    occurred_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=TRIGGER_SET)
    event_type: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text)
    task_id: Mapped[UUID | None]
    run_id: Mapped[UUID | None]
    payload: Mapped[str] = mapped_column(Text)
    prev_hash: Mapped[bytes] = mapped_column(LargeBinary, server_default=TRIGGER_SET)
    hash: Mapped[bytes] = mapped_column(LargeBinary, server_default=TRIGGER_SET)


class AuditChainHeadRow(Base):
    __tablename__ = "audit_chain_heads"
    __table_args__ = (
        CheckConstraint("seq >= 0", name="seq_non_negative"),
        CheckConstraint(HASH_CHECK.format("hash"), name="hash_size"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger)
    hash: Mapped[bytes] = mapped_column(LargeBinary)


class MemoryItemRow(Base):
    """Semantic memory: facts and notes with an embedding (SPEC 4.4, ADR 0004). Insert-only for
    the space roles. The checks repeat the rules of `core.memory`, so a faulty writer cannot
    store external text as trusted or a vector that cannot be compared."""

    __tablename__ = "memory_items"
    __table_args__ = (
        CheckConstraint("char_length(content) BETWEEN 1 AND 2000", name="content_length"),
        CheckConstraint(
            "content_hash = sha256(convert_to(content, 'UTF8'))", name="hash_matches_content"
        ),
        CheckConstraint("char_length(source_ref) BETWEEN 1 AND 500", name="source_ref_length"),
        CheckConstraint("created_by_agent LIKE ('%.' || space::text)", name="agent_in_space"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
        CheckConstraint(
            "source_kind NOT IN ('email', 'web', 'document') OR trust = 'untrusted'",
            name="external_is_untrusted",
        ),
        CheckConstraint(
            "expires_at IS NULL OR expires_at > created_at", name="expires_after_creation"
        ),
        CheckConstraint("embedding_dim = vector_dims(embedding)", name="dim_matches_embedding"),
        CheckConstraint("vector_norm(embedding) > 0", name="embedding_not_zero"),
        Index(None, "space", "content_hash"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    kind: Mapped[MemoryKind] = mapped_column(_enum(MemoryKind, "memory_kind"))
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[bytes] = mapped_column(LargeBinary)
    source_kind: Mapped[SourceKind] = mapped_column(_enum(SourceKind, "memory_source_kind"))
    source_ref: Mapped[str] = mapped_column(Text)
    created_by_agent: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    trust: Mapped[Trust] = mapped_column(TRUST)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIM))
    embedding_model: Mapped[str] = mapped_column(Text)
    embedding_dim: Mapped[int] = mapped_column(Integer)


class MemoryEpisodeRow(Base):
    """Episodic memory: one summary per run. Task, agent and outcome are read from `runs`."""

    __tablename__ = "memory_episodes"
    __table_args__ = (
        UniqueConstraint("space", "run_id"),
        ForeignKeyConstraint(["space", "run_id"], ["runs.space", "runs.id"]),
        CheckConstraint("char_length(summary) BETWEEN 1 AND 2000", name="summary_length"),
        CheckConstraint("topic ~ '^[a-z0-9][a-z0-9_.:/@-]{0,199}$'", name="topic_format"),
        Index(None, "space", "topic", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    run_id: Mapped[UUID]
    topic: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text)
    trust: Mapped[Trust] = mapped_column(TRUST)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class MarketBriefRow(Base):
    """One time of the day the markets were due, and what came of it (docs/MARKETS.md).

    Written when the work begins and closed with the figures that were told, those that
    were left out and why, and how each source answered. A figure that was only compared
    with is not here: the terms of one of the sources do not let it be kept.
    """

    __tablename__ = "market_briefs"
    __table_args__ = (
        UniqueConstraint("space", "day", "slot"),
        CheckConstraint("slot BETWEEN 0 AND 99", name="slot"),
        CheckConstraint("state IN ('making', 'done')", name="state_known"),
        CheckConstraint("outcome IS NULL OR outcome IN ('told', 'nothing')", name="outcome_known"),
        CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name="done_iff_outcome",
        ),
        CheckConstraint(
            "(coalesce(outcome, '') <> 'told'"
            " OR coalesce(jsonb_array_length(reading -> 'figures'), 0) > 0)"
            " AND (coalesce(outcome, '') = 'nothing') = (reason IS NOT NULL)",
            name="told_has_figures",
        ),
        CheckConstraint(
            "coalesce(char_length(reason), 0) <= 60"
            " AND coalesce(octet_length(reading::text), 0) <= 60000",
            name="lengths",
        ),
        Index(None, "space", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    day: Mapped[date] = mapped_column(Date)
    slot: Mapped[int] = mapped_column(SmallInteger)
    state: Mapped[str] = mapped_column(Text, server_default=text("'making'"))
    outcome: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    reading: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class OutboundMessageRow(Base):
    """One thing the system set out to say to its owner (docs/MESSAGING.md).

    Written before the provider is called and finished after, so an attempt with no
    outcome is one whose end nobody knows. `kind`, `covers` and `slot` are unique in a
    space together: one morning is told once, however often a schedule starts, and each
    fact of a day once.
    """

    __tablename__ = "outbound_messages"
    __table_args__ = (
        UniqueConstraint("space", "kind", "covers", "slot"),
        CheckConstraint("channel IN ('telegram', 'whatsapp')", name="channel"),
        CheckConstraint("kind IN ('brief', 'fact', 'news', 'markets', 'reply')", name="kind"),
        CheckConstraint("slot BETWEEN 0 AND 99 AND (kind <> 'brief' OR slot = 0)", name="slot"),
        CheckConstraint("state IN ('intended', 'done')", name="state_known"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('sent', 'shadow', 'not_configured',"
            " 'day_limit_reached', 'refused', 'unreachable', 'outcome_unknown')",
            name="outcome_known",
        ),
        CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name="done_iff_outcome",
        ),
        CheckConstraint("attempts BETWEEN 0 AND 100", name="attempts"),
        CheckConstraint(
            "char_length(text) <= 4000 AND coalesce(char_length(detail), 0) <= 200",
            name="lengths",
        ),
        Index(None, "space", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    channel: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    covers: Mapped[date] = mapped_column(Date)
    # Which of the day's messages of its kind it is. A brief is always 0.
    slot: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    text_: Mapped[str] = mapped_column("text", Text)
    state: Mapped[str] = mapped_column(Text, server_default=text("'intended'"))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    outcome: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class InboundMessageRow(Base):
    """One message the owner wrote to the system (docs/CONVERSATION.md).

    Written before anything is done about it. `update_id` is the provider's number for it
    and, with the moment it was written, is unique in a space and a channel, so what
    arrives twice is one message. `day`
    and `seq` are its place in the owner's day, which is the slot of its answer in
    `outbound_messages`. Nothing anybody else wrote to the bot is ever here.
    """

    __tablename__ = "inbound_messages"
    __table_args__ = (
        UniqueConstraint("space", "channel", "update_id", "sent_at"),
        UniqueConstraint("space", "day", "seq"),
        CheckConstraint("channel IN ('telegram', 'whatsapp')", name="channel"),
        CheckConstraint("update_id >= 0", name="update_id"),
        CheckConstraint("seq IS NULL OR seq BETWEEN 0 AND 99", name="seq"),
        CheckConstraint("state IN ('received', 'done')", name="state_known"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('answered', 'not_understood', 'too_old',"
            " 'not_words', 'not_his_words', 'too_long', 'limit', 'failed')",
            name="outcome_known",
        ),
        CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name="done_iff_outcome",
        ),
        CheckConstraint(
            "seq IS NOT NULL OR outcome IS NULL OR outcome = 'limit'",
            name="no_place_is_the_limit",
        ),
        CheckConstraint(
            "coalesce(char_length(text), 0) <= 500 AND coalesce(char_length(command), 0) <= 30",
            name="lengths",
        ),
        Index(None, "space", "received_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    channel: Mapped[str] = mapped_column(Text)
    update_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[date] = mapped_column(Date)
    # Which of the day's messages it is. None for one more than a day takes.
    seq: Mapped[int | None] = mapped_column(SmallInteger)
    sent_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    received_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    text_: Mapped[str | None] = mapped_column("text", Text)
    command: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default=text("'received'"))
    outcome: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class FactRow(Base):
    """One time of the day a fact was due, and what came of it (docs/FACTS.md).

    Written when the work begins and finished when it is known whether a claim could be
    checked. A checked one holds its claim and at least three sources, and so does each
    sentence of it that is told, and the database holds it to that.
    """

    __tablename__ = "facts"
    __table_args__ = (
        UniqueConstraint("space", "day", "slot"),
        CheckConstraint("slot BETWEEN 0 AND 99", name="slot"),
        CheckConstraint("state IN ('making', 'done')", name="state_known"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('checked', 'nothing')", name="outcome_known"
        ),
        CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name="done_iff_outcome",
        ),
        CheckConstraint(
            "(coalesce(outcome, '') = 'checked') = (claim IS NOT NULL)"
            " AND (claim IS NULL OR jsonb_array_length(sources) >= 3)"
            " AND (coalesce(outcome, '') = 'nothing') = (reason IS NOT NULL)",
            name="checked_has_sources",
        ),
        CheckConstraint(
            "NOT jsonb_path_exists(statements,"
            " '$[*] ? (@.why == null && !(@.stated_by.size() >= 3))')",
            name="told_is_stated",
        ),
        CheckConstraint(
            "char_length(topic) <= 60 AND coalesce(char_length(claim), 0) <= 320"
            " AND coalesce(char_length(reason), 0) <= 60"
            " AND octet_length(sources::text) <= 160000"
            " AND octet_length(rejected::text) <= 360000"
            " AND octet_length(statements::text) <= 120000",
            name="lengths",
        ),
        Index(None, "space", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    day: Mapped[date] = mapped_column(Date)
    slot: Mapped[int] = mapped_column(SmallInteger)
    topic: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default=text("'making'"))
    outcome: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    claim: Mapped[str | None] = mapped_column(Text)
    statements: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    sources: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    rejected: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class NewsBriefRow(Base):
    """One time of the day the news was due, and what came of it (docs/NEWS.md).

    Written when the work begins and finished with the stories that were told and how each
    feed answered. A story keeps every item grouped into it, and no item is told twice.
    """

    __tablename__ = "news_briefs"
    __table_args__ = (
        UniqueConstraint("space", "day", "slot"),
        CheckConstraint("slot BETWEEN 0 AND 99", name="slot"),
        CheckConstraint("state IN ('making', 'done')", name="state_known"),
        CheckConstraint("outcome IS NULL OR outcome IN ('told', 'nothing')", name="outcome_known"),
        CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name="done_iff_outcome",
        ),
        CheckConstraint(
            "(coalesce(outcome, '') = 'told') = (jsonb_array_length(stories) > 0)"
            " AND (coalesce(outcome, '') = 'nothing') = (reason IS NOT NULL)",
            name="told_has_stories",
        ),
        CheckConstraint(
            "coalesce(char_length(reason), 0) <= 60"
            " AND octet_length(stories::text) <= 600000"
            " AND octet_length(feeds::text) <= 60000",
            name="lengths",
        ),
        Index(None, "space", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    day: Mapped[date] = mapped_column(Date)
    slot: Mapped[int] = mapped_column(SmallInteger)
    state: Mapped[str] = mapped_column(Text, server_default=text("'making'"))
    outcome: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    stories: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    feeds: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    grouped: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class TrainerUserRow(Base):
    """Somebody the trainer works for (docs/TRAINER.md).

    Who a message is from is decided by the account it arrived from, which is what a row
    here stands for, and never by anything a model wrote. `asked` is what the trainer
    last asked him for, so that a short answer is read as an answer.
    """

    __tablename__ = "trainer_users"
    __table_args__ = (
        UniqueConstraint("space", "channel", "account"),
        CheckConstraint("channel IN ('telegram', 'whatsapp')", name="channel"),
        CheckConstraint("char_length(account) BETWEEN 1 AND 40", name="account_length"),
        CheckConstraint(
            "jsonb_typeof(asked) = 'array' AND jsonb_array_length(asked) <= 6", name="asked_shape"
        ),
        CheckConstraint(
            "(asked_at IS NULL) = (jsonb_array_length(asked) = 0)", name="asked_iff_when"
        ),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(Text)
    account: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    asked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    asked: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))


class TrainerProfileRow(_EnvelopeColumns, Base):
    """What the trainer knows of a user, one row for each time it changed.

    Sealed with the space's key. A row is never changed and never removed: what was known
    before is the row before. `cause` is the message of his that made the change, so one
    message changes the profile once.
    """

    __tablename__ = "trainer_profiles"
    __table_args__ = (
        ForeignKeyConstraint(["space", "user_id"], ["trainer_users.space", "trainer_users.id"]),
        UniqueConstraint("space", "cause"),
        CheckConstraint("version >= 1", name="version_positive"),
        *_envelope_checks(),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    cause: Mapped[UUID] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class TrainerMeasurementRow(_EnvelopeColumns, Base):
    """One measure of his body that a user gave.

    What was measured and its number are sealed. The day is not: it is what a week is
    read by. A measure he takes back is marked and stays.
    """

    __tablename__ = "trainer_measurements"
    __table_args__ = (
        ForeignKeyConstraint(["space", "user_id"], ["trainer_users.space", "trainer_users.id"]),
        UniqueConstraint("space", "cause", "position"),
        CheckConstraint("position BETWEEN 0 AND 8", name="position"),
        *_envelope_checks(),
        Index(None, "space", "user_id", "day"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column()
    # His own day it was measured on.
    day: Mapped[date] = mapped_column(Date)
    # The message it came in, and which of that message's measures it is.
    cause: Mapped[UUID] = mapped_column()
    position: Mapped[int] = mapped_column(SmallInteger)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    withdrawn_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class TrainerSetRow(_EnvelopeColumns, Base):
    """The sets of one exercise that a user reported.

    Which exercise, the load and the repetitions are sealed. The day is not: it is what
    a cycle is counted by. A row he takes back is marked and stays.
    """

    __tablename__ = "trainer_sets"
    __table_args__ = (
        ForeignKeyConstraint(["space", "user_id"], ["trainer_users.space", "trainer_users.id"]),
        UniqueConstraint("space", "cause", "position"),
        CheckConstraint("position BETWEEN 0 AND 11", name="position"),
        *_envelope_checks(),
        Index(None, "space", "user_id", "day"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column()
    # His own day he did them on.
    day: Mapped[date] = mapped_column(Date)
    # The message they came in, and which of that message's exercises this is.
    cause: Mapped[UUID] = mapped_column()
    position: Mapped[int] = mapped_column(SmallInteger)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    withdrawn_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class TrainerAerobicRow(_EnvelopeColumns, Base):
    """A bout of aerobic work that a user reported.

    How many minutes it was is sealed. The day is not, as the day of a set is not. A row
    he takes back is marked and stays.
    """

    __tablename__ = "trainer_aerobic"
    __table_args__ = (
        ForeignKeyConstraint(["space", "user_id"], ["trainer_users.space", "trainer_users.id"]),
        UniqueConstraint("space", "cause", "position"),
        CheckConstraint("position BETWEEN 0 AND 11", name="position"),
        *_envelope_checks(),
        Index(None, "space", "user_id", "day"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column()
    # His own day he did it on, which may be before the day he said so.
    day: Mapped[date] = mapped_column(Date)
    # The message it came in, and which of that message's bouts this is.
    cause: Mapped[UUID] = mapped_column()
    position: Mapped[int] = mapped_column(SmallInteger)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    withdrawn_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class TrainerPendingRow(_EnvelopeColumns, Base):
    """A change to a profile that waits for the user's yes.

    Sealed. It is closed with how it ended and never removed. A user has one that is
    open at most: asking again closes the one before.
    """

    __tablename__ = "trainer_pending"
    __table_args__ = (
        ForeignKeyConstraint(["space", "user_id"], ["trainer_users.space", "trainer_users.id"]),
        UniqueConstraint("space", "cause"),
        CheckConstraint(
            "closed_as IS NULL OR closed_as IN ('yes', 'no', 'expired', 'replaced')",
            name="closed_as_known",
        ),
        CheckConstraint("(closed_at IS NULL) = (closed_as IS NULL)", name="closed_iff_how"),
        CheckConstraint("expires_at > asked_at", name="expires_later"),
        *_envelope_checks(),
        Index(None, "space", "user_id", "asked_at"),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column()
    cause: Mapped[UUID] = mapped_column()
    asked_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    closed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    closed_as: Mapped[str | None] = mapped_column(Text)


class BrainEntryRow(_EnvelopeColumns, Base):
    """One thing the owner told his agents to keep in mind (docs/BRAIN.md).

    His words are sealed. What kind of thing it is and which work it is for are not:
    they are what an agent's entries are picked by. An entry is never changed. One he
    takes back is marked, stays out of everything from then on, and is deleted by the
    retention sweep 30 days later.
    """

    __tablename__ = "brain_entries"
    __table_args__ = (
        UniqueConstraint("seq"),
        CheckConstraint("kind IN ('about', 'preference')", name="kind"),
        CheckConstraint(
            "cardinality(areas) BETWEEN 1 AND 8"
            " AND array_to_string(areas, ',') ~ '^[a-z][a-z_]{0,31}(,[a-z][a-z_]{0,31})*$'",
            name="areas",
        ),
        *_envelope_checks(),
    )

    space: Mapped[Space] = mapped_column(SPACE, primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    # The order the entries were kept in, which is the order they are numbered in.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True))
    kind: Mapped[str] = mapped_column(Text)
    areas: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    retired_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class BrainOrderRow(Base):
    """One order of the owner's to change his brain: to keep one entry, or to take one
    back (docs/BRAIN.md). Only a space's gateway role writes one; a worker can mark one
    as used, once, and changes nothing in the brain without one. The seal is a hash
    over the whole request and a number that is stored nowhere, so it says nothing of
    the line."""

    __tablename__ = "brain_orders"
    __table_args__ = (
        CheckConstraint("action IN ('keep', 'forget')", name="action"),
        CheckConstraint("seal ~ '^[0-9a-f]{64}$'", name="seal_shape"),
        CheckConstraint("char_length(asked_by) BETWEEN 1 AND 100", name="asked_by_length"),
        CheckConstraint("used_at IS NULL OR used_at >= asked_at", name="used_after_asked"),
        Index(None, "space", "entry_id", "asked_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    space: Mapped[Space] = mapped_column(SPACE)
    entry_id: Mapped[UUID] = mapped_column()
    action: Mapped[str] = mapped_column(Text)
    seal: Mapped[str] = mapped_column(Text)
    asked_by: Mapped[str] = mapped_column(Text)
    asked_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    used_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
