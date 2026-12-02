from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base
from .money import ExactMoney


def uid() -> str: return str(uuid.uuid4())
def now() -> datetime: return datetime.now(UTC)

class Owned(Base):
    __abstract__ = True
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    email: Mapped[str | None] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    settings_json: Mapped[dict] = mapped_column(JSON, default=dict)
class AuthSession(Base):
    __tablename__ = "auth_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    device_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("devices.id"))
    refresh_token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class Device(Owned):
    __tablename__ = "devices"
    platform: Mapped[str] = mapped_column(String(20))
    display_name: Mapped[str] = mapped_column(String(200))
    public_key: Mapped[str | None] = mapped_column(String(255))
    credential_hash: Mapped[str] = mapped_column(String(128))
    credential_version: Mapped[int] = mapped_column(Integer, default=1)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class SetupToken(Base):
    """One-time secret printed by the server console; only its hash is stored."""
    __tablename__ = "setup_tokens"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    purpose: Mapped[str] = mapped_column(String(16))  # first_owner | recovery
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class DeviceChallenge(Base):
    """Single-use nonce a key-bound device must sign to obtain a session."""
    __tablename__ = "device_challenges"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    device_id: Mapped[str] = mapped_column(String(36), ForeignKey("devices.id"), index=True)
    nonce: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class PairingSession(Base):
    """Short-lived QR pairing of a new device; the raw secret lives only in the QR, never here."""
    __tablename__ = "pairing_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    kind: Mapped[str] = mapped_column(String(10))  # invite (trusted shows QR) | request (new device shows QR)
    state: Mapped[str] = mapped_column(String(12), default="pending")  # pending|claimed|approved|rejected|consumed|locked
    owner_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    created_by_device_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("devices.id"))
    secret_hash: Mapped[str] = mapped_column(String(64))
    platform: Mapped[str | None] = mapped_column(String(20))
    display_name: Mapped[str | None] = mapped_column(String(200))
    public_key: Mapped[str | None] = mapped_column(String(255))
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    device_id: Mapped[str | None] = mapped_column(String(36))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class Project(Owned):
    __tablename__ = "projects"
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="active")
    settings_json: Mapped[dict] = mapped_column(JSON, default=dict)

class ProjectGrant(Owned):
    __tablename__ = "project_grants"
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id"))
    device_id: Mapped[str] = mapped_column(String(36), ForeignKey("devices.id"))
    policy_id: Mapped[str] = mapped_column(String(36))
    isolation_validated: Mapped[bool] = mapped_column(Boolean, default=False)
    isolation_nonce: Mapped[str | None] = mapped_column(String(100))
    isolation_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    network_allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("owner_id","project_id","device_id",name="uq_project_grant"),)

class Resource(Owned):
    __tablename__ = "resources"
    kind: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[str] = mapped_column(String(100))
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("projects.id"))
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    __table_args__ = (UniqueConstraint("owner_id", "kind", "entity_id", name="uq_resource_owner_kind_entity"),)

class ResourceLink(Owned):
    __tablename__ = "resource_links"
    from_resource_id: Mapped[str] = mapped_column(String(36), ForeignKey("resources.id"))
    to_resource_id: Mapped[str] = mapped_column(String(36), ForeignKey("resources.id"))
    relation_type: Mapped[str] = mapped_column(String(50))
    __table_args__ = (UniqueConstraint("owner_id", "from_resource_id", "to_resource_id", "relation_type", name="uq_resource_link"),)

class Note(Owned):
    __tablename__ = "notes"
    knowledge_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    __table_args__ = (Index(
        # Match PostgreSQL's reflected expression so Alembic does not propose
        # rebuilding this equivalent index on every schema comparison.
        "ix_notes_knowledge_fts", text("to_tsvector('simple'::regconfig, (title::text || ' '::text) || markdown_body)"),
        postgresql_using="gin", postgresql_where=text("knowledge_enabled AND deleted_at IS NULL"),
    ).ddl_if(dialect="postgresql"),)
    title: Mapped[str] = mapped_column(String(300))
    markdown_body: Mapped[str] = mapped_column(Text, default="")
    parent_id: Mapped[str | None] = mapped_column(String(36))
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("projects.id"))
    folder: Mapped[str | None] = mapped_column(String(120), nullable=True)
    tags: Mapped[list] = mapped_column(JSON, default=list, server_default="[]", nullable=False)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

class NoteRevision(Base):
    __tablename__ = "note_revisions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    note_id: Mapped[str] = mapped_column(String(36), ForeignKey("notes.id"), index=True)
    base_version: Mapped[int] = mapped_column(Integer)
    revision_no: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(Text)
    source_device_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class Task(Owned):
    __tablename__ = "tasks"
    __table_args__ = (Index("ix_tasks_owner_project_live", "owner_id", "project_id", sqlite_where=text("deleted_at IS NULL"), postgresql_where=text("deleted_at IS NULL")),)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, default="")
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("projects.id"))
    parent_task_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(30), default="todo")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_timezone: Mapped[str | None] = mapped_column(String(64))
    rrule: Mapped[str | None] = mapped_column(String(500))

class CalendarEvent(Owned):
    __tablename__ = "calendar_events"
    __table_args__ = (UniqueConstraint("external_source", "external_id", name="uq_calendar_event_external"),)
    external_source: Mapped[str | None] = mapped_column(String(80), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    external_metadata: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}", nullable=False)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, default="")
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    all_day: Mapped[bool] = mapped_column(Boolean, default=False)
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("projects.id"))
    linked_task_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("tasks.id"))
    rrule: Mapped[str | None] = mapped_column(String(500))

class FinanceAccount(Owned):
    __tablename__ = "finance_accounts"
    name: Mapped[str] = mapped_column(String(200)); currency: Mapped[str] = mapped_column(String(3)); type: Mapped[str] = mapped_column(String(30), default="cash")
class FinanceCategory(Owned):
    __tablename__ = "finance_categories"
    name: Mapped[str] = mapped_column(String(200)); kind: Mapped[str] = mapped_column(String(30), default="expense")
class FinanceTransaction(Owned):
    __tablename__ = "finance_transactions"
    __table_args__ = (Index("ix_finance_owner_occurred_live", "owner_id", "occurred_at", sqlite_where=text("deleted_at IS NULL"), postgresql_where=text("deleted_at IS NULL")),)
    account_id: Mapped[str] = mapped_column(String(36), ForeignKey("finance_accounts.id")); category_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("finance_categories.id")); amount: Mapped[Decimal] = mapped_column(ExactMoney()); currency: Mapped[str] = mapped_column(String(3)); type: Mapped[str] = mapped_column(String(20)); occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True)); notes: Mapped[str] = mapped_column(Text, default=""); idempotency_key: Mapped[str | None] = mapped_column(String(100), unique=True); related_transfer_id: Mapped[str | None] = mapped_column(String(36), index=True)
class FinanceBudget(Owned):
    __tablename__ = "finance_budgets"
    category_id: Mapped[str | None] = mapped_column(String(36)); currency: Mapped[str] = mapped_column(String(3)); period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True)); period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True)); limit_amount: Mapped[Decimal] = mapped_column(ExactMoney())

class FocusSession(Owned):
    __tablename__ = "focus_sessions"
    task_id: Mapped[str | None] = mapped_column(String(36)); project_id: Mapped[str | None] = mapped_column(String(36)); started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True)); ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True)); elapsed_seconds: Mapped[int] = mapped_column(Integer, default=0); mode: Mapped[str] = mapped_column(String(30), default="pomodoro"); status: Mapped[str] = mapped_column(String(20), default="active")
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True)); paused_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    planned_seconds: Mapped[int | None] = mapped_column(Integer)  # set: the session completes itself once this much is focused
    __table_args__ = (Index("uq_focus_active_owner", "owner_id", unique=True, sqlite_where=text("status IN ('active', 'paused') AND deleted_at IS NULL"), postgresql_where=text("status IN ('active', 'paused') AND deleted_at IS NULL")),)

class MailMessage(Owned):
    __tablename__ = "mail_messages"
    __table_args__ = (Index("ix_mail_owner_received_live", "owner_id", "received_at", sqlite_where=text("deleted_at IS NULL"), postgresql_where=text("deleted_at IS NULL")),)
    account_id: Mapped[str | None] = mapped_column(String(36)); thread_id: Mapped[str | None] = mapped_column(String(100)); sender: Mapped[str] = mapped_column(String(320)); recipients: Mapped[list] = mapped_column(JSON, default=list); subject: Mapped[str] = mapped_column(String(500)); body: Mapped[str] = mapped_column(Text, default=""); received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True)); sync_origin: Mapped[str] = mapped_column(String(30), default="import")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
class MailDraft(Owned):
    __tablename__ = "mail_drafts"
    account_id: Mapped[str | None] = mapped_column(String(36)); thread_id: Mapped[str | None] = mapped_column(String(100)); recipients: Mapped[list] = mapped_column(JSON, default=list); subject: Mapped[str] = mapped_column(String(500), default=""); content: Mapped[str] = mapped_column(Text, default=""); status: Mapped[str] = mapped_column(String(20), default="draft")
class MailAccount(Owned):
    __tablename__ = "mail_accounts"
    provider: Mapped[str] = mapped_column(String(30), default="local_import"); external_id: Mapped[str | None] = mapped_column(String(200)); credentials_ref: Mapped[str | None] = mapped_column(String(100)); connection_status: Mapped[str] = mapped_column(String(30), default="local_import")

class GmailCredential(Base):
    __tablename__ = "gmail_credentials"
    account_id: Mapped[str] = mapped_column(String(36), ForeignKey("mail_accounts.id"), primary_key=True)
    encrypted_tokens: Mapped[str] = mapped_column(Text)

class GmailOAuthState(Base):
    __tablename__ = "gmail_oauth_states"
    browser_state: Mapped[str | None] = mapped_column(String(16))
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"))
    session_id: Mapped[str] = mapped_column(String(36), ForeignKey("auth_sessions.id"))
    encrypted_verifier: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

class GmailDraftLink(Base):
    __tablename__ = "gmail_draft_links"
    draft_id: Mapped[str] = mapped_column(String(36), ForeignKey("mail_drafts.id"), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(36), ForeignKey("mail_accounts.id"))
    remote_id: Mapped[str | None] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(30), default="ready")
    __table_args__ = (UniqueConstraint("account_id", "remote_id", name="uq_gmail_account_remote_draft"),)
class TaskReminder(Owned):
    __tablename__ = "task_reminders"
    task_id: Mapped[str] = mapped_column(String(36)); notify_at: Mapped[datetime] = mapped_column(DateTime(timezone=True)); channel: Mapped[str] = mapped_column(String(30), default="in_app"); reminder_status: Mapped[str] = mapped_column(String(20), default="pending"); idempotency_key: Mapped[str] = mapped_column(String(100), unique=True)
class CalendarReminder(Owned):
    __tablename__ = "calendar_reminders"
    event_id: Mapped[str] = mapped_column(String(36), ForeignKey("calendar_events.id")); notify_at: Mapped[datetime] = mapped_column(DateTime(timezone=True)); channel: Mapped[str] = mapped_column(String(30), default="in_app"); reminder_status: Mapped[str] = mapped_column(String(20), default="pending"); idempotency_key: Mapped[str] = mapped_column(String(100), unique=True)
    offset_seconds: Mapped[int | None] = mapped_column(Integer)
    occurrence_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class AIProvider(Owned):
    __tablename__ = "ai_providers"
    kind: Mapped[str] = mapped_column(String(30)); base_url: Mapped[str | None] = mapped_column(String(500)); enabled: Mapped[bool] = mapped_column(Boolean, default=True); model_policy_json: Mapped[dict] = mapped_column(JSON, default=dict); secret_ref: Mapped[str | None] = mapped_column(String(100))
class AIProviderSecret(Base):
    __tablename__ = "ai_provider_secrets"
    provider_id: Mapped[str] = mapped_column(String(36), ForeignKey("ai_providers.id"), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    encrypted_value: Mapped[str] = mapped_column(Text)
    key_version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
class AIConversation(Owned):
    __tablename__ = "ai_conversations"
    idempotency_key: Mapped[str | None] = mapped_column(String(150), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    __table_args__ = (Index("ix_ai_conversation_owner_idempotency", "owner_id", "idempotency_key", unique=True),)
    project_id: Mapped[str | None] = mapped_column(String(36)); title: Mapped[str] = mapped_column(String(300), default="Conversation"); tool_scope_json: Mapped[dict] = mapped_column(JSON, default=dict); pinned: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
class AIMessage(Base):
    __tablename__ = "ai_messages"
    __table_args__ = (Index("ix_ai_messages_chat_role_time", "conversation_id", "role", "created_at"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid); conversation_id: Mapped[str] = mapped_column(String(36), ForeignKey("ai_conversations.id")); role: Mapped[str] = mapped_column(String(20)); content: Mapped[str] = mapped_column(Text); source_refs_json: Mapped[list] = mapped_column(JSON, default=list); created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    feedback: Mapped[str | None] = mapped_column(String(4), nullable=True); attachments_json: Mapped[list] = mapped_column(JSON, default=list)
    steps_json: Mapped[list] = mapped_column(JSON, default=list, server_default="[]", nullable=False)
class AIAction(Owned):
    """A write proposed by the model in a chat run; nothing changes until the owner approves it."""
    __tablename__ = "ai_actions"
    conversation_id: Mapped[str] = mapped_column(String(36), ForeignKey("ai_conversations.id"), index=True); run_id: Mapped[str] = mapped_column(String(36), ForeignKey("ai_runs.id"), index=True); message_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    tool: Mapped[str] = mapped_column(String(80)); arguments_json: Mapped[dict] = mapped_column(JSON, default=dict); title: Mapped[str] = mapped_column(String(300)); summary: Mapped[str] = mapped_column(Text, default=""); items_json: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="pending"); result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    source_kind: Mapped[str | None] = mapped_column(String(40), nullable=True)
    source_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
class AIAttachment(Owned):
    __tablename__ = "ai_attachments"
    name: Mapped[str] = mapped_column(String(200)); size: Mapped[int] = mapped_column(Integer); text: Mapped[str] = mapped_column(Text); expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Images keep their bytes for the model; text files keep only the extracted text.
    mime_type: Mapped[str | None] = mapped_column(String(50), nullable=True); data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
class AIRun(Owned):
    __tablename__ = "ai_runs"
    recallable_reply_id: Mapped[str | None] = mapped_column(ForeignKey("ai_messages.id", name="fk_ai_runs_recallable_reply"), index=True)
    conversation_id: Mapped[str] = mapped_column(String(36), ForeignKey("ai_conversations.id")); prompt_message_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ai_messages.id"), nullable=True); provider_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ai_providers.id"), nullable=True); provider: Mapped[str] = mapped_column(String(50)); model: Mapped[str] = mapped_column(String(150)); status: Mapped[str] = mapped_column(String(30), default="queued"); idempotency_key: Mapped[str | None] = mapped_column(String(150), nullable=True); request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True); tool_scope_json: Mapped[dict] = mapped_column(JSON, default=dict); token_counts: Mapped[dict] = mapped_column(JSON, default=dict); cost_estimate: Mapped[Decimal] = mapped_column(Numeric(20,8), default=Decimal(0)); started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True)); completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index("ix_ai_run_owner_idempotency", "owner_id", "idempotency_key", unique=True),
        Index("ix_ai_runs_owner_completed", "owner_id", "completed_at", "id"),
        Index("ix_ai_runs_prompt_message", "prompt_message_id"),
    )

class AIRunEvent(Base):
    __tablename__ = "ai_run_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("ai_runs.id"), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    event_id: Mapped[str] = mapped_column(String(100))
    event_type: Mapped[str] = mapped_column(String(80))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("run_id", "sequence", name="uq_ai_run_event_sequence"), UniqueConstraint("run_id", "event_id", name="uq_ai_run_event_id"))

class FocusUnlockRequest(Owned):
    """One owner request for a temporary unlock and the AI judge's answer; also the source of the daily caps."""
    __tablename__ = "focus_unlock_requests"
    day: Mapped[date] = mapped_column(Date, index=True)
    app_id: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(Text)
    granted: Mapped[bool] = mapped_column(Boolean, default=False)
    minutes: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")
    ai_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

class AgentSessionIndex(Owned):
    __tablename__ = "agent_session_index"
    device_id: Mapped[str] = mapped_column(String(36)); project_id: Mapped[str | None] = mapped_column(String(36)); adapter: Mapped[str] = mapped_column(String(30)); opaque_local_session_ref: Mapped[str] = mapped_column(String(255)); started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True)); last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True)); message_count: Mapped[int | None] = mapped_column(Integer); state: Mapped[str] = mapped_column(String(30), default="active")
    workspace_path: Mapped[str | None] = mapped_column(String(500)); sandbox: Mapped[str | None] = mapped_column(String(80)); network: Mapped[str | None] = mapped_column(String(20)); events: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
class AgentRun(Owned):
    __tablename__ = "agent_runs"
    project_id: Mapped[str] = mapped_column(String(36)); device_id: Mapped[str] = mapped_column(String(36)); adapter: Mapped[str] = mapped_column(String(30)); status: Mapped[str] = mapped_column(String(30), default="queued"); request_policy_id: Mapped[str] = mapped_column(String(36)); idempotency_key: Mapped[str | None] = mapped_column(String(150), nullable=True); lease_id: Mapped[str | None] = mapped_column(String(36)); lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True)); cancellation_requested: Mapped[bool] = mapped_column(Boolean, default=False); error_code: Mapped[str | None] = mapped_column(String(80)); result_metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    __table_args__ = (Index("ix_agent_run_owner_idempotency", "owner_id", "idempotency_key", unique=True),)
    task: Mapped[str] = mapped_column(Text, default="")

class ActivityEvent(Owned):
    __tablename__ = "activity_events"
    __table_args__ = (Index("ix_activity_owner_occurred", "owner_id", "occurred_at"),)
    resource_id: Mapped[str | None] = mapped_column(String(36)); event_kind: Mapped[str] = mapped_column(String(80)); actor_kind: Mapped[str] = mapped_column(String(30)); actor_id: Mapped[str | None] = mapped_column(String(36)); occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now); non_sensitive_metadata: Mapped[dict] = mapped_column(JSON, default=dict)
class OwnerAlarm(Base):
    __tablename__ = "owner_alarms"
    __table_args__ = (Index("ix_owner_alarms_pending_due", "notified", "notify_at"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(300))
    notify_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    cancel_key: Mapped[str | None] = mapped_column(String(36), unique=True, index=True)
    telegram_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    integration_id: Mapped[str | None] = mapped_column(String(36))
    recipient_id: Mapped[int | None] = mapped_column(BigInteger)
    bot_id: Mapped[int | None] = mapped_column(BigInteger)


class Notification(Owned):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_owner_created_live", "owner_id", "created_at", sqlite_where=text("deleted_at IS NULL"), postgresql_where=text("deleted_at IS NULL")),)
    kind: Mapped[str] = mapped_column(String(80)); title: Mapped[str] = mapped_column(String(300)); body: Mapped[str | None] = mapped_column(Text); read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True)); dedup_key: Mapped[str | None] = mapped_column(String(150), unique=True); data_json: Mapped[dict] = mapped_column(JSON, default=dict)
class HistoryEntry(Owned):
    __tablename__ = "history_entries"
    __table_args__ = (Index("ix_history_owner_created", "owner_id", "created_at"),)
    resource_id: Mapped[str | None] = mapped_column(String(36)); action: Mapped[str] = mapped_column(String(80)); actor: Mapped[str] = mapped_column(String(80)); metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
class AutomationRule(Owned):
    __tablename__ = "automation_rules"
    name: Mapped[str] = mapped_column(String(200)); enabled: Mapped[bool] = mapped_column(Boolean, default=True); trigger_kind: Mapped[str] = mapped_column(String(80)); conditions_json: Mapped[dict] = mapped_column(JSON, default=dict); actions_json: Mapped[list] = mapped_column(JSON, default=list); policy_ref: Mapped[str] = mapped_column(String(100)); rate_limit_json: Mapped[dict] = mapped_column(JSON, default=dict)
class AutomationExecution(Base):
    __tablename__ = "automation_executions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid); owner_id: Mapped[str] = mapped_column(String(36)); rule_id: Mapped[str] = mapped_column(String(36)); event_id: Mapped[str] = mapped_column(String(100)); run_status: Mapped[str] = mapped_column(String(30)); attempt: Mapped[int] = mapped_column(Integer, default=1); started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now); finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True)); error_code: Mapped[str | None] = mapped_column(String(80)); __table_args__ = (UniqueConstraint("rule_id", "event_id", name="uq_automation_event"),)

class AutomationOutbox(Base):
    __tablename__ = "automation_outbox"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(80), nullable=False)
    event_id: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    __table_args__ = (UniqueConstraint("owner_id", "kind", "event_id", name="uq_automation_outbox_event"), Index("ix_automation_outbox_due", "available_at", "created_at", "id"))

class SyncChange(Base):
    __tablename__ = "sync_changes"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True); owner_id: Mapped[str] = mapped_column(String(36), index=True); resource_kind: Mapped[str] = mapped_column(String(40)); resource_id: Mapped[str] = mapped_column(String(36)); version: Mapped[int] = mapped_column(Integer); operation: Mapped[str] = mapped_column(String(20)); payload: Mapped[dict] = mapped_column(JSON, default=dict); committed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
class ClientOperation(Base):
    __tablename__ = "client_operations"
    operation_id: Mapped[str] = mapped_column(String(36), primary_key=True); owner_id: Mapped[str] = mapped_column(String(36)); device_id: Mapped[str] = mapped_column(String(36)); resource_id: Mapped[str] = mapped_column(String(36)); result_status: Mapped[str] = mapped_column(String(30)); applied_version: Mapped[int | None] = mapped_column(Integer); applied_seq: Mapped[int | None] = mapped_column(BigInteger); response_json: Mapped[dict] = mapped_column(JSON, default=dict); created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
class SyncRecord(Base):
    __tablename__ = "sync_records"
    owner_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    resource_kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    resource_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
class SyncCompactionWatermark(Base):
    __tablename__ = "sync_compaction_watermarks"
    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), primary_key=True)
    watermark: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)
class DeviceSyncCursor(Base):
    __tablename__ = "device_sync_cursors"
    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(36), ForeignKey("devices.id"), primary_key=True)
    last_ack_seq: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now, nullable=False)
class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid); owner_id: Mapped[str] = mapped_column(String(36)); action: Mapped[str] = mapped_column(String(100)); actor: Mapped[str] = mapped_column(String(100)); scope: Mapped[str] = mapped_column(String(200)); decision: Mapped[str] = mapped_column(String(30)); outcome: Mapped[str] = mapped_column(String(30)); correlation_id: Mapped[str] = mapped_column(String(36)); redacted_metadata: Mapped[dict] = mapped_column(JSON, default=dict); created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class EnglishWord(Owned):
    __tablename__ = "english_words"
    __table_args__ = (UniqueConstraint("owner_id", "lemma", name="uq_english_word_owner_lemma"),)
    lemma: Mapped[str] = mapped_column(String(80)); part_of_speech: Mapped[str] = mapped_column(String(24), default=""); ipa: Mapped[str] = mapped_column(String(80), default="")
    definition_en: Mapped[str] = mapped_column(Text); translation_ru: Mapped[str] = mapped_column(Text); example: Mapped[str] = mapped_column(Text, default="")
    collocations_json: Mapped[list] = mapped_column(JSON, default=list); false_friend_ru: Mapped[str] = mapped_column(Text, default="")
    box: Mapped[int] = mapped_column(Integer, default=1); due_on: Mapped[date] = mapped_column(Date); introduced_on: Mapped[date] = mapped_column(Date, index=True); lapses: Mapped[int] = mapped_column(Integer, default=0)

class EnglishReport(Owned):
    __tablename__ = "english_reports"
    __table_args__ = (UniqueConstraint("owner_id", "day", name="uq_english_report_owner_day"),)
    day: Mapped[date] = mapped_column(Date); text: Mapped[str] = mapped_column(Text); result_json: Mapped[dict] = mapped_column(JSON, default=dict); cefr: Mapped[str] = mapped_column(String(2), default="")

class EnglishProfile(Owned):
    __tablename__ = "english_profiles"
    __table_args__ = (UniqueConstraint("owner_id", name="uq_english_profile_owner"),)
    reminder_enabled: Mapped[bool] = mapped_column(Boolean, default=False); reminder_time: Mapped[str] = mapped_column(String(5), default="21:00"); timezone: Mapped[str] = mapped_column(String(64), default="UTC"); last_reminded_on: Mapped[date | None] = mapped_column(Date)
    goal: Mapped[str] = mapped_column(String(24), default="ielts_academic"); target_band: Mapped[str] = mapped_column(String(4), default="6.5"); level: Mapped[str] = mapped_column(String(8), default="b1b2")
    weak_skills: Mapped[list] = mapped_column(JSON, default=lambda: ["speaking", "listening"]); minutes_per_day: Mapped[int] = mapped_column(Integer, default=120)
    exam_date: Mapped[date | None] = mapped_column(Date); course_started_on: Mapped[date | None] = mapped_column(Date)

class EnglishLesson(Owned):
    __tablename__ = "english_lessons"
    __table_args__ = (UniqueConstraint("owner_id", "day", name="uq_english_lesson_owner_day"),)
    day: Mapped[date] = mapped_column(Date); lesson_no: Mapped[int] = mapped_column(Integer); week: Mapped[int] = mapped_column(Integer); theme: Mapped[str] = mapped_column(String(80))
    content_json: Mapped[dict] = mapped_column(JSON, default=dict); progress_json: Mapped[dict] = mapped_column(JSON, default=dict)

class EnglishMock(Owned):
    __tablename__ = "english_mocks"
    day: Mapped[date] = mapped_column(Date)
    listening: Mapped[str | None] = mapped_column(String(4)); reading: Mapped[str | None] = mapped_column(String(4)); writing: Mapped[str | None] = mapped_column(String(4)); speaking: Mapped[str | None] = mapped_column(String(4))
    note: Mapped[str] = mapped_column(Text, default="")

# Register integration tables in the shared metadata for migrations and tests.
import app.ai.memory_models
import app.companion.models
import app.companion.ota_models
import app.domains.google_calendar_models
import app.integrations.telegram_models  # noqa: F401 - register integration tables
