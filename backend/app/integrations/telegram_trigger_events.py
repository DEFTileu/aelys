"""Owner-subscribed events from the Telegram connector's verified update stream."""

from __future__ import annotations

import hashlib
import re
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from app.ai.crypto import decrypt_secret, encrypt_secret
from app.automation.hooks import enqueue
from app.core.models import AutomationOutbox, AutomationRule
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .telegram_models import TelegramBusinessConnection, TelegramIntegration
from .telegram_service import integer, mapping, utc
from .telegram_transport import TelegramClient, TelegramError

EVENT_TEXT_LIMIT = 1000
MESSAGE = "telegram.message"
MENTION = "telegram.mention"


def valid_chat_conditions(kind: str, conditions: dict[str, Any]) -> bool:
    chat_id = conditions.get("chat_id")
    if type(chat_id) is not int or not 0 < abs(chat_id) < 2**52:
        return False
    return set(conditions) == {"chat_id"} or (
        kind == MENTION and set(conditions) == {"chat_id", "mention_target"}
        and conditions["mention_target"] in ("owner", "bot")
    )


def _subscription(rule: AutomationRule, chat_id: int) -> dict[str, Any] | None:
    conditions = rule.conditions_json
    if (
        not rule.enabled
        or rule.deleted_at
        or rule.policy_ref != "personal_agent"
        or not isinstance(conditions, dict)
        or not valid_chat_conditions(rule.trigger_kind, conditions)
        or conditions["chat_id"] != chat_id
    ):
        return None
    actions = rule.actions_json
    if not isinstance(actions, list) or len(actions) != 1:
        return None
    action = actions[0]
    if (
        isinstance(action, dict)
        and action.get("kind") == "run_personal_agent"
        and isinstance(action.get("args"), dict)
    ):
        return action["args"]
    return None


async def _mention_targets(
    text: str, entities: object, item: TelegramIntegration, client: TelegramClient,
    owner_names: dict[int, set[str]], requested: set[str | None],
) -> set[str]:
    targets: set[str] = set()
    if not isinstance(entities, list):
        return targets
    candidates: set[str] = set()
    encoded = text.encode("utf-16-le")
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        start, size = entity.get("offset"), entity.get("length")
        if (
            type(start) is not int
            or type(size) is not int
            or start < 0
            or size < 1
            or 2 * (start + size) > len(encoded)
        ):
            continue
        if entity.get("type") == "text_mention":
            user = entity.get("user")
            if (
                isinstance(user, dict)
                and type(user.get("id")) is int
                and user["id"] in (item.bot_id, item.owner_telegram_id)
            ):
                targets.add("owner" if user["id"] == item.owner_telegram_id else "bot")
        if entity.get("type") in ("mention", "bot_command"):
            name = encoded[2 * start : 2 * (start + size)].decode("utf-16-le", errors="replace")
            if entity["type"] == "bot_command":
                command = re.fullmatch(r"/[A-Za-z0-9_]+@([A-Za-z0-9_]+)", name)
                if command and command[1].lower() == item.bot_username.lower():
                    targets.add("bot")
                continue
            if not re.fullmatch(r"@[A-Za-z0-9_]+", name):
                continue
            username = name[1:].lower()
            if username == item.bot_username.lower():
                targets.add("bot")
            else:
                candidates.add(username)
    owner_id = item.owner_telegram_id
    need_owner = "owner" in requested or (None in requested and not targets)
    if not need_owner or "owner" in targets or not candidates or not owner_id or owner_id <= 0:
        return targets
    if owner_id not in owner_names:
        owner_names[owner_id] = await _verified_owner_names(client, owner_id)
    if not candidates.isdisjoint(owner_names[owner_id]):
        targets.add("owner")
    return targets


async def _verified_owner_names(client: TelegramClient, owner_id: int) -> set[str]:
    try:
        profile = await client.get_private_chat(owner_id)
    except TelegramError as exc:
        if exc.code in (400, 403, 404):
            return set()
        raise
    if type(profile.get("id")) is not int or profile["id"] != owner_id or profile.get("type") != "private":
        return set()
    active = profile.get("active_usernames")
    names = [profile.get("username")]
    if isinstance(active, list):
        names.extend(active)
    return {value.lower() for value in names if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]+", value)}


def _credential_binding(item: TelegramIntegration) -> str:
    # Reconnecting the same bot reuses its integration row but replaces the ciphertext.
    return hashlib.sha256((item.encrypted_token or "").encode()).hexdigest()


async def enqueue_telegram_events(
    db: AsyncSession,
    item: TelegramIntegration,
    message: dict[str, Any],
    client: TelegramClient,
    owner_names: dict[int, set[str]],
    *,
    connection_id: str | None = None,
) -> None:
    sender, chat = mapping(message.get("from")), mapping(message.get("chat"))
    sender_id, chat_id, message_id = sender.get("id"), chat.get("id"), message.get("message_id")
    if (
        not item.enabled
        or item.deleted_at
        or not item.encrypted_token
        or not item.owner_telegram_id
        or not integer(sender_id)
        or sender_id <= 0
        or sender.get("is_bot") is not False
        or sender_id in (item.owner_telegram_id, item.bot_id)
        or not integer(chat_id)
        or not integer(message_id)
        or message_id <= 0
        or not integer(message.get("date"))
        or any(
            key in message
            for key in (
                "sender_chat",
                "sender_business_bot",
                "forward_origin",
                "forward_from",
                "forward_from_chat",
                "forward_sender_name",
                "forward_date",
                "is_automatic_forward",
            )
        )
    ):
        return
    if connection_id is None:
        if chat.get("type") not in ("group", "supergroup") or chat_id >= 0:
            return
    elif chat.get("type") != "private" or chat_id != sender_id:
        return
    text = message.get("text", message.get("caption", ""))
    if not isinstance(text, str) or len(text) > 4096:
        return
    if not text and not any(
        key in message
        for key in (
            "photo",
            "video",
            "audio",
            "voice",
            "document",
            "sticker",
            "animation",
            "video_note",
            "location",
            "contact",
            "poll",
            "dice",
            "venue",
        )
    ):
        return
    rules = (
        await db.scalars(
            select(AutomationRule).where(
                AutomationRule.owner_id == item.owner_id,
                AutomationRule.enabled.is_(True),
                AutomationRule.deleted_at.is_(None),
                AutomationRule.policy_ref == "personal_agent",
                AutomationRule.trigger_kind.in_((MENTION, MESSAGE)),
            )
        )
    ).all()
    subscriptions: dict[tuple[str, str | None], dict[str, int]] = {}
    text_grants: set[str] = set()
    for rule in rules:
        args = _subscription(rule, chat_id)
        if args is None or message["date"] < int(utc(rule.updated_at).timestamp()):
            continue
        key = (rule.trigger_kind, rule.conditions_json.get("mention_target"))
        subscriptions.setdefault(key, {})[rule.id] = rule.version
        if args.get("include_event_text") is True:
            text_grants.add(rule.id)
    requested = {target for kind, target in subscriptions if kind == MENTION}
    targets = await _mention_targets(
        text, message.get("entities" if "text" in message else "caption_entities"), item, client, owner_names, requested
    ) if requested else set()
    for (kind, target), grants in subscriptions.items():
        if kind == MENTION and (not targets or (target is not None and target not in targets)):
            continue
        source = f"{kind}/{item.id}/{item.bot_id}/{connection_id or ''}/{chat_id}/{message_id}"
        event_id = str(uuid5(NAMESPACE_URL, f"{source}/{target}" if target else source))
        if await db.scalar(
            select(AutomationOutbox.id).where(
                AutomationOutbox.owner_id == item.owner_id,
                AutomationOutbox.kind == kind,
                AutomationOutbox.event_id == event_id,
            )
        ):
            continue
        payload = {
            "chat_id": chat_id,
            "integration_id": item.id,
            "connection_id": connection_id,
            "bot_id": item.bot_id,
            "owner_telegram_id": item.owner_telegram_id,
            "credential_binding": _credential_binding(item),
            "rule_versions": grants,
        }
        if target is not None:
            payload["mention_target"] = target
        if text and not text_grants.isdisjoint(grants):
            payload["encrypted_text"] = encrypt_secret(text[:EVENT_TEXT_LIMIT])
        enqueue(db, item.owner_id, kind, event_id, payload)


async def telegram_event_source_is_current(
    db: AsyncSession, rule: AutomationRule, payload: dict[str, Any]
) -> bool:
    chat_id = payload.get("chat_id")
    if (
        type(chat_id) is not int
        or _subscription(rule, chat_id) is None
        or rule.conditions_json.get("mention_target") != payload.get("mention_target")
        or rule.trigger_kind not in (MESSAGE, MENTION)
        or payload.get("rule_versions", {}).get(rule.id) != rule.version
    ):
        return False
    item = await db.get(TelegramIntegration, payload.get("integration_id"), populate_existing=True)
    if (
        item is None
        or item.owner_id != rule.owner_id
        or item.deleted_at
        or not item.enabled
        or not item.encrypted_token
        or item.owner_telegram_id != payload.get("owner_telegram_id")
        or item.bot_id != payload.get("bot_id")
        or _credential_binding(item) != payload.get("credential_binding")
    ):
        return False
    connection_id = payload.get("connection_id")
    if connection_id is None:
        return chat_id < 0
    connection = await db.get(TelegramBusinessConnection, connection_id, populate_existing=True)
    return bool(
        chat_id > 0
        and connection
        and connection.enabled
        and connection.integration_id == item.id
        and connection.owner_id == rule.owner_id
        and connection.telegram_user_id == item.owner_telegram_id
    )


def telegram_event_text(rule: AutomationRule, payload: dict[str, Any]) -> str | None:
    """Read after checking current source and server-outbox provenance."""
    args = _subscription(rule, payload["chat_id"])
    if (
        args is not None
        and args.get("include_event_text") is True
        and payload["rule_versions"].get(rule.id) == rule.version
        and payload.get("encrypted_text")
    ):
        return decrypt_secret(payload["encrypted_text"])[:EVENT_TEXT_LIMIT]
    return None
