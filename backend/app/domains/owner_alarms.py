"""Durable alarm delivery. A Telegram send is claimed before network I/O."""

import asyncio
import logging
from datetime import UTC, datetime

from app.ai.crypto import decrypt_secret
from app.ai.models import PermissionContext, ToolCall
from app.ai.policy import ServerPolicyEngine
from app.core import db as database
from app.core.models import Notification, OwnerAlarm
from app.domains.recurrence import utc
from app.domains.reminders import ReminderNotification
from app.integrations.telegram_models import TelegramIntegration
from app.integrations.telegram_reminders import _authorize, quiet_delivery_at
from app.integrations.telegram_transport import TelegramError
from sqlalchemy import select, update

logger = logging.getLogger(__name__)


def bound(item: TelegramIntegration | None, alarm: OwnerAlarm) -> bool:
    return bool(
        item
        and item.owner_id == alarm.owner_id
        and item.enabled
        and not item.deleted_at
        and item.encrypted_token
        and item.owner_telegram_id
        and item.owner_telegram_id == alarm.recipient_id
        and item.bot_id == alarm.bot_id
    )


async def deliver_alarms(at: datetime | None = None) -> None:
    from app.integrations.telegram_service import TelegramClient

    instant = utc(at or datetime.now(UTC))
    async with database.SessionLocal() as db:
        bells = (
            await db.scalars(
                select(OwnerAlarm)
                .where(OwnerAlarm.notify_at <= instant, OwnerAlarm.notified.is_(False), OwnerAlarm.cancel_key.is_(None))
                .order_by(OwnerAlarm.notify_at, OwnerAlarm.id)
                .limit(200)
            )
        ).all()
        for alarm in bells:
            descriptor = ReminderNotification(name="owner_alarm_notification")
            ServerPolicyEngine().authorize(
                descriptor,
                ToolCall(descriptor.name, {}),
                PermissionContext(
                    actor="owner_alarm",
                    scopes=frozenset({"notifications.write"}),
                    policy_id=f"alarm:{alarm.id}",
                ),
            )
            claim = await db.scalar(
                update(OwnerAlarm)
                .where(OwnerAlarm.id == alarm.id, OwnerAlarm.notified.is_(False), OwnerAlarm.cancel_key.is_(None))
                .values(notified=True, version=OwnerAlarm.version + 1)
                .returning(OwnerAlarm.id)
            )
            if claim:
                db.add(
                    Notification(
                        owner_id=alarm.owner_id,
                        kind=f"owner.{alarm.kind}",
                        title=alarm.title,
                        data_json={"alarm_id": alarm.id, "notify_at": utc(alarm.notify_at).isoformat()},
                        dedup_key=f"owner-alarm:{alarm.id}",
                    )
                )
        await db.commit()
        ids = (
            await db.scalars(
                select(OwnerAlarm.id)
                .where(OwnerAlarm.telegram_at <= instant, OwnerAlarm.notified.is_(True))
                .order_by(OwnerAlarm.telegram_at, OwnerAlarm.id)
                .limit(200)
            )
        ).all()
        for alarm_id in ids:
            alarm = await db.get(OwnerAlarm, alarm_id)
            assert alarm is not None
            item = (
                await db.get(TelegramIntegration, alarm.integration_id, populate_existing=True)
                if alarm.integration_id
                else None
            )
            deferred = quiet_delivery_at(item, instant) if item and bound(item, alarm) else instant
            claim = await db.scalar(
                update(OwnerAlarm)
                .where(OwnerAlarm.id == alarm.id, OwnerAlarm.telegram_at <= instant)
                .values(version=OwnerAlarm.version + 1, telegram_at=deferred if deferred > instant else None)
                .returning(OwnerAlarm.id)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            if not claim or deferred > instant or not item:
                continue
            await db.refresh(item)
            if not bound(item, alarm) or not item.encrypted_token or alarm.recipient_id is None:
                continue
            try:
                _authorize(item, "telegram.notify_owner", external=True)
                async with TelegramClient(decrypt_secret(item.encrypted_token)) as client:
                    await client.send_message(alarm.recipient_id, alarm.title)
            except TelegramError as error:
                if retry := error.retry_send_at(utc(at or datetime.now(UTC))):
                    await db.execute(update(OwnerAlarm).where(
                        OwnerAlarm.id == alarm_id, OwnerAlarm.telegram_at.is_(None), OwnerAlarm.cancel_key.is_(None),
                    ).values(telegram_at=retry, version=OwnerAlarm.version + 1))
                    await db.commit()
            except Exception:  # noqa: BLE001 - Telegram has no idempotency key. Preserve the in-app notification.
                logger.info("Telegram alarm delivery unavailable")


async def alarm_loop() -> None:
    while True:
        try:
            await deliver_alarms()
        except Exception as exc:  # noqa: BLE001 - keep the scheduler alive after a failed tick
            logger.warning("Alarm delivery failed: %s", type(exc).__name__)
        await asyncio.sleep(5)
