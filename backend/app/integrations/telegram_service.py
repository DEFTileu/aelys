"""Owner-bound Telegram Business ingestion, durable claims and policy checked replies."""
from __future__ import annotations

import asyncio
import json
import logging
import unicodedata
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any, TypeGuard
from uuid import uuid4

from app.ai.crypto import decrypt_secret
from app.ai.models import PermissionContext, ToolCall
from app.ai.policy import ServerPolicyEngine
from app.ai.tools import ToolDescriptor
from app.core import db as database
from app.core.models import Notification, now
from app.core.security import token_hash
from fastapi import HTTPException
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .telegram_answer_format import answer_trace_url, trace_keyboard
from .telegram_models import (
    TelegramBusinessCommand,
    TelegramBusinessConnection,
    TelegramBusinessMessage,
    TelegramChatSend,
    TelegramGuestJob,
    TelegramIntegration,
    TelegramUpdateReceipt,
)
from .telegram_personal import authorize, handle_owner_message
from .telegram_transport import TelegramClient, TelegramError

logger = logging.getLogger(__name__)


def error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def integer(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) <= 2**52


def mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def owner_profile_name(user: dict[str, Any]) -> str | None:
    """Build a bounded display name from verified Telegram profile fields only."""
    parts: list[str] = []
    for key in ("first_name", "last_name"):
        value = user.get(key)
        if not isinstance(value, str):
            continue
        normalized = unicodedata.normalize("NFKC", value)
        normalized = "".join(
            character for character in normalized
            if not unicodedata.category(character).startswith("C") or character.isspace()
        )
        normalized = " ".join(normalized.split())
        if normalized:
            parts.append(normalized)
    name = " ".join(parts)[:160].strip()
    return name or None


def remote_code(exc: TelegramError) -> str:
    return {401: "TELEGRAM_TOKEN_INVALID", 403: "TELEGRAM_FORBIDDEN", 409: "TELEGRAM_POLL_CONFLICT", 429: "TELEGRAM_RATE_LIMITED", "timeout": "TELEGRAM_TIMEOUT"}.get(exc.code, "TELEGRAM_UNAVAILABLE")


async def get_integration(db: AsyncSession, owner_id: str, *, configured: bool = True) -> TelegramIntegration:
    item = (await db.execute(select(TelegramIntegration).where(TelegramIntegration.owner_id == owner_id))).scalar_one_or_none()
    if item is None or (configured and not item.encrypted_token):
        raise error(409, "TELEGRAM_NOT_CONFIGURED", "Подключите Telegram-бота в настройках.")
    return item


async def status(db: AsyncSession, owner_id: str) -> dict[str, Any]:
    item = (await db.execute(select(TelegramIntegration).where(TelegramIntegration.owner_id == owner_id))).scalar_one_or_none()
    if item is None:
        return {
            "configured": False, "serper_configured": False, "id": None, "version": None, "bot_username": None,
            "bot_name": None, "business_capable": False, "enabled": False,
            "auto_reply": False, "owner_telegram_id": None, "provider_id": None,
            "model": None, "instructions": "", "last_polled_at": None,
            "last_error_code": None, "connections": [], "timezone": "UTC", "digest_time": None,
            "reply_delay_seconds": 90, "status_text": None, "status_until": None,
            "deadline_reminders": False, "quiet_start": None, "quiet_end": None,
        }
    connections = list((await db.execute(select(TelegramBusinessConnection).where(TelegramBusinessConnection.integration_id == item.id, TelegramBusinessConnection.owner_id == owner_id))).scalars())
    return {
        "timezone": item.timezone, "digest_time": item.digest_time,
        "deadline_reminders": item.deadline_reminders, "quiet_start": item.quiet_start, "quiet_end": item.quiet_end,
        "reply_delay_seconds": item.reply_delay_seconds,
        "status_text": item.status_text if item.status_until and utc(item.status_until) > now() else None,
        "status_until": utc(item.status_until) if item.status_until and utc(item.status_until) > now() else None,
        "configured": bool(item.encrypted_token), "id": item.id, "version": item.version,
        "serper_configured": bool(item.encrypted_serper_api_key),
        "bot_username": item.bot_username if item.encrypted_token else None,
        "bot_name": item.bot_name if item.encrypted_token else None,
        "business_capable": item.business_capable, "enabled": item.enabled,
        "auto_reply": item.auto_reply, "owner_telegram_id": item.owner_telegram_id,
        "provider_id": item.provider_id, "model": item.model, "instructions": item.instructions,
        "last_polled_at": item.last_polled_at, "last_error_code": item.last_error_code,
        "connections": [{
            "id": connection.id, "enabled": connection.enabled,
            "telegram_user_id": connection.telegram_user_id,
            "can_reply": connection.rights.get("can_reply") is True,
        } for connection in connections],
    }


async def clear_messages(db: AsyncSession, integration_id: str, connection_id: str | None = None) -> None:
    from .telegram_commands import fail_command_runs
    from .telegram_task_suggestions import invalidate_suggestions
    await invalidate_suggestions(db, integration_id=integration_id, connection_id=connection_id, at=now())
    commands = [TelegramBusinessCommand.integration_id == integration_id]
    if connection_id is not None:
        commands.append(TelegramBusinessCommand.business_connection_id == connection_id)
    stale_runs = (await db.execute(update(TelegramBusinessCommand).where(*commands).values(
        query="", quote=None, answer=None, knowledge_refs=[], state="failed", error_code="COMMAND_STALE",
        finished_at=now(), version=TelegramBusinessCommand.version + 1,
    ).returning(TelegramBusinessCommand.run_id).execution_options(synchronize_session=False))).scalars().all()
    await fail_command_runs(db, stale_runs, "COMMAND_STALE")
    filters = [TelegramBusinessMessage.integration_id == integration_id]
    if connection_id is not None:
        filters.append(TelegramBusinessMessage.business_connection_id == connection_id)
    await db.execute(update(TelegramBusinessMessage).where(*filters).values(text="", chat_title="", draft_run_id=None, draft_text=None, draft_sticker=None, owner_note=None, media_metadata=None, reply_to_telegram_message_id=None, draft_status="none", draft_error_code=None, deleted_at=now(), version=TelegramBusinessMessage.version + 1))


async def purge_integration(db: AsyncSession, item: TelegramIntegration) -> None:
    from .telegram_group import purge_groups
    from .telegram_task_suggestions import invalidate_suggestions
    await invalidate_suggestions(db, integration_id=item.id, at=now())
    await purge_groups(db, item.id)
    item.task_suggestions_chat_id = None
    item.task_suggestions_enabled_at = None
    from .telegram_avatar import forget
    forget(item.id)
    item.personal_conversation_id = None
    item.owner_name = None
    from .telegram_models import TelegramAgentEnrollment
    await db.execute(delete(TelegramAgentEnrollment).where(TelegramAgentEnrollment.integration_id == item.id))
    await db.execute(delete(TelegramBusinessCommand).where(TelegramBusinessCommand.integration_id == item.id))
    await db.execute(delete(TelegramGuestJob).where(TelegramGuestJob.integration_id == item.id))
    await db.execute(delete(TelegramChatSend).where(TelegramChatSend.integration_id == item.id))
    await db.execute(delete(TelegramBusinessMessage).where(TelegramBusinessMessage.integration_id == item.id))
    await db.execute(delete(TelegramBusinessConnection).where(TelegramBusinessConnection.integration_id == item.id))
    await db.execute(delete(TelegramUpdateReceipt).where(TelegramUpdateReceipt.integration_id == item.id))


async def accept_connection(db: AsyncSession, item: TelegramIntegration, raw: dict[str, Any]) -> TelegramBusinessConnection | None:
    from .telegram_task_suggestions import lock_integration
    await lock_integration(db, item.id)
    user = mapping(raw.get("user"))
    connection_id = raw.get("id")
    if not isinstance(connection_id, str) or not 1 <= len(connection_id) <= 256 or not item.owner_telegram_id or user.get("id") != item.owner_telegram_id or not integer(raw.get("user_chat_id")):
        return None
    connection = await db.get(TelegramBusinessConnection, connection_id)
    if connection and (connection.integration_id != item.id or connection.owner_id != item.owner_id):
        return None
    enabled = raw.get("is_enabled") is True
    raw_rights = raw.get("rights")
    rights = raw_rights if isinstance(raw_rights, dict) else {}
    # Keep only the two rights this integration understands; no gift, stars,
    # profile, deletion or administrative permissions are inherited.
    rights = {name: rights.get(name) is True for name in ("can_reply", "can_read_messages")}
    if connection is None:
        connection = TelegramBusinessConnection(id=connection_id, integration_id=item.id, owner_id=item.owner_id, telegram_user_id=item.owner_telegram_id, user_chat_id=raw["user_chat_id"], enabled=enabled, rights=rights, connected_at=now(), updated_at=now())
        db.add(connection)
    else:
        connection.enabled = enabled; connection.rights = rights; connection.updated_at = now()
    owner_name = owner_profile_name(user) if enabled else None
    if owner_name:
        item.owner_name = owner_name
    if not enabled:
        await clear_messages(db, item.id, connection_id)
    await db.flush()
    return connection


async def verified_connection(db: AsyncSession, item: TelegramIntegration, client: TelegramClient, connection_id: str, *, fresh: bool = False) -> TelegramBusinessConnection | None:
    connection = await db.get(TelegramBusinessConnection, connection_id)
    if connection and (connection.integration_id != item.id or connection.owner_id != item.owner_id):
        return None
    if fresh or connection is None:
        raw = await client.get_business_connection(connection_id)
        if raw.get("id") != connection_id:
            return None
        connection = await accept_connection(db, item, raw)
    return connection if connection and connection.enabled and connection.telegram_user_id == item.owner_telegram_id else None


async def _cache_quoted_owner_turn(
    db: AsyncSession, item: TelegramIntegration, reply: TelegramBusinessMessage, quoted_id: int, quoted: dict[str, Any],
) -> None:
    """Keep the original same-chat question when the bot only saw it inside a reply."""
    sender = mapping(quoted.get("from"))
    chat = mapping(quoted.get("chat"))
    date = quoted.get("date")
    text = quoted.get("text")
    if quoted.get("message_id") != quoted_id or chat.get("type") != "private" or chat.get("id") != reply.chat_id:
        return
    if sender.get("id") != item.owner_telegram_id or sender.get("is_bot") or quoted.get("sender_business_bot"):
        return
    if any(quoted.get(key) for key in ("forward_origin", "forward_date", "forward_from", "forward_from_chat", "forward_sender_name")):
        return
    if not isinstance(text, str) or not text.strip() or len(text) > 4096:
        return
    if not integer(date) or not (now() - timedelta(days=7)).timestamp() <= date <= utc(reply.sent_at).timestamp():
        return
    existing = await db.scalar(select(TelegramBusinessMessage.id).where(
        TelegramBusinessMessage.integration_id == item.id,
        TelegramBusinessMessage.business_connection_id == reply.business_connection_id,
        TelegramBusinessMessage.chat_id == reply.chat_id,
        TelegramBusinessMessage.telegram_message_id == quoted_id,
    ))
    # Existing rows, including deletion tombstones, take precedence over the snapshot.
    if existing is None:
        db.add(TelegramBusinessMessage(
            owner_id=item.owner_id, integration_id=item.id, business_connection_id=reply.business_connection_id,
            chat_id=reply.chat_id, chat_title=reply.chat_title, telegram_message_id=quoted_id,
            sender_id=item.owner_telegram_id, sent_at=datetime.fromtimestamp(date, UTC), text=text, direction="owner",
        ))


async def ingest_update(
    db: AsyncSession, item: TelegramIntegration, payload: dict[str, Any], client: TelegramClient,
    *, owner_names: dict[int, set[str]] | None = None,
) -> str | None:
    """No raw update/body is persisted. Receipt + cursor commit with domain data."""
    from .telegram_task_suggestions import invalidate_suggestions, lock_integration
    from .telegram_trigger_events import enqueue_telegram_events
    if owner_names is None:
        owner_names = {}
    connection_raw = payload.get("business_connection")
    if isinstance(connection_raw, dict):
        await accept_connection(db, item, connection_raw)
        return None
    guest = payload.get("guest_message")
    if isinstance(guest, dict):
        from .telegram_guest import enqueue_guest_message
        await enqueue_guest_message(db, item, payload, now())
        return None
    ordinary = payload.get("message")
    if (isinstance(payload.get("my_chat_member"), dict) or isinstance(payload.get("edited_message"), dict)
            or mapping(mapping(ordinary).get("chat")).get("type") in {"group", "supergroup"}):
        from .telegram_group import ingest_group_update
        if isinstance(ordinary, dict):
            await enqueue_telegram_events(db, item, ordinary, client, owner_names)
        return await ingest_group_update(db, item, payload)
    if isinstance(ordinary, dict):
        text = ordinary.get("text", "")
        sender = mapping(ordinary.get("from")); chat = mapping(ordinary.get("chat"))
        if (ordinary.get("forward_origin") or ordinary.get("forward_from") or ordinary.get("forward_from_chat")
                or ordinary.get("sender_business_bot")):
            return None
        if isinstance(text, str) and text.startswith("/start aelys_") and chat.get("type") == "private" and integer(sender.get("id")) and chat.get("id") == sender["id"] and not sender.get("is_bot"):
            code = text[len("/start aelys_"):].strip()
            if 20 <= len(code) <= 64:
                values: dict[str, Any] = {
                    "owner_telegram_id": sender["id"], "binding_code_hash": None,
                    "binding_expires_at": None, "version": TelegramIntegration.version + 1,
                }
                owner_name = owner_profile_name(sender)
                if owner_name:
                    values["owner_name"] = owner_name
                await db.execute(update(TelegramIntegration).where(TelegramIntegration.id == item.id, TelegramIntegration.enabled.is_(True), TelegramIntegration.binding_code_hash == token_hash(code), TelegramIntegration.binding_expires_at > now(), or_(TelegramIntegration.owner_telegram_id.is_(None), TelegramIntegration.owner_telegram_id == sender["id"])).values(**values).execution_options(synchronize_session=False))
                await db.refresh(item)
            return None
        if (isinstance(text, str) and chat.get("type") == "private" and integer(sender.get("id"))
                and chat.get("id") == sender["id"] == item.owner_telegram_id and not sender.get("is_bot")):
            from .telegram_media import parse_owner_media
            if parse_owner_media(ordinary) is not None or (text.strip() and not text.strip().startswith('/')):
                from .telegram_personal_queue import enqueue_owner_message
                await enqueue_owner_message(db, item, payload, now())
                return None
            return await handle_owner_message(db, item, text, now(), source_message_id=f'{item.id}:{ordinary.get("message_id") or payload.get("update_id")}')
        return None
    raw = payload.get("business_message") or payload.get("edited_business_message") or payload.get("deleted_business_messages")
    if not isinstance(raw, dict):
        return None
    connection_id = raw.get("business_connection_id")
    if not isinstance(connection_id, str) or len(connection_id) > 256 or not item.owner_telegram_id:
        return None
    connection = await verified_connection(db, item, client, connection_id)
    if connection is None:
        return None
    await lock_integration(db, item.id)
    if not item.enabled or item.deleted_at:
        return None
    chat = mapping(raw.get("chat"))
    if chat.get("type") != "private" or not integer(chat.get("id")):
        return None
    if payload.get("deleted_business_messages"):
        ids = raw.get("message_ids")
        if isinstance(ids, list):
            await db.execute(update(TelegramBusinessMessage).where(
                TelegramBusinessMessage.integration_id == item.id,
                TelegramBusinessMessage.business_connection_id == connection_id,
                TelegramBusinessMessage.chat_id == chat["id"],
                TelegramBusinessMessage.reply_message_id.in_([value for value in ids[:1000] if integer(value)]),
            ).values(draft_run_id=None))
            sources = list((await db.scalars(select(TelegramBusinessMessage.id).where(
                TelegramBusinessMessage.integration_id == item.id,
                TelegramBusinessMessage.business_connection_id == connection_id,
                TelegramBusinessMessage.chat_id == chat['id'],
                TelegramBusinessMessage.telegram_message_id.in_([value for value in ids[:1000] if integer(value)]),
            ))).all())
            await invalidate_suggestions(db, integration_id=item.id, source_ids=sources, at=now())
            from .telegram_commands import fail_command_runs
            stale_runs = (await db.execute(update(TelegramBusinessCommand).where(
                TelegramBusinessCommand.integration_id == item.id,
                TelegramBusinessCommand.business_connection_id == connection_id,
                TelegramBusinessCommand.chat_id == chat["id"],
                or_(TelegramBusinessCommand.telegram_message_id.in_([value for value in ids[:1000] if integer(value)]),
                    TelegramBusinessCommand.reply_to_message_id.in_([value for value in ids[:1000] if integer(value)])),
            ).values(query="", quote=None, answer=None, knowledge_refs=[], state="failed", error_code="COMMAND_STALE", finished_at=now(), version=TelegramBusinessCommand.version + 1)
                .returning(TelegramBusinessCommand.run_id).execution_options(synchronize_session=False))).scalars().all()
            await fail_command_runs(db, stale_runs, "COMMAND_STALE")
            await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.integration_id == item.id, TelegramBusinessMessage.business_connection_id == connection_id, TelegramBusinessMessage.chat_id == chat["id"], TelegramBusinessMessage.telegram_message_id.in_([value for value in ids[:1000] if integer(value)])).values(text="", chat_title="", draft_run_id=None, draft_text=None, draft_sticker=None, owner_note=None, media_metadata=None, reply_to_telegram_message_id=None, deleted_at=now(), draft_status="none", version=TelegramBusinessMessage.version + 1))
        return None
    sender = mapping(raw.get("from"))
    if not integer(raw.get("message_id")) or not integer(raw.get("date")) or not integer(sender.get("id")):
        return None
    if payload.get("edited_business_message"):
        await db.execute(update(TelegramBusinessMessage).where(
            TelegramBusinessMessage.integration_id == item.id,
            TelegramBusinessMessage.business_connection_id == connection_id,
            TelegramBusinessMessage.chat_id == chat["id"],
            TelegramBusinessMessage.reply_message_id == raw["message_id"],
        ).values(draft_run_id=None))
    # Bot echoes never represent owner activity. Owner media/forwards only
    # record that the human answered; no captions, media or forwarded text persist.
    if chat["id"] == item.bot_id or sender.get("is_bot") or raw.get("sender_business_bot"):
        return None
    direction = "owner" if sender["id"] == item.owner_telegram_id else "inbound"
    if direction == "inbound" and sender["id"] != chat["id"]:
        return None
    try:
        sent_at = datetime.fromtimestamp(raw["date"], UTC)
    except (ValueError, OSError, OverflowError):
        return None
    if sent_at > now() + timedelta(minutes=5) or sent_at < now() - timedelta(days=7):
        return None
    stored = (await db.execute(select(TelegramBusinessMessage).where(TelegramBusinessMessage.integration_id == item.id, TelegramBusinessMessage.business_connection_id == connection_id, TelegramBusinessMessage.chat_id == chat["id"], TelegramBusinessMessage.telegram_message_id == raw["message_id"]))).scalar_one_or_none()
    if stored is None and direction == "inbound" and "business_message" in payload:
        await enqueue_telegram_events(db, item, raw, client, owner_names, connection_id=connection_id)
    from .telegram_business_media import parse_business_media
    media = parse_business_media(raw)
    media_metadata = json.dumps(asdict(media),separators=(',',':')) if media is not None else None
    quoted = mapping(raw.get("reply_to_message"))
    reply_id = quoted.get("message_id")
    if (not integer(reply_id) or not 0 < reply_id < raw["message_id"]
            or mapping(quoted.get("chat")).get("id", chat["id"]) != chat["id"]
            or quoted.get("business_connection_id", connection_id) != connection_id):
        reply_id = None
    native_reply_id = reply_id
    text = raw.get("text")
    if media is not None and (not isinstance(text,str) or not text.strip()):
        caption = raw.get("caption")
        text = caption if isinstance(caption,str) and len(caption)<=4096 else ""
    forwarded = raw.get("forward_origin") or raw.get("forward_from") or raw.get("forward_from_chat")
    if direction == "owner" and (forwarded or not isinstance(text, str) or not text.strip()):
        text = ""
    elif forwarded or not isinstance(text, str) or (not text.strip() and media is None) or len(text) > 4096:
        return None
    if stored:
        if direction == "owner" and payload.get("edited_business_message"):
            from .telegram_commands import fail_command_runs
            stale_runs = (await db.execute(update(TelegramBusinessCommand).where(
                TelegramBusinessCommand.source_message_id == stored.id,
                or_(TelegramBusinessCommand.state.in_(["queued", "running"]),
                    (TelegramBusinessCommand.state == "sent") & (stored.text != text)),
            ).values(query="", quote=None, answer=None, knowledge_refs=[], state="failed", error_code="COMMAND_STALE", finished_at=now(), version=TelegramBusinessCommand.version + 1)
                .returning(TelegramBusinessCommand.run_id).execution_options(synchronize_session=False))).scalars().all()
            await fail_command_runs(db, stale_runs, "COMMAND_STALE")
        if reply_id is None:
            reply_id = stored.reply_to_telegram_message_id
        if stored.deleted_at or (stored.text == text and stored.media_metadata == media_metadata and stored.reply_to_telegram_message_id == reply_id):
            return None
        await invalidate_suggestions(db, integration_id=item.id, source_ids=[stored.id], at=now())
        stored.draft_run_id = None
        stored.owner_note = None
        stored.media_metadata = media_metadata; stored.reply_to_telegram_message_id = reply_id
        stored.text = text; stored.edited_at = now(); stored.version += 1
        if stored.draft_status not in {"sent", "sending", "unknown"}:
            stored.draft_text = None; stored.draft_sticker = None; stored.draft_status = "none"; stored.draft_error_code = None
    else:
        stored = TelegramBusinessMessage(owner_id=item.owner_id, integration_id=item.id, business_connection_id=connection_id, chat_id=chat["id"], telegram_message_id=raw["message_id"], sender_id=sender["id"], chat_title=str(chat.get("first_name") or chat.get("title") or chat.get("username") or chat["id"])[:200], text=text, sent_at=sent_at, direction=direction, media_metadata=media_metadata, reply_to_telegram_message_id=reply_id)
        db.add(stored)
        if (direction == 'inbound' and not media_metadata and not payload.get('edited_business_message')
                and item.task_suggestions_chat_id == chat['id'] and item.task_suggestions_enabled_at
                and sent_at >= utc(item.task_suggestions_enabled_at)):
            from .telegram_task_suggestions import DAILY_LIMIT, daily_attempts
            stored.task_suggestion_state = ('skipped_limit' if await daily_attempts(db, item.id, now()) >= DAILY_LIMIT else 'queued')
    await db.flush()
    if direction == "inbound" and native_reply_id is not None:
        await _cache_quoted_owner_turn(db, item, stored, native_reply_id, quoted)
    if direction == "owner" and not forwarded and not payload.get("edited_business_message"):
        from .telegram_commands import enqueue_command
        await enqueue_command(db, item, stored, raw)

    return None

async def poll_once(integration_id: str, *, timeout: int = 20) -> int | None:
    """Return processed count; None means freshness could not be established."""
    lease = uuid4().hex
    async with database.SessionLocal() as db:
        claim = await db.execute(update(TelegramIntegration).where(TelegramIntegration.id == integration_id, TelegramIntegration.enabled.is_(True), TelegramIntegration.encrypted_token.is_not(None), or_(TelegramIntegration.lease_expires_at.is_(None), TelegramIntegration.lease_expires_at < now())).values(lease_owner=lease, lease_expires_at=now() + timedelta(seconds=120)))
        await db.commit()
        if int(getattr(claim, "rowcount", 0) or 0) != 1:
            return None
        item = await db.get(TelegramIntegration, integration_id)
        if not item or not item.encrypted_token:
            return None
        original_token = item.encrypted_token
        offset = item.last_update_id + 1
        retry_after = None
        try:
            async with TelegramClient(decrypt_secret(original_token)) as client:
                # An operator-owned webhook is never removed as a shortcut.
                hook = await client.get_webhook_info()
                if hook.get("url"):
                    raise TelegramError("webhook_conflict")
                identity = await client.get_me()
                if identity.get("id") != item.bot_id:
                    raise TelegramError("identity_mismatch")
                username = identity.get("username")
                if isinstance(username, str) and len(username) <= 64:
                    item.bot_username = username
                item.business_capable = identity.get("can_connect_to_business") is True
                await db.commit()
                updates = await client.get_updates(offset, timeout)
                owner_names: dict[int, set[str]] = {}
                processed = 0
                for payload in sorted(updates, key=lambda raw: raw["update_id"] if integer(raw.get("update_id")) else -1):
                    update_id = payload.get("update_id", -1)
                    if not integer(update_id) or update_id < 0:
                        continue
                    await db.refresh(item)
                    if item.lease_owner != lease or not item.enabled or item.encrypted_token != original_token:
                        return None
                    if update_id <= item.last_update_id:
                        continue
                    response_text = None
                    if await db.get(TelegramUpdateReceipt, (item.id, update_id)) is None:
                        response_text = await ingest_update(db, item, payload, client, owner_names=owner_names)
                        db.add(TelegramUpdateReceipt(integration_id=item.id, update_id=update_id))
                    cursor_claim = await db.execute(update(TelegramIntegration).where(TelegramIntegration.id == integration_id, TelegramIntegration.lease_owner == lease, TelegramIntegration.encrypted_token == original_token, TelegramIntegration.enabled.is_(True)).values(last_update_id=update_id, last_polled_at=now(), last_error_code=None, lease_expires_at=now() + timedelta(seconds=120)))
                    if int(getattr(cursor_claim, "rowcount", 0) or 0) != 1:
                        await db.rollback()
                        return None
                    await db.commit(); processed += 1
                    callback = payload.get('callback_query')
                    if isinstance(callback, dict):
                        from .telegram_group import handle_group_callback
                        from .telegram_task_controls import handle_task_callback
                        from .telegram_turn_progress import handle_turn_callback
                        if (not await handle_turn_callback(db, item, callback, client)
                                and not await handle_group_callback(db, item, callback, client)):
                            await handle_task_callback(db, item, callback, client)
                    if response_text and item.owner_telegram_id:
                        # Shortcut: confirmations are at-most-once. A failed send never
                        # rolls back capture or retries a committed update (no duplicates).
                        try:
                            authorize(item, "telegram.notify_owner", external=True)
                            await client.send_message(item.owner_telegram_id, response_text)
                        except Exception:  # noqa: BLE001 - confirmation failure cannot replay capture
                            logger.info("Telegram owner confirmation unavailable")
                await db.execute(update(TelegramIntegration).where(TelegramIntegration.id == integration_id, TelegramIntegration.lease_owner == lease).values(last_polled_at=now(), last_error_code=None))
                await db.commit()
                return processed
        except TelegramError as exc:
            await db.rollback()
            if exc.code == 429 and exc.retry_after is not None:
                retry_after = now() + timedelta(seconds=min(max(exc.retry_after, 1), 86400))
            code = "TELEGRAM_WEBHOOK_CONFLICT" if exc.code == "webhook_conflict" else remote_code(exc)
            await db.execute(update(TelegramIntegration).where(TelegramIntegration.id == integration_id, TelegramIntegration.lease_owner == lease).values(last_error_code=code))
            await db.commit()
            raise error(409 if code in {"TELEGRAM_WEBHOOK_CONFLICT", "TELEGRAM_POLL_CONFLICT"} else 503, code, "Не удалось получить обновления Telegram.") from None
        except BaseException:
            # Do not let the lease-release commit flush partial domain writes.
            await db.rollback()
            raise
        finally:
            await db.execute(update(TelegramIntegration).where(TelegramIntegration.id == integration_id, TelegramIntegration.lease_owner == lease).values(lease_owner=None, lease_expires_at=retry_after))
            await db.commit()


async def check_automatic_reply_current(db: AsyncSession, item: TelegramIntegration, message: TelegramBusinessMessage) -> None:
    later_message = or_(
        TelegramBusinessMessage.sent_at > message.sent_at,
        (TelegramBusinessMessage.sent_at == message.sent_at)
        & (TelegramBusinessMessage.telegram_message_id > message.telegram_message_id),
    )
    human = (await db.execute(select(TelegramBusinessMessage.id).where(
        TelegramBusinessMessage.integration_id == item.id,
        TelegramBusinessMessage.business_connection_id == message.business_connection_id,
        TelegramBusinessMessage.chat_id == message.chat_id,
        # Deleted human messages still mean the owner already answered.
        TelegramBusinessMessage.direction == "owner",
        later_message,
    ).limit(1))).first()
    manual_claim = (await db.execute(select(TelegramChatSend.id).where(
        TelegramChatSend.integration_id == item.id, TelegramChatSend.business_connection_id == message.business_connection_id,
        TelegramChatSend.chat_id == message.chat_id, TelegramChatSend.created_at >= message.sent_at,
        TelegramChatSend.send_status.in_(["sending", "sent", "unknown"]),
    ).limit(1))).first()
    if human or manual_claim:
        raise error(409, "OWNER_ALREADY_REPLIED", "Владелец уже ответил в этом чате.")
    newer = (await db.execute(select(TelegramBusinessMessage.id).where(
        TelegramBusinessMessage.integration_id == item.id,
        TelegramBusinessMessage.business_connection_id == message.business_connection_id,
        TelegramBusinessMessage.chat_id == message.chat_id,
        TelegramBusinessMessage.direction == "inbound", TelegramBusinessMessage.deleted_at.is_(None),
        later_message,
    ).limit(1))).first()
    if newer:
        raise error(409, "NEWER_MESSAGE_EXISTS", "Есть более новое входящее сообщение.")


async def generate_draft(db: AsyncSession, item: TelegramIntegration, message: TelegramBusinessMessage, version: int, *, automatic: bool = False) -> TelegramBusinessMessage:
    if message.media_metadata and (message.media or {}).get("kind") not in {"sticker", "photo"}:
        raise error(409, "TELEGRAM_MEDIA_PREVIEW_ONLY", "Медиа доступно для просмотра владельцу; ответьте вручную.")
    from .telegram_ai import (
        TelegramAIError,
        discard_business_draft,
        generate_business_draft,
    )
    if not item.enabled or not item.encrypted_token or message.deleted_at or message.direction != "inbound":
        raise error(409, "TELEGRAM_MESSAGE_UNAVAILABLE", "Сообщение недоступно для ответа.")
    async with TelegramClient(decrypt_secret(item.encrypted_token)) as client:
        connection = await verified_connection(db, item, client, message.business_connection_id, fresh=True)
    await db.commit()
    if not connection or not connection.rights.get("can_reply"):
        raise error(403, "TELEGRAM_REPLY_DENIED", "Подключение Telegram или право отвечать отозвано.")
    await db.refresh(item)
    if not item.enabled or not item.encrypted_token:
        raise error(409, "TELEGRAM_PAUSED", "Telegram-ассистент приостановлен.")
    claim = await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.id == message.id, TelegramBusinessMessage.version == version, TelegramBusinessMessage.draft_status.in_(["none", "ready", "failed"] if automatic else ["none", "ready", "failed", "no_reply", "handoff"]), TelegramBusinessMessage.deleted_at.is_(None)).values(draft_status="generating", draft_run_id=None, draft_error_code=None, updated_at=now(), version=TelegramBusinessMessage.version + 1))
    await db.commit()
    if int(getattr(claim, "rowcount", 0) or 0) != 1:
        raise error(409, "VERSION_CONFLICT", "Сообщение уже изменено. Обновите список.")
    await db.refresh(message)
    claimed_version = message.version
    draft = None
    try:
        draft = await generate_business_draft(db, item, message)
        await db.refresh(item)
        if not item.enabled or not item.encrypted_token:
            await discard_business_draft(db, draft, "TELEGRAM_PAUSED")
            raise TelegramAIError("TELEGRAM_PAUSED", run_id=draft.run_id)
        if automatic:
            await check_automatic_reply_current(db, item, message)
        terminal = draft.action != "reply"
        changed = await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.id == message.id, TelegramBusinessMessage.version == claimed_version, TelegramBusinessMessage.draft_status == "generating", TelegramBusinessMessage.deleted_at.is_(None)).values(draft_run_id=draft.run_id, draft_text=draft.text, draft_sticker=json.dumps(draft.sticker, separators=(',', ':')) if draft.sticker else None, owner_note=draft.owner_note, draft_status=draft.action if terminal else "ready", draft_error_code=draft.error_code, updated_at=now(), version=TelegramBusinessMessage.version + 1))
        notify_owner = False
        if int(getattr(changed, "rowcount", 0) or 0) == 1 and draft.action == "handoff":
            existing_notice = (await db.execute(select(Notification.id).where(
                Notification.dedup_key == f"telegram-handoff:{message.id}",
            ))).first()
            notify_owner = existing_notice is None
        if notify_owner:
            db.add(Notification(owner_id=item.owner_id, kind="telegram.handoff", title="Telegram: требуется ваше внимание",
                                body="Откройте сообщение в настройках Telegram.",
                                dedup_key=f"telegram-handoff:{message.id}", data_json={"message_id": message.id}))
        await db.commit()
        if int(getattr(changed, "rowcount", 0) or 0) != 1:
            raise error(409, "VERSION_CONFLICT", "Сообщение изменилось во время подготовки ответа.")
        if notify_owner and item.owner_telegram_id and draft.owner_note:
            try:
                authorize(item, "telegram.notify_owner", external=True)
                async with TelegramClient(decrypt_secret(item.encrypted_token)) as client:
                    await client.send_message(item.owner_telegram_id, f"{message.chat_title}\n{draft.owner_note}",
                                              reply_markup=trace_keyboard(answer_trace_url(item.bot_username, draft.run_id)))
            except Exception:  # noqa: BLE001 - durable Notification survives failed Telegram delivery
                logger.info("Telegram handoff notification unavailable")
    except TelegramAIError as exc:
        from .telegram_command_errors import notice
        failed = await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.id == message.id, TelegramBusinessMessage.version == claimed_version).values(draft_status="failed", draft_run_id=exc.run_id, draft_error_code=exc.code, updated_at=now(), version=TelegramBusinessMessage.version + 1))
        await db.commit()
        if automatic and int(getattr(failed, "rowcount", 0) or 0) == 1:
            from .telegram_personal_dialogue import _send_owner
            title = f"Автоответчик Telegram · {message.chat_title}" if message.chat_title else "Автоответчик Telegram"
            try:
                await _send_owner(item.id, f"{title}\n{notice(exc.code)}\nID: {message.id}",
                                  reply_markup=trace_keyboard(answer_trace_url(item.bot_username, exc.run_id)))
            except Exception:  # noqa: BLE001 - the recorded failure remains available via /errors
                logger.info("Telegram business failure notice unavailable")
        raise error(409, exc.code, notice(exc.code)) from None
    except HTTPException as exc:
        # Stale automatic decisions still incurred provider usage: keep that audit
        # while making both the run and claimed generation terminal/failed.
        detail: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
        code = detail.get("code", "VERSION_CONFLICT")
        if draft is not None:
            await discard_business_draft(db, draft, code)
        await db.execute(update(TelegramBusinessMessage).where(
            TelegramBusinessMessage.id == message.id, TelegramBusinessMessage.version == claimed_version,
            TelegramBusinessMessage.draft_status == "generating",
        ).values(draft_status="failed", draft_run_id=draft.run_id if draft else None,
                 draft_error_code=code, version=TelegramBusinessMessage.version + 1))
        await db.commit()
        raise
    await db.refresh(message)
    return message


async def send_reply(db: AsyncSession, item: TelegramIntegration, message: TelegramBusinessMessage, version: int, text: str, *, automatic: bool = False) -> TelegramBusinessMessage:
    if not item.enabled or not item.encrypted_token or not item.owner_telegram_id or message.deleted_at or message.direction != "inbound":
        raise error(409, "TELEGRAM_MESSAGE_UNAVAILABLE", "Сообщение недоступно для ответа.")
    if automatic and not item.auto_reply:
        raise error(403, "POLICY_DENIED", "Автоответы отключены.")
    if automatic and message.draft_status in {"no_reply", "handoff"}:
        raise error(409, "TELEGRAM_MESSAGE_UNAVAILABLE", "Решение секретаря не предназначено для отправки собеседнику.")
    if message.draft_status == "sent":
        if message.draft_text == text:
            return message
        raise error(409, "ALREADY_SENT", "На это сообщение уже отправлен ответ.")
    if message.version != version or message.draft_status in {"generating", "sending", "unknown"}:
        raise error(409, "VERSION_CONFLICT", "Обновите состояние сообщения перед отправкой.")
    # The AI sticker belongs to its draft: an owner-edited text goes out without it.
    sticker = json.loads(message.draft_sticker) if message.draft_sticker and text.strip() in {"", (message.draft_text or "").strip()} else {}
    if (not text.strip() and not sticker) or len(text) > 4096:
        raise error(422, "VALIDATION_ERROR", "Ответ должен содержать от 1 до 4096 символов.")
    if item.last_error_code == "TELEGRAM_RATE_LIMITED" and item.lease_expires_at and utc(item.lease_expires_at) > now():
        raise error(429, "TELEGRAM_RATE_LIMITED", "Telegram просит подождать перед повторной отправкой.")
    send_token = item.encrypted_token
    async with TelegramClient(decrypt_secret(send_token)) as client:
        connection = await verified_connection(db, item, client, message.business_connection_id, fresh=True)
        await db.commit()
        if not connection or not connection.rights.get("can_reply"):
            raise error(403, "TELEGRAM_REPLY_DENIED", "Telegram отозвал право отвечать в этом чате.")
        recent = (await db.execute(select(TelegramBusinessMessage.sent_at).where(TelegramBusinessMessage.integration_id == item.id, TelegramBusinessMessage.business_connection_id == connection.id, TelegramBusinessMessage.chat_id == message.chat_id, TelegramBusinessMessage.direction == "inbound", TelegramBusinessMessage.deleted_at.is_(None)).order_by(TelegramBusinessMessage.sent_at.desc()).limit(1))).scalar_one_or_none()
        if recent is None or utc(recent) < now() - timedelta(hours=24):
            raise error(403, "TELEGRAM_REPLY_WINDOW_EXPIRED", "Окно ответа Telegram (24 часа) истекло.")
        # Human owner activity since this inbound message suppresses automatic replies.
        if automatic:
            await check_automatic_reply_current(db, item, message)
            sent_recently = list((await db.execute(select(TelegramBusinessMessage.chat_id).where(TelegramBusinessMessage.integration_id == item.id, TelegramBusinessMessage.draft_status == "sent", TelegramBusinessMessage.updated_at >= now() - timedelta(minutes=1)))).scalars())
            if len(sent_recently) >= 20 or sent_recently.count(message.chat_id) >= 6:
                raise error(429, "TELEGRAM_RATE_LIMITED", "Лимит автоматических ответов достигнут.")
        descriptor = ToolDescriptor("telegram.reply", "Reply to the verified customer chat", "telegram.reply", lambda arguments: arguments, lambda arguments: asyncio.sleep(0, result={}), external_effect=True)
        ServerPolicyEngine().authorize(descriptor, ToolCall("telegram.reply", {"chat_id": message.chat_id}), PermissionContext(actor=f"telegram:{item.id}", scopes=frozenset({"telegram.reply"}), allow_external_effects=not automatic or item.auto_reply, policy_id="telegram-business"))
        # Atomic pre-send claim. Ambiguous transport results stay unknown and
        # never auto-retry; Telegram sendMessage has no idempotency parameter.
        generated_run = message.draft_run_id if text == (message.draft_text or "") else None
        keyboard = trace_keyboard(answer_trace_url(item.bot_username, generated_run))
        markup: dict[str, Any] = {"reply_markup": keyboard} if keyboard else {}
        claimed = await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.id == message.id, TelegramBusinessMessage.version == version, TelegramBusinessMessage.deleted_at.is_(None), TelegramBusinessMessage.draft_status.in_(["none", "ready", "failed"] if automatic else ["none", "ready", "failed", "no_reply", "handoff"])).values(draft_status="sending", draft_run_id=generated_run, draft_text=text, draft_error_code=None, updated_at=now(), version=TelegramBusinessMessage.version + 1))
        await db.commit()
        if int(getattr(claimed, "rowcount", 0) or 0) != 1:
            raise error(409, "VERSION_CONFLICT", "Ответ уже отправляется или сообщение изменено.")
        await db.refresh(message); claimed_version = message.version
        await db.refresh(item)
        if not item.enabled or item.encrypted_token != send_token or (automatic and not item.auto_reply):
            message.draft_status = "failed"; message.draft_error_code = "TELEGRAM_PAUSED"; message.version += 1
            await db.commit()
            raise error(409, "TELEGRAM_PAUSED", "Telegram-ассистент приостановлен.")
        try:
            if text.strip():
                sent = await client.send_message(message.chat_id, text, business_connection_id=connection.id, **markup)
            else:
                sent = await client.send_sticker(message.chat_id, sticker["file_id"], business_connection_id=connection.id, **markup)
        except TelegramError as exc:
            ambiguous = exc.code in {"timeout", "network_error", "invalid_response"} or (isinstance(exc.code, int) and exc.code >= 500)
            if exc.code == 429:
                # Share the bot-wide cooldown with polling and manual sends.
                item.last_error_code = "TELEGRAM_RATE_LIMITED"
                item.lease_expires_at = now() + timedelta(seconds=min(max(exc.retry_after or 30, 1), 86400))
            await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.id == message.id, TelegramBusinessMessage.version == claimed_version).values(draft_status="unknown" if ambiguous else "failed", draft_error_code=remote_code(exc), version=TelegramBusinessMessage.version + 1))
            await db.commit()
            raise error(503, "TELEGRAM_DELIVERY_UNKNOWN" if ambiguous else remote_code(exc), "Проверьте переписку Telegram перед повторной отправкой.") from None
        if not integer(sent.get("message_id")):
            message.draft_status = "unknown"; message.draft_error_code = "TELEGRAM_DELIVERY_UNKNOWN"; message.version += 1
            await db.commit()
            raise error(503, "TELEGRAM_DELIVERY_UNKNOWN", "Проверьте переписку Telegram.")
        if text.strip() and sticker:
            try:
                await client.send_sticker(message.chat_id, sticker["file_id"], business_connection_id=connection.id, **markup)
            except Exception:  # noqa: BLE001 - the text reply is already sent; a sticker is never retried
                logger.info("Telegram sticker delivery unavailable")
        await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.id == message.id, TelegramBusinessMessage.version == claimed_version).values(draft_status="sent", reply_message_id=sent["message_id"], draft_error_code=None, version=TelegramBusinessMessage.version + 1))
        # Reuse the inbound record as reply history without persisting an entire
        # raw Telegram response. The draft contains the actual sent text.
        await db.commit(); await db.refresh(message)
        return message


async def auto_reply_once(integration_id: str) -> None:
    async with database.SessionLocal() as db:
        item = await db.get(TelegramIntegration, integration_id)
        if not item or not item.enabled or not item.auto_reply or not item.encrypted_token or not item.owner_telegram_id:
            return
        candidates = list((await db.execute(select(TelegramBusinessMessage.id).where(
            TelegramBusinessMessage.integration_id == item.id,
            TelegramBusinessMessage.direction == "inbound", TelegramBusinessMessage.deleted_at.is_(None),
            TelegramBusinessMessage.draft_status == "none",
            TelegramBusinessMessage.sent_at <= now() - timedelta(seconds=item.reply_delay_seconds),
            TelegramBusinessMessage.sent_at >= now() - timedelta(seconds=item.reply_delay_seconds + 300),
        ).order_by(TelegramBusinessMessage.sent_at.desc(), TelegramBusinessMessage.telegram_message_id.desc()))).scalars())
        handled_chats: set[tuple[str, int]] = set()
        for message_id in candidates:
            # A failed poll/send rolls back and expires ORM state. Load each next
            # candidate explicitly rather than accessing expired objects implicitly.
            message = await db.get(TelegramBusinessMessage, message_id, populate_existing=True)
            if message is None or message.deleted_at or message.draft_status != "none":
                continue
            chat_key = (message.business_connection_id, message.chat_id)
            if chat_key in handled_chats:
                continue
            if len(handled_chats) >= 10:
                break
            handled_chats.add(chat_key)
            try:
                await db.refresh(item)
                if not item.enabled or not item.auto_reply:
                    return
                await check_automatic_reply_current(db, item, message)
                prepared = await generate_draft(db, item, message, message.version, automatic=True)
                if prepared.draft_status == "ready":
                    # The same worker cannot ingest while the model is running.
                    # Fetch pending updates before checking whether this reply is
                    # still current. A busy lease/failure leaves a manual draft.
                    if await poll_once(item.id, timeout=0) is None:
                        continue
                    await send_reply(db, item, prepared, prepared.version, prepared.draft_text or "", automatic=True)
            except (HTTPException, TelegramError):
                await db.rollback()
                continue


async def digest_once(integration_id: str, *, at: datetime | None = None) -> None:
    """Claim the local calendar day before delivery; no catch-up/retry on failure."""
    from datetime import time
    from zoneinfo import ZoneInfo

    from app.domains.briefings import build_digest

    from .telegram_reminders import quiet_delivery_at

    instant = at or now()
    async with database.SessionLocal() as db:
        item = await db.get(TelegramIntegration, integration_id)
        if not item or not item.enabled or not item.encrypted_token or not item.owner_telegram_id or not item.digest_time:
            return
        authorize(item, 'reminders.write')
        tz = ZoneInfo(item.timezone)
        local = utc(instant).astimezone(tz)
        scheduled = datetime.combine(local.date(), time.fromisoformat(item.digest_time), tz)
        if item.pending_digest_on and item.pending_digest_at:
            if utc(item.pending_digest_at) > utc(instant):
                return
            day = item.pending_digest_on
            source_at = datetime.combine(day, time.fromisoformat(item.digest_time), tz).astimezone(UTC)
        else:
            if not scheduled <= local < scheduled + timedelta(hours=2):
                return
            day = local.date()
            source_at = instant
        deferred = quiet_delivery_at(item, instant)
        if deferred > utc(instant):
            # Persist the explicitly postponed digest, unlike catch-up after an
            # offline missed window. Quiet hours take precedence over its time.
            await db.execute(update(TelegramIntegration).where(
                TelegramIntegration.id == item.id, TelegramIntegration.enabled.is_(True),
                or_(TelegramIntegration.last_digest_on.is_(None), TelegramIntegration.last_digest_on < day),
            ).values(pending_digest_on=day, pending_digest_at=deferred))
            await db.commit()
            return
        authorize(item, "tasks.read")
        text = await build_digest(db, item.owner_id, tz, source_at)
        authorize(item, "telegram.notify_owner", external=True)
        claimed = await db.execute(update(TelegramIntegration).where(
            TelegramIntegration.id == item.id, TelegramIntegration.enabled.is_(True),
            TelegramIntegration.encrypted_token == item.encrypted_token,
            TelegramIntegration.digest_time == item.digest_time, TelegramIntegration.timezone == item.timezone,
            or_(TelegramIntegration.last_digest_on.is_(None), TelegramIntegration.last_digest_on < day),
        ).values(last_digest_on=day, pending_digest_on=None, pending_digest_at=None))
        if int(getattr(claimed, "rowcount", 0) or 0) != 1:
            await db.rollback()
            return
        authorize(item, 'notifications.write')
        db.add(Notification(owner_id=item.owner_id, kind='telegram.digest',
            title='Daily briefing', body='Open Aelys to review your agenda.',
            dedup_key=f'telegram-digest:{item.id}:{day.isoformat()}', data_json={'day': day.isoformat()}))
        await db.commit()
        try:
            async with TelegramClient(decrypt_secret(item.encrypted_token)) as client:
                await client.send_message(item.owner_telegram_id, text)
        except Exception:  # noqa: BLE001 - claimed day is durable; do not duplicate delivery
            logger.info("Telegram digest delivery unavailable")


async def poll_integration_safely(integration_id: str) -> bool:
    """Keep one integration failure isolated from the supervised connector."""
    try:
        await poll_once(integration_id)
        from .telegram_commands import command_iteration
        await command_iteration(integration_id)
        from .telegram_task_suggestions import suggestion_iteration
        await suggestion_iteration(integration_id)
        await auto_reply_once(integration_id)
        from .telegram_reminders import deliver_telegram_reminders
        await deliver_telegram_reminders(integration_id)
        from .telegram_agent_delivery import deliver_agent_replies
        await deliver_agent_replies(integration_id)
        await digest_once(integration_id)
        from .telegram_personal_dialogue import personal_iteration
        await personal_iteration(integration_id)
        from .telegram_guest import guest_iteration
        await guest_iteration(integration_id)
        from .telegram_group import schedule_group_turn
        schedule_group_turn(integration_id)
    except Exception:  # noqa: BLE001 - isolate one integration from the supervisor
        # No customer text, token, request URL or provider exception is emitted.
        return False
    return True


async def connector_iteration() -> None:
    async with database.SessionLocal() as db:
        ids = list((await db.execute(select(TelegramIntegration.id).where(TelegramIntegration.enabled.is_(True), TelegramIntegration.encrypted_token.is_not(None)))).scalars())
        # Acquire integration/source/action in order before draft recovery touches
        # message rows. Include paused integrations in retention invalidation.
        from .telegram_task_suggestions import invalidate_suggestions
        for integration_id in (await db.scalars(select(TelegramIntegration.id).order_by(TelegramIntegration.id))).all():
            await invalidate_suggestions(db, integration_id=integration_id, at=now(), before=now()-timedelta(days=7))
        # Failed workers never blindly re-send ambiguous deliveries.
        from .telegram_chat import recover_stale_sends
        await recover_stale_sends(db)
        await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.draft_status == "sending", TelegramBusinessMessage.updated_at < now() - timedelta(minutes=3)).values(draft_status="unknown", draft_error_code="TELEGRAM_DELIVERY_UNKNOWN", version=TelegramBusinessMessage.version + 1))
        await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.draft_status == "generating", TelegramBusinessMessage.updated_at < now() - timedelta(minutes=3)).values(draft_status="failed", draft_error_code="AI_INTERRUPTED", version=TelegramBusinessMessage.version + 1))
        # Minimal retention: expired business message contents are erased.
        await db.execute(update(TelegramBusinessMessage).where(TelegramBusinessMessage.deleted_at.is_(None), TelegramBusinessMessage.sent_at < now() - timedelta(days=7)).values(text="", draft_text=None, draft_sticker=None, owner_note=None, media_metadata=None, reply_to_telegram_message_id=None, chat_title="", deleted_at=now(), version=TelegramBusinessMessage.version + 1))
        await db.execute(delete(TelegramBusinessCommand).where(TelegramBusinessCommand.created_at < now() - timedelta(days=7)))
        await db.commit()
    for integration_id in ids:
        await poll_integration_safely(integration_id)
    from app.domains.google_calendar_sync import sync_due_google_calendars
    await sync_due_google_calendars()


async def connector_loop() -> None:
    """Background connector works on loopback with no publicly exposed webhook."""
    # Import inside loop so no credentials/DB are touched merely by importing app.
    recovered = False
    try:
        while True:
            try:
                if not recovered:
                    from .telegram_guest import fail_interrupted_guest_jobs
                    from .telegram_personal_queue import fail_interrupted_personal_jobs
                    await fail_interrupted_personal_jobs()
                    await fail_interrupted_guest_jobs()
                    recovered = True
                await connector_iteration()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - retry while database migrations finish
                await asyncio.sleep(0)
            await asyncio.sleep(3)
    finally:
        from .telegram_group import stop_group_turns
        from .telegram_guest import stop_guest_turns
        from .telegram_personal_dialogue import stop_personal_turns
        await stop_personal_turns()
        await stop_guest_turns()
        await stop_group_turns()
