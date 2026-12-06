"""Generate a Telegram draft using only the authorized business conversation.

The caller authorizes manual generation or enabled auto-reply and owns the
transaction, concurrency control, and any eventual Telegram send.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

from app.ai import api as ai_api
from app.ai.crypto import decrypt_secret
from app.ai.egress import SensitiveDataBlocked, diagnose_sensitive_parts
from app.ai.errors import ModelUnavailable
from app.ai.models import (
    Capability,
    ChatMessage,
    MediaContent,
    PermissionContext,
    PrivacyClass,
    RoutingRequest,
    TaskKind,
    ToolCall,
)
from app.ai.policy import ServerPolicyEngine
from app.core.models import AIConversation, AIProvider, AIProviderSecret, AIRun
from app.integrations.telegram_command_errors import error_code, notice
from app.integrations.telegram_models import (
    TelegramBusinessMessage,
    TelegramIntegration,
)
from app.integrations.telegram_secretary import (
    SYSTEM_PROMPT,
    validate_reply_audience,
)
from app.integrations.telegram_trace_steps import (
    record_run_completed,
    record_run_failed,
    record_run_started,
)
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class TelegramAIError(Exception):
    def __init__(self, code: str, *, run_id: str | None = None):
        self.code = code
        self.run_id = run_id
        super().__init__(code)


@dataclass(frozen=True)
class BusinessDecision:
    action: Literal["reply", "no_reply", "handoff"]
    text: str | None
    owner_note: str | None
    sticker: dict[str, str | None] | None = None
    error_code: str | None = None
    run_id: str | None = None
    provider_called: bool = False


class _DecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["reply", "no_reply", "handoff"]
    text: str | None = Field(max_length=4096)
    owner_note: str | None = Field(max_length=2000)
    sticker: int | None = Field(default=None, ge=1, le=20)

    @model_validator(mode="after")
    def valid_audience(self):
        if self.action == "reply" and (not self.text or not self.text.strip()) and self.sticker is None:
            raise ValueError("reply requires text or sticker")
        if self.action != "reply" and self.text is not None:
            raise ValueError("terminal decisions must not contain customer text")
        if self.action != "reply" and self.sticker is not None:
            raise ValueError("terminal decisions must not contain a sticker")
        if self.action == "handoff" and (not self.owner_note or not self.owner_note.strip()):
            raise ValueError("handoff requires owner note")
        if self.action != "handoff" and self.owner_note is not None:
            raise ValueError("owner note is only for handoff")
        return self


@dataclass
class _Attempt:
    """What the owner's trace may say about a draft: whether the provider saw it, and labeled inputs."""
    provider_called: bool = False
    parts: list[tuple[str, Any]] = field(default_factory=list)
    known_secrets: tuple[str, ...] = ()


@dataclass
class _PolicyDescriptor:
    name: str = "telegram.ai"
    required_scope: str = "telegram.ai"
    external_effect: bool = True


_AUTO_REPLY = "[previous automatic reply; not evidence of owner commitments] "


def _media_handoff(code: str) -> BusinessDecision:
    return BusinessDecision("handoff", None, notice(code), error_code=code)


def _emoji(value: object) -> str | None:
    # Sticker emoji are untrusted provider text: only short non-ASCII symbols reach the model.
    return value if isinstance(value, str) and re.fullmatch(r"[^\x00-\x7f]{1,16}", value) else None


async def _stickers(db: AsyncSession, integration: TelegramIntegration) -> list[dict[str, str | None]]:
    """Up to 20 distinct stickers from recent chats; the model only ever sees their numbers."""
    rows = (await db.execute(select(TelegramBusinessMessage.media_metadata).where(
        TelegramBusinessMessage.owner_id == integration.owner_id,
        TelegramBusinessMessage.integration_id == integration.id,
        TelegramBusinessMessage.deleted_at.is_(None),
        TelegramBusinessMessage.media_metadata.is_not(None),
    ).order_by(TelegramBusinessMessage.sent_at.desc(), TelegramBusinessMessage.telegram_message_id.desc()).limit(500))).scalars()
    found: dict[str, dict[str, str | None]] = {}
    for raw in rows:
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("kind") == "sticker" and isinstance(value.get("file_id"), str):
            found.setdefault(value["file_id"], {"file_id": value["file_id"], "emoji": _emoji(value.get("emoji"))})
        if len(found) == 20:
            break
    return list(found.values())


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def generate_business_draft(
    db: AsyncSession, integration: TelegramIntegration, message: TelegramBusinessMessage
) -> BusinessDecision:
    """Produce a draft without committing or saving message content in AI history.

    Every outcome after the ownership check has a run, so the owner can open its trace.
    """
    if (message.owner_id != integration.owner_id or message.integration_id != integration.id
            or message.deleted_at is not None or message.direction != "inbound"):
        raise TelegramAIError("AI_UNAVAILABLE")
    conversation = AIConversation(owner_id=integration.owner_id, title="TelegramBusiness", tool_scope_json={}, deleted_at=datetime.now(UTC))
    db.add(conversation)
    await db.flush()
    # The source binding outlives a retry's relink, so an earlier attempt's trace stays reachable
    # until the source message itself is edited, deleted, or revoked.
    binding = {
        "business_message_id": message.id,
        "business_text_hash": hashlib.sha256((message.text or "").encode()).hexdigest(),
        "business_edited_at": _utc(message.edited_at).isoformat() if message.edited_at else None,
    }
    run = AIRun(id=str(uuid4()), owner_id=integration.owner_id, conversation_id=conversation.id, prompt_message_id=None,
                provider="unknown", model=integration.model or "auto", status="running", tool_scope_json=binding,
                started_at=datetime.now(UTC))
    db.add(run)
    await db.flush()
    attempt = _Attempt()
    try:
        decision = await _draft(db, integration, message, run, attempt)
    except Exception as exc:  # noqa: BLE001 - provider failures never reveal owner or credential details
        if isinstance(exc, TelegramAIError):
            code = exc.code
        elif isinstance(exc, TimeoutError):
            code = "AI_TIMEOUT"
        else:
            code = error_code(exc, "AI_UNAVAILABLE")
        if isinstance(exc, SensitiveDataBlocked):
            # Name the labeled Business input when it is the cause, including configured credentials.
            categories, sources = diagnose_sensitive_parts(attempt.parts, known_secrets=attempt.known_secrets)
            exc = SensitiveDataBlocked(categories=(*categories, *exc.categories), sources=sources or exc.sources)
        run.status, run.completed_at = "failed", datetime.now(UTC)
        await record_run_failed(db, run.id, code, provider_called=attempt.provider_called, error=exc)
        raise TelegramAIError(code, run_id=run.id) from None
    run.status, run.completed_at = "completed", datetime.now(UTC)
    await record_run_completed(db, run.id, decision.action, provider_called=attempt.provider_called)
    return replace(decision, run_id=run.id, provider_called=attempt.provider_called)


async def discard_business_draft(db: AsyncSession, decision: BusinessDecision, code: str) -> None:
    """Fail the finished run of a draft that will never be used, keeping its charges."""
    run = await db.get(AIRun, decision.run_id) if decision.run_id else None
    if run is not None and run.status == "completed":
        run.status, run.completed_at = "failed", datetime.now(UTC)
        await record_run_failed(db, run.id, code, provider_called=decision.provider_called)


async def _draft(db: AsyncSession, integration: TelegramIntegration, message: TelegramBusinessMessage,
                 run: AIRun, attempt: _Attempt) -> BusinessDecision:
    instructions = integration.instructions or ""
    if len(instructions) > 10000:
        raise TelegramAIError("AI_UNAVAILABLE")
    if not integration.provider_id:
        raise TelegramAIError("PROVIDER_REQUIRED")
    provider = await db.get(AIProvider, integration.provider_id)
    if not provider or provider.owner_id != integration.owner_id or not provider.enabled or provider.deleted_at is not None:
        raise TelegramAIError("PROVIDER_REQUIRED")
    secret = await db.get(AIProviderSecret, provider.id)
    if not secret or secret.owner_id != integration.owner_id or not secret.encrypted_value:
        raise TelegramAIError("PROVIDER_REQUIRED")
    run.provider_id, run.provider = provider.id, provider.kind

    ServerPolicyEngine().authorize(
        _PolicyDescriptor(), ToolCall("telegram.ai", {}),
        PermissionContext(actor=f"telegram:{integration.owner_id}", scopes=frozenset({"telegram.ai"}),
                          allow_external_effects=True, policy_id="telegram.ai"),
    )
    remaining = await ai_api._remaining_monthly_budget(db, integration.owner_id, provider)
    if remaining <= 0:
        raise TelegramAIError("BUDGET_EXCEEDED")
    # Bound the history to the target message, excluding other owners and chats.
    scoped_messages = select(TelegramBusinessMessage).where(
        TelegramBusinessMessage.owner_id == integration.owner_id,
        TelegramBusinessMessage.integration_id == integration.id,
        TelegramBusinessMessage.business_connection_id == message.business_connection_id,
        TelegramBusinessMessage.chat_id == message.chat_id,
        TelegramBusinessMessage.deleted_at.is_(None),
        TelegramBusinessMessage.direction.in_(("inbound", "outbound", "owner")),
        (TelegramBusinessMessage.sent_at < message.sent_at) | (
            (TelegramBusinessMessage.sent_at == message.sent_at)
            & (TelegramBusinessMessage.telegram_message_id <= message.telegram_message_id)
        ),
    )
    history = list((await db.scalars(scoped_messages.order_by(
        TelegramBusinessMessage.sent_at.desc(), TelegramBusinessMessage.telegram_message_id.desc(),
    ).limit(12))).all())
    if not any(item.id == message.id for item in history):
        raise TelegramAIError("AI_UNAVAILABLE")
    # Only the unanswered incoming burst needs media bytes. Older media stays
    # an explicit marker; do not repeatedly download an already answered photo.
    pending: list[TelegramBusinessMessage] = []
    for item in history:
        if item.direction != "inbound":
            break
        if (item.id != message.id and item.draft_status == "sent"
                and item.updated_at is not None and _utc(item.updated_at) <= _utc(message.sent_at)):
            break
        pending.append(item)
    unread_media = [item for item in reversed(pending) if (item.media or {}).get("kind") in {"photo", "voice", "audio"}]
    if any((item.media or {}).get("kind") != "photo" for item in unread_media):
        return _media_handoff("BUSINESS_AUDIO_UNSUPPORTED")
    if len(unread_media) > 2:
        return _media_handoff("BUSINESS_MEDIA_LIMIT")
    required = frozenset({Capability.IMAGES}) if unread_media else frozenset()
    request = RoutingRequest(TaskKind.UNKNOWN, required_capabilities=required, privacy=PrivacyClass.PERSONAL,
                             manual_model=integration.model or None,
                             request_budget=min(Decimal(100), remaining))
    provider_secret = decrypt_secret(secret.encrypted_value)
    attempt.known_secrets = (provider_secret,)
    service = ai_api._service(provider, provider_secret)
    attachments: dict[str, tuple[MediaContent, ...]] = {}
    if unread_media:
        # Model eligibility is checked before any download or provider call.
        try:
            service.select(request)
        except ModelUnavailable:
            return _media_handoff("MEDIA_MODEL_UNAVAILABLE")
        from .telegram_business_media import preview_media
        for item in unread_media:
            try:
                data, mime = await asyncio.wait_for(preview_media(db, integration, item), timeout=20)
            except TimeoutError:
                return _media_handoff("TELEGRAM_MEDIA_TIMEOUT")
            except HTTPException:
                return _media_handoff("TELEGRAM_MEDIA_UNAVAILABLE")
            attachments[item.id] = (MediaContent(mime, data, "telegram-photo"),)
    # A Telegram reply can point outside the twelve most recent turns.
    # Resolve at generation time so edits and deletions apply to quotes too.
    reply_ids = {item.reply_to_telegram_message_id for item in history if item.reply_to_telegram_message_id}
    references = {}
    if reply_ids:
        targets = await db.scalars(scoped_messages.where(TelegramBusinessMessage.telegram_message_id.in_(reply_ids)))
        references = {target.telegram_message_id: target for target in targets}
    turns: list[tuple[ChatMessage, int]] = []
    for item in reversed(history):
        attempt.parts.append(("incoming_message" if item.id == message.id else "chat_history", item.text))
        content = item.text
        kind = (item.media or {}).get("kind")
        if kind == "sticker":
            emoji = _emoji((item.media or {}).get("emoji"))
            marker = f"[sticker {emoji}]" if emoji else "[sticker]"
            content = f"{marker}\n{content}" if content else marker
        elif kind:
            marker = f"[{kind} attached; " + ("content supplied below]" if item.id in attachments else "content unavailable in this turn]")
            content = f"{marker}\n{content}" if content else marker
        if item.direction == "owner" and not content:
            content = "[content unavailable]"
        if item.reply_to_telegram_message_id:
            target = references.get(item.reply_to_telegram_message_id)
            reference = "target unavailable"
            if target and target.telegram_message_id < item.telegram_message_id and _utc(target.sent_at) <= _utc(item.sent_at):
                speaker = {"owner": "owner", "inbound": "contact", "outbound": "automatic reply"}[target.direction]
                excerpt = target.text[:512] + ("…" if len(target.text) > 512 else "")
                attempt.parts.append(("quoted_message", excerpt))
                reference = f"{speaker}: " + (json.dumps(excerpt, ensure_ascii=False) if excerpt else "[content unavailable]")
            content = f"[reply_to_message_id={item.reply_to_telegram_message_id}; {reference}]\n{content}"
        if content and item.direction != "inbound":
            content = ("[owner manual reply] " if item.direction == "owner" else _AUTO_REPLY) + content
        if content:
            turn = ChatMessage("user" if item.direction == "inbound" else "assistant", content, untrusted=True, media=attachments.get(item.id, ()))
            turns.append((turn, len(content) - len(item.text or "")))
        # updated_at is a conservative upper bound on when a reply was saved;
        # without this check a reply sent after the target could leak backwards.
        if (item.id != message.id and item.direction == "inbound" and item.draft_status == "sent"
                and item.draft_text and item.updated_at is not None
                and _utc(item.updated_at) <= _utc(message.sent_at)):
            turns.append((ChatMessage("assistant", _AUTO_REPLY + item.draft_text, untrusted=True), len(_AUTO_REPLY)))
            attempt.parts.append(("chat_history", item.draft_text))
    stickers = await _stickers(db, integration)
    owner_context = {
        "owner_name": " ".join((integration.owner_name or "").split())[:128] or None,
        "instructions": instructions.strip(),
        "stickers": {i: sticker["emoji"] for i, sticker in enumerate(stickers, 1)},
    }
    if integration.status_text and integration.status_until and _utc(integration.status_until) > datetime.now(UTC):
        owner_context["active_status"] = {"text": integration.status_text, "valid_until": _utc(integration.status_until).isoformat()}
    attempt.parts += [("instructions", owner_context["instructions"]), ("owner_name", owner_context["owner_name"]),
                      ("active_status", owner_context.get("active_status"))]
    context = ChatMessage("user", json.dumps(owner_context, ensure_ascii=False), untrusted=True)
    available = 30000 - len(SYSTEM_PROMPT) - len(context.content)
    selected: list[ChatMessage] = []
    # Keep the most recent context, including at least part of the target.
    for turn, prefix_length in reversed(turns):
        # Keep speaker, reply reference and media markers together with their text.
        if available < min(prefix_length + 1, len(turn.content)):
            break
        content = turn.content
        if len(content) > available:
            tail_length = available - prefix_length
            content = content[:prefix_length] + content[-tail_length:]
        selected.append(ChatMessage(turn.role, content, untrusted=True, media=turn.media))
        available -= len(content)
    # A long newest message must not squeeze the image out of its context and
    # produce a confident text-only answer to an unseen attachment.
    if sum(bool(turn.media) for turn in selected) != len(attachments):
        return _media_handoff("BUSINESS_MEDIA_CONTEXT_LIMIT")
    if not selected:
        raise TelegramAIError("AI_UNAVAILABLE")
    messages = (ChatMessage("system", SYSTEM_PROMPT), context, *reversed(selected))
    route = service.select(request)
    run.model = route.model
    await record_run_started(db, run.id, provider=getattr(route.provider, "value", route.provider), model=route.model,
                             history_message_count=len(selected) - 1)
    try:
        result = await asyncio.wait_for(service.complete(UUID(run.id), request, messages, max_tokens=800, tools=()), timeout=60)
    finally:
        attempt.provider_called = service.last_provider_called
    # Record even an unusable response: it still incurred provider charges.
    run.provider, run.model = getattr(result.provider, "value", result.provider), result.model
    run.token_counts = {"input": result.usage.usage.input_tokens, "output": result.usage.usage.output_tokens}
    run.cost_estimate = result.usage.estimated_cost
    await db.flush()
    text = result.response.text
    if result.response.tool_calls or not isinstance(text, str) or not text.strip() or len(text) > 4096:
        raise TelegramAIError("AI_UNAVAILABLE")
    # Accept exactly one outer Markdown code fence, never surrounding prose
    # or multiple blocks. The JSON schema and audience checks stay strict.
    from .telegram_json import unwrap_json_fence
    text = unwrap_json_fence(text)
    parsed = _DecisionPayload.model_validate_json(text)
    try:
        validate_reply_audience(parsed.text, integration.owner_name)
    except ValueError:
        return BusinessDecision("handoff", None, "Автоответ обращался к владельцу или говорил от лица посредника. Ответьте собеседнику вручную.")
    if parsed.sticker is not None and parsed.sticker > len(stickers):
        raise TelegramAIError("AI_UNAVAILABLE")
    chosen = stickers[parsed.sticker - 1] if parsed.sticker is not None else None
    return BusinessDecision(parsed.action, parsed.text, parsed.owner_note, chosen)
