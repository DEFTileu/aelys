"""Authenticated configuration API; tokens are write-only and never serialized."""
import hmac
import re
import secrets
import unicodedata
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from app.ai.crypto import decrypt_secret, encrypt_secret
from app.core.db import get_db
from app.core.models import AIProvider, AIProviderSecret, now
from app.core.security import current_principal, token_hash
from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import telegram_chat
from . import telegram_service as service
from .telegram_models import TelegramBusinessMessage, TelegramIntegration
from .telegram_transport import TelegramClient, TelegramError

router = APIRouter(prefix="/integrations/telegram", tags=["Telegram Business"])


class ConnectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_token: SecretStr = Field(min_length=20, max_length=200)


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    enabled: bool | None = None
    auto_reply: bool | None = None
    provider_id: str | None = Field(default=None, max_length=36)
    model: str | None = Field(default=None, max_length=200)
    instructions: str | None = Field(default=None, max_length=10_000)
    timezone: str | None = Field(default=None, max_length=64)
    deadline_reminders: bool | None = None
    quiet_start: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    quiet_end: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    digest_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    reply_delay_seconds: int | None = Field(default=None, ge=0, le=900)
    serper_api_key: SecretStr | None = Field(default=None, max_length=256)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ValueError, KeyError):
                raise ValueError("Use a valid IANA timezone") from None
        return value


class MessageVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)


class SendIn(MessageVersion):
    text: str = Field(max_length=4096)  # empty only for a sticker-only draft; service validates


class ConnectionOut(BaseModel):
    id: str
    enabled: bool
    can_reply: bool
    telegram_user_id: int


class StatusOut(BaseModel):
    deadline_reminders: bool
    quiet_start: str | None
    quiet_end: str | None
    timezone: str
    digest_time: str | None
    reply_delay_seconds: int
    status_text: str | None
    status_until: datetime | None
    configured: bool
    serper_configured: bool = False
    id: str | None
    version: int | None
    bot_username: str | None
    bot_name: str | None
    business_capable: bool
    enabled: bool
    auto_reply: bool
    owner_telegram_id: int | None
    provider_id: str | None
    model: str | None
    instructions: str
    last_polled_at: datetime | None
    last_error_code: str | None
    connections: list[ConnectionOut]


class BindingOut(BaseModel):
    url: str
    expires_at: datetime


class MessageMediaOut(BaseModel):
    kind: Literal['photo','voice','audio','sticker']
    file_size: int | None
    emoji: str | None = None
    animated: bool = False


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    version: int
    business_connection_id: str
    chat_id: int
    telegram_message_id: int
    sender_id: int | None
    chat_title: str
    text: str
    sent_at: datetime
    direction: str
    owner_note: str | None
    draft_text: str | None
    draft_sticker_emoji: str | None = None
    draft_status: str
    draft_error_code: str | None
    deleted_at: datetime | None
    media: MessageMediaOut | None = None
    reply_message_id: int | None = None
    reply_to_telegram_message_id: int | None = None

    @field_validator("sent_at", "deleted_at")
    @classmethod
    def utc_instant(cls,value: datetime | None) -> datetime | None:
        return service.utc(value) if value is not None else None


@router.get("/status", response_model=StatusOut)
async def status(response: Response, principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return await service.status(db, principal[0].id)


@router.post("/connect", response_model=StatusOut)
async def connect(body: ConnectIn, principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    token = body.bot_token.get_secret_value().strip()
    if not re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,150}", token):
        raise service.error(422, "TELEGRAM_TOKEN_INVALID", "Введите токен бота из BotFather.")
    try:
        async with TelegramClient(token) as client:
            bot = await client.get_me()
            hook = await client.get_webhook_info()
    except TelegramError as exc:
        raise service.error(503, service.remote_code(exc), "Не удалось проверить токен Telegram.") from None
    if hook.get("url"):
        raise service.error(409, "TELEGRAM_WEBHOOK_CONFLICT", "У бота уже настроен webhook. Отключите его самостоятельно, если хотите использовать локальный опрос Aelys.")
    if not service.integer(bot.get("id")) or bot.get("is_bot") is not True or not isinstance(bot.get("username"), str) or not re.fullmatch(r"[A-Za-z0-9_]{3,64}", bot["username"]):
        raise service.error(503, "TELEGRAM_RESPONSE_INVALID", "Telegram вернул некорректные данные бота.")
    item = (await db.execute(select(TelegramIntegration).where(TelegramIntegration.owner_id == principal[0].id))).scalar_one_or_none()
    if item and item.encrypted_token and item.bot_id == bot["id"] and hmac.compare_digest(decrypt_secret(item.encrypted_token), token):
        # Retrying a successful credential submission must not purge a live
        # connector's binding/messages or disable its configured assistant.
        item.business_capable = bot.get("can_connect_to_business") is True
        item.bot_username = bot["username"]
        await db.commit()
        return await service.status(db, principal[0].id)
    if item is None:
        item = TelegramIntegration(owner_id=principal[0].id, bot_id=bot["id"], bot_username=bot["username"], bot_name=str(bot.get("first_name") or "Telegram")[:200], business_capable=bot.get("can_connect_to_business") is True)
        db.add(item)
    else:
        # Replacing a bot invalidates every binding, cached permission and update.
        await service.purge_integration(db, item)
        item.bot_id = bot["id"]; item.bot_username = bot["username"]; item.bot_name = str(bot.get("first_name") or "Telegram")[:200]
        item.business_capable = bot.get("can_connect_to_business") is True
        item.version += 1
    item.encrypted_token = encrypt_secret(token)
    item.enabled = True; item.auto_reply = False; item.owner_telegram_id = None
    item.binding_code_hash = None; item.binding_expires_at = None; item.last_update_id = -1
    item.lease_owner = None; item.lease_expires_at = None; item.last_error_code = None
    await db.commit()
    return await service.status(db, principal[0].id)


@router.post("/binding", response_model=BindingOut)
async def binding(principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    item = await service.get_integration(db, principal[0].id)
    if not item.enabled:
        raise service.error(409, "TELEGRAM_PAUSED", "Возобновите подключение перед привязкой.")
    code = secrets.token_urlsafe(24)
    item.binding_code_hash = token_hash(code); item.binding_expires_at = now() + timedelta(minutes=10)
    item.version += 1
    await db.commit()
    return {"url": f"https://t.me/{item.bot_username}?start=aelys_{code}", "expires_at": item.binding_expires_at}


@router.patch("/settings", response_model=StatusOut)
async def settings(body: SettingsIn, principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    item = await service.get_integration(db, principal[0].id)
    values = body.model_dump(exclude_unset=True, exclude={"version"})
    if "serper_api_key" in values:
        raw = values.pop("serper_api_key")
        cleaned = raw.get_secret_value().strip() if raw is not None else ""
        if cleaned and (
            not 8 <= len(cleaned) <= 256
            or any(char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in cleaned)
        ):
            raise service.error(422, "VALIDATION_ERROR", "Некорректный ключ Serper.")
        values["encrypted_serper_api_key"] = encrypt_secret(cleaned) if cleaned else None
    if any(values.get(key) is None for key in ("enabled", "auto_reply", "instructions", "timezone", "reply_delay_seconds", "deadline_reminders") if key in values):
        raise service.error(422, "VALIDATION_ERROR", "Настройка не может быть пустой.")
    quiet_start = values.get('quiet_start', item.quiet_start)
    quiet_end = values.get('quiet_end', item.quiet_end)
    if bool(quiet_start) != bool(quiet_end) or (quiet_start and quiet_start == quiet_end):
        raise service.error(422, "VALIDATION_ERROR", "Set both quiet-hour boundaries with different times, or clear both.")
    provider_id = values.get("provider_id", item.provider_id)
    touches_reply = bool({"enabled", "auto_reply", "provider_id", "model", "instructions"} & set(values))
    assistant_enabled = values.get("auto_reply", item.auto_reply) and values.get("enabled", item.enabled)
    if touches_reply and provider_id and ("provider_id" in values or assistant_enabled):
        provider = await db.get(AIProvider, provider_id)
        secret = (await db.execute(select(AIProviderSecret).where(AIProviderSecret.provider_id == provider_id, AIProviderSecret.owner_id == item.owner_id))).scalar_one_or_none()
        if not provider or provider.owner_id != item.owner_id or provider.deleted_at or not provider.enabled or provider.kind not in {"claude", "openrouter"} or not secret:
            raise service.error(409, "PROVIDER_REQUIRED", "Настройте активного AI-провайдера с ключом.")
    if touches_reply and assistant_enabled:
        if not provider_id:
            raise service.error(409, "PROVIDER_REQUIRED", "Для автоответов выберите настроенного AI-провайдера.")
        if not item.owner_telegram_id or not item.business_capable:
            raise service.error(409, "TELEGRAM_BINDING_REQUIRED", "Привяжите владельца и включите Secretary Mode в BotFather.")
    if 'digest_time' in values or 'timezone' in values:
        values['pending_digest_on'] = None
        values['pending_digest_at'] = None
    claimed = await db.execute(update(TelegramIntegration).where(TelegramIntegration.id == item.id, TelegramIntegration.version == body.version).values(**values, version=TelegramIntegration.version + 1))
    if int(getattr(claimed, 'rowcount', 0) or 0) == 1 and values.get('enabled') is False:
        from .telegram_task_suggestions import invalidate_suggestions
        await invalidate_suggestions(db, integration_id=item.id, at=now())
    await db.commit()
    if int(getattr(claimed, "rowcount", 0) or 0) != 1:
        raise service.error(409, "VERSION_CONFLICT", "Настройки уже изменились. Обновите подключение.")
    return await service.status(db, principal[0].id)


@router.post("/disconnect")
async def disconnect(principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    from .telegram_task_suggestions import lock_integration

    item = await service.get_integration(db, principal[0].id, configured=False)
    locked = await lock_integration(db, item.id)
    if locked is not None:
        item = locked
    # Unconditionally clear credentials in SQL so a concurrent save cannot survive disconnect.
    await db.execute(update(TelegramIntegration).where(TelegramIntegration.id == item.id).values(
        enabled=False, auto_reply=False, encrypted_token=None, encrypted_serper_api_key=None,
        status_text=None, status_until=None, digest_time=None,
        pending_digest_on=None, pending_digest_at=None,
        owner_telegram_id=None, binding_code_hash=None, binding_expires_at=None,
        lease_owner=None, lease_expires_at=None, version=TelegramIntegration.version + 1,
    ))
    await service.purge_integration(db, item)
    await db.commit()
    return {"disconnected": True}


@router.post("/sync")
async def sync(principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    item = await service.get_integration(db, principal[0].id)
    if not item.enabled:
        raise service.error(409, "TELEGRAM_PAUSED", "Подключение приостановлено.")
    integration_id = item.id
    await db.commit()
    processed = await service.poll_once(integration_id, timeout=0)
    return {"processed": processed or 0}


@router.get("/messages", response_model=list[MessageOut])
async def messages(response: Response, business_connection_id: str | None = None, chat_id: int | None = None,
                   principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    if (business_connection_id is None) != (chat_id is None):
        raise service.error(422, "INVALID_CHAT_FILTER", "Укажите business_connection_id и chat_id вместе.")
    live = [TelegramBusinessMessage.owner_id == principal[0].id, TelegramBusinessMessage.deleted_at.is_(None)]
    if business_connection_id is not None:
        rows = await db.execute(select(TelegramBusinessMessage).where(*live, TelegramBusinessMessage.business_connection_id == business_connection_id,
            TelegramBusinessMessage.chat_id == chat_id).order_by(TelegramBusinessMessage.sent_at.desc(), TelegramBusinessMessage.telegram_message_id.desc()).limit(500))
        return list(rows.scalars())
    recent = (await db.execute(select(TelegramBusinessMessage).where(*live).order_by(TelegramBusinessMessage.sent_at.desc()).limit(100))).scalars().all()
    # Newest message per chat, so every chat shows in the list even when older than the 100 newest overall.
    ranked = select(TelegramBusinessMessage.id.label("id"), TelegramBusinessMessage.sent_at.label("sent_at"), func.row_number().over(
        partition_by=(TelegramBusinessMessage.business_connection_id, TelegramBusinessMessage.chat_id),
        order_by=(TelegramBusinessMessage.sent_at.desc(), TelegramBusinessMessage.telegram_message_id.desc())).label("rn")).where(*live).subquery()
    latest_ids = select(ranked.c.id).where(ranked.c.rn == 1).order_by(ranked.c.sent_at.desc()).limit(100)
    latest = (await db.execute(select(TelegramBusinessMessage).where(TelegramBusinessMessage.id.in_(latest_ids)))).scalars().all()
    merged = {message.id: message for message in [*recent, *latest]}
    return sorted(merged.values(), key=lambda message: message.sent_at, reverse=True)


async def owned_message(db: AsyncSession, owner_id: str, message_id: str) -> tuple[TelegramIntegration, TelegramBusinessMessage]:
    item = await service.get_integration(db, owner_id)
    message = await db.get(TelegramBusinessMessage, message_id)
    if not message or message.owner_id != owner_id or message.integration_id != item.id or message.deleted_at:
        raise service.error(404, "NOT_FOUND", "Сообщение не найдено.")
    return item, message


@router.post("/messages/{message_id}/draft", response_model=MessageOut)
async def draft(message_id: str, body: MessageVersion, principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    item, message = await owned_message(db, principal[0].id, message_id)
    return await service.generate_draft(db, item, message, body.version)


@router.post("/messages/{message_id}/send", response_model=MessageOut)
async def send(message_id: str, body: SendIn, principal=Depends(current_principal), db: AsyncSession = Depends(get_db)):
    item, message = await owned_message(db, principal[0].id, message_id)
    try:
        return await service.send_reply(db, item, message, body.version, body.text)
    except TelegramError as exc:
        raise service.error(503, service.remote_code(exc), "Telegram недоступен.") from None


class ChatSendIn(BaseModel):
    model_config=ConfigDict(extra="forbid")
    business_connection_id: str = Field(min_length=1,max_length=256)
    chat_id: int = Field(strict=True,gt=0,le=2**52)
    text: str = Field(min_length=1,max_length=4096)
    reply_to_message_id: int | None = Field(default=None,strict=True,gt=0,le=2**52)


class ChatOut(BaseModel):
    business_connection_id: str
    chat_id: int
    can_send: bool
    send_disabled_code: str | None
    reply_window_expires_at: datetime | None


@router.get("/chats",response_model=list[ChatOut])
async def chats(response: Response,principal=Depends(current_principal),db: AsyncSession=Depends(get_db)):
    response.headers["Cache-Control"]="no-store"
    item=(await db.execute(select(TelegramIntegration).where(TelegramIntegration.owner_id==principal[0].id))).scalar_one_or_none()
    return await telegram_chat.chats(db,item) if item is not None else []


@router.get("/chats/{chat_id}/avatar", response_class=Response,
            responses={200:{"content":{"image/jpeg":{},"image/png":{},"image/webp":{},"image/gif":{}}}})
async def chat_avatar(chat_id: int,principal=Depends(current_principal),db: AsyncSession=Depends(get_db)):
    from .telegram_avatar import chat_avatar as load_avatar
    item=await service.get_integration(db,principal[0].id)
    known=(await db.execute(select(TelegramBusinessMessage.id).where(TelegramBusinessMessage.owner_id==principal[0].id,
        TelegramBusinessMessage.integration_id==item.id,TelegramBusinessMessage.chat_id==chat_id).limit(1))).first()
    if known is None:
        raise service.error(404,"NOT_FOUND","Чат не найден.")
    content,kind=await load_avatar(item,chat_id)
    return Response(content,media_type=kind,headers={"Cache-Control":"private, max-age=21600",
        "X-Content-Type-Options":"nosniff","Content-Security-Policy":"default-src 'none'; sandbox",
        "Content-Disposition":"inline"})


@router.post("/chats/send",response_model=MessageOut)
async def send_chat(body: ChatSendIn,response: Response,idempotency_key: str=Header(min_length=1,max_length=150),
                    principal=Depends(current_principal),db: AsyncSession=Depends(get_db)):
    response.headers["Cache-Control"]="no-store"
    item=await service.get_integration(db,principal[0].id)
    try:
        return await telegram_chat.send_chat(db,item,body.business_connection_id,body.chat_id,body.text,idempotency_key,body.reply_to_message_id)
    except TelegramError as exc:
        raise service.error(503,service.remote_code(exc),"Telegram недоступен.") from None


@router.get("/messages/{message_id}/media", response_class=Response,
            responses={200:{"content":{"image/jpeg":{},"image/png":{},"image/webp":{},"image/gif":{},"audio/ogg":{},"audio/mpeg":{},"audio/mp4":{},"audio/wav":{},"audio/flac":{},"audio/webm":{}}}})
async def message_media(message_id: str,principal=Depends(current_principal),db: AsyncSession=Depends(get_db)):
    from .telegram_business_media import preview_media
    item,message=await owned_message(db,principal[0].id,message_id)
    content,content_type=await preview_media(db,item,message)
    return Response(content,media_type=content_type,headers={"Cache-Control":"no-store",
        "X-Content-Type-Options":"nosniff","Content-Security-Policy":"default-src 'none'; sandbox",
        "Content-Disposition":"inline"})
