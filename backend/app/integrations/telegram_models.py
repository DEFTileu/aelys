"""Persistence for Telegram Business; raw updates and plaintext tokens are excluded."""
import json
from datetime import date, datetime

from app.ai.crypto import decrypt_secret, encrypt_secret
from app.core.db import Base
from app.core.models import Owned, now, uid
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class EncryptedText(TypeDecorator[str]):
    """Encrypt content at rest using the configured provider encryption key."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect) -> str | None:
        return encrypt_secret(value) if value is not None else None

    def process_result_value(self, value: str | None, dialect) -> str | None:
        return decrypt_secret(value) if value is not None else None


class TelegramIntegration(Owned):
    __tablename__ = "telegram_integrations"
    __table_args__ = (UniqueConstraint("owner_id", name="uq_telegram_integrations_owner_id"),)

    encrypted_token: Mapped[str | None] = mapped_column(Text)
    encrypted_serper_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    bot_id: Mapped[int] = mapped_column(BigInteger)
    bot_username: Mapped[str] = mapped_column(String(64))
    bot_name: Mapped[str] = mapped_column(String(200))
    business_capable: Mapped[bool] = mapped_column(Boolean)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_reply: Mapped[bool] = mapped_column(Boolean, default=False)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC", server_default="UTC")
    pending_digest_on: Mapped[date | None] = mapped_column(Date)
    pending_digest_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_reminders: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    quiet_start: Mapped[str | None] = mapped_column(String(5))
    quiet_end: Mapped[str | None] = mapped_column(String(5))
    digest_time: Mapped[str | None] = mapped_column(String(5))
    last_digest_on: Mapped[date | None] = mapped_column(Date)
    reply_delay_seconds: Mapped[int] = mapped_column(Integer, default=90, server_default="90")
    status_text: Mapped[str | None] = mapped_column(EncryptedText())
    status_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_name: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    instructions: Mapped[str] = mapped_column(EncryptedText(), default="")
    provider_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ai_providers.id"))
    model: Mapped[str | None] = mapped_column(String(200))
    owner_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    task_suggestions_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    task_suggestions_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    binding_code_hash: Mapped[str | None] = mapped_column(String(64))
    binding_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    personal_conversation_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ai_conversations.id"))
    last_update_id: Mapped[int] = mapped_column(BigInteger, default=-1)
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(80))


class TelegramBusinessConnection(Base):
    __tablename__ = "telegram_business_connections"

    id: Mapped[str] = mapped_column(String(256), primary_key=True)
    integration_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_integrations.id"))
    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"))
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    user_chat_id: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean)
    rights: Mapped[dict] = mapped_column(JSON, default=dict)
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramBusinessMessage(Owned):
    __tablename__ = "telegram_business_messages"
    __table_args__ = (UniqueConstraint(
        "integration_id", "business_connection_id", "chat_id", "telegram_message_id",
        name="uq_telegram_business_message_remote",
    ),)

    integration_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_integrations.id"))
    business_connection_id: Mapped[str] = mapped_column(String(256), ForeignKey("telegram_business_connections.id"))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    telegram_message_id: Mapped[int] = mapped_column(BigInteger)
    sender_id: Mapped[int | None] = mapped_column(BigInteger)
    chat_title: Mapped[str] = mapped_column(EncryptedText(), default="")
    text: Mapped[str] = mapped_column(EncryptedText(), default="")
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    direction: Mapped[str] = mapped_column(String(16), default="inbound")
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_note: Mapped[str | None] = mapped_column(EncryptedText())
    draft_run_id: Mapped[str | None] = mapped_column(String(36), index=True)
    draft_text: Mapped[str | None] = mapped_column(EncryptedText())
    draft_status: Mapped[str] = mapped_column(String(24), default="none")
    draft_error_code: Mapped[str | None] = mapped_column(String(80))
    reply_message_id: Mapped[int | None] = mapped_column(BigInteger)
    reply_to_telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    media_metadata: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    draft_sticker: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    task_suggestion_state: Mapped[str | None] = mapped_column(String(24), nullable=True)

    @property
    def media(self) -> dict | None:
        if not self.media_metadata or self.deleted_at:
            return None
        try:
            value=json.loads(self.media_metadata)
            if value.get('kind') not in {'photo','voice','audio','sticker'}:
                return None
            size=value.get('file_size')
            media={'kind':value['kind'],'file_size':size if type(size) is int and 0<=size<=2**52 else None}
            if value['kind']=='sticker':
                emoji=value.get('emoji')
                media|={'emoji':emoji if isinstance(emoji,str) else None,'animated':value.get('mime_type')!='image/webp'}
            return media
        except (ValueError,TypeError,AttributeError):
            return None

    @property
    def draft_sticker_emoji(self) -> str | None:
        """None without a draft sticker, "" for one without emoji; the file_id never leaves the server."""
        return (json.loads(self.draft_sticker).get('emoji') or '') if self.draft_sticker else None



class TelegramUpdateReceipt(Base):
    __tablename__ = "telegram_update_receipts"

    integration_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_integrations.id"), primary_key=True)
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class TelegramPersonalJob(Owned):
    """Only verified owner requests enter this encrypted, at-most-once queue."""
    __tablename__ = "telegram_personal_jobs"
    __table_args__ = (UniqueConstraint("integration_id", "telegram_update_id", name="uq_telegram_personal_job_update"),)
    integration_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_integrations.id"), index=True)
    telegram_update_id: Mapped[int] = mapped_column(BigInteger)
    recipient_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    recipient_bot_id: Mapped[int | None] = mapped_column(BigInteger)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    message_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    text: Mapped[str] = mapped_column(EncryptedText(), default="")
    quote: Mapped[str | None] = mapped_column(EncryptedText())
    input_kind: Mapped[str] = mapped_column(String(16), default="text", server_default="text")
    media_metadata: Mapped[str | None] = mapped_column(EncryptedText())
    state: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ai_conversations.id"))
    run_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ai_runs.id"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(80))
    recovery_notice_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


    @property
    def owner_message_at(self) -> datetime:
        return self.message_sent_at or self.created_at

    def bound_to(self, item: TelegramIntegration) -> bool:
        return bool(item.enabled and not item.deleted_at and item.encrypted_token and not self.deleted_at
                    and self.integration_id == item.id and self.owner_id == item.owner_id
                    and self.recipient_telegram_id and self.recipient_telegram_id == item.owner_telegram_id
                    and self.recipient_bot_id == item.bot_id)


class TelegramChatSend(Owned):
    """Content-free durable receipt; never replay a claimed external send."""
    __tablename__ = "telegram_chat_sends"
    __table_args__ = (UniqueConstraint("owner_id", "idempotency_key", name="uq_telegram_chat_send_key"),)
    integration_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_integrations.id"))
    business_connection_id: Mapped[str] = mapped_column(String(256), ForeignKey("telegram_business_connections.id"))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    idempotency_key: Mapped[str] = mapped_column(String(150))
    request_hash: Mapped[str] = mapped_column(String(64))
    send_status: Mapped[str] = mapped_column(String(24), default="sending")
    error_code: Mapped[str | None] = mapped_column(String(80))
    message_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_business_messages.id", ondelete="SET NULL"))


class TelegramBusinessCommand(Owned):
    """At-most-once owner request; generated answer stored only after successful publish."""
    __tablename__ = "telegram_business_commands"
    __table_args__ = (UniqueConstraint("integration_id", "business_connection_id", "chat_id", "telegram_message_id", name="uq_telegram_business_command_message"),)
    integration_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_integrations.id"))
    source_message_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_business_messages.id"))
    source_version: Mapped[int] = mapped_column(Integer)
    telegram_message_id: Mapped[int] = mapped_column(BigInteger)
    business_connection_id: Mapped[str] = mapped_column(String(256))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(16))
    query: Mapped[str] = mapped_column(EncryptedText(), default="")
    quote: Mapped[str | None] = mapped_column(EncryptedText())
    session_id: Mapped[str | None] = mapped_column(String(36), index=True)
    answer: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    knowledge_refs: Mapped[list] = mapped_column(JSON, default=list, server_default="[]", nullable=False)
    reply_to_message_id: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    run_id: Mapped[str | None] = mapped_column(String(36))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(80))


class TelegramGuestJob(Owned):
    """Only verified owner Guest Mode invocations enter this encrypted, at-most-once queue."""
    __tablename__ = "telegram_guest_jobs"
    __table_args__ = (
        UniqueConstraint("integration_id", "telegram_update_id", name="uq_telegram_guest_job_update"),
        UniqueConstraint("integration_id", "guest_query_id_hash", name="uq_telegram_guest_job_query"),
    )

    integration_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_integrations.id"), index=True)
    telegram_update_id: Mapped[int] = mapped_column(BigInteger)
    guest_query_id_hash: Mapped[str] = mapped_column(String(64))
    guest_query_id: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    caller_telegram_id: Mapped[int] = mapped_column(BigInteger)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    prompt_text: Mapped[str] = mapped_column(EncryptedText(), default="")
    quote: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    tools_unlocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    state: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    delivery_status: Mapped[str] = mapped_column(String(24), default="pending", server_default="pending")
    conversation_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ai_conversations.id"), nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ai_runs.id"), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)


class TelegramGroup(Base):
    """A group explicitly enabled by the bound Telegram owner."""

    __tablename__ = "telegram_groups"
    __table_args__ = (UniqueConstraint("integration_id", "chat_id", name="uq_telegram_group_chat"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    integration_id: Mapped[str] = mapped_column(ForeignKey("telegram_integrations.id"))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("ai_conversations.id"))


class TelegramGroupMessage(Base):
    __tablename__ = "telegram_group_messages"
    __table_args__ = (
        Index("ix_telegram_group_history", "group_id", "thread_id", "message_id"),
        Index("ix_telegram_group_pending", "group_id", "reply_state", "queued_at"),
    )

    group_id: Mapped[str] = mapped_column(ForeignKey("telegram_groups.id", ondelete="CASCADE"), primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    thread_id: Mapped[int] = mapped_column(BigInteger, default=0)
    sender_name: Mapped[str] = mapped_column(EncryptedText(), default="")
    sender_telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    body: Mapped[str] = mapped_column(EncryptedText(), default="")
    media_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    media_metadata: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    content_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reply_to_id: Mapped[int | None] = mapped_column(BigInteger)
    prompt_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reply_state: Mapped[str] = mapped_column(String(16), default="none")
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    run_id: Mapped[str | None] = mapped_column(ForeignKey("ai_runs.id"), index=True)


class TelegramAgentEnrollment(Base):
    __tablename__ = "telegram_agent_enrollments"

    rule_id: Mapped[str] = mapped_column(ForeignKey("automation_rules.id", ondelete="CASCADE"), primary_key=True)
    generation: Mapped[str] = mapped_column(String(36))
    integration_id: Mapped[str] = mapped_column(ForeignKey("telegram_integrations.id", ondelete="CASCADE"), index=True)
    bot_id: Mapped[int] = mapped_column(BigInteger)
    recipient_id: Mapped[int] = mapped_column(BigInteger)
    enrolled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramAgentReply(Base):
    __tablename__ = "telegram_agent_replies"

    execution_id: Mapped[str] = mapped_column(ForeignKey("automation_executions.id", ondelete="CASCADE"), primary_key=True)
    message_id: Mapped[str] = mapped_column(ForeignKey("ai_messages.id", ondelete="CASCADE"))
    integration_id: Mapped[str] = mapped_column(ForeignKey("telegram_integrations.id", ondelete="CASCADE"))
    generation: Mapped[str] = mapped_column(String(36))
    rule_version: Mapped[int] = mapped_column(Integer)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    claimed: Mapped[bool] = mapped_column(Boolean, default=False)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_telegram_agent_replies_pending", "integration_id", "claimed", "execution_id"),)
