"""Owner-only time arguments. Store resolved instants in app approval cards."""

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from app.core.models import OwnerAlarm
from app.domains.recurrence import utc
from app.integrations.telegram_models import TelegramIntegration, TelegramPersonalJob
from app.sync.change_log import lock_owner
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .owner_time import Countdown, Schedule, resolve_schedule
from .tools import ToolDescriptor, ToolRegistry, write_identity


class AlarmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schedule: Schedule
    title: str | None = Field(default=None, min_length=1, max_length=300)


class ScheduledAlarm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["timer", "alarm"]
    title: str = Field(min_length=1, max_length=300)
    notify_at: AwareDatetime
    timezone: str = Field(max_length=64)


def register_alarm(
    registry: ToolRegistry,
    db: AsyncSession,
    owner_id: str,
    turn_id: str,
    *,
    at: datetime,
    timezone: str,
    approval: bool,
    telegram_job: TelegramPersonalJob | None,
) -> None:
    def validate(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        if approval:
            return ScheduledAlarm.model_validate(arguments).model_dump(mode="json")
        args = AlarmInput.model_validate(arguments)
        timer = isinstance(args.schedule, Countdown)
        scheduled = resolve_schedule(args.schedule, at, timezone, alarm=True)
        return ScheduledAlarm(
            kind="timer" if timer else "alarm",
            title=args.title or ("Таймер" if timer else "Будильник"),
            notify_at=scheduled,
            timezone=timezone,
        ).model_dump(mode="json")

    async def create(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        args = ScheduledAlarm.model_validate(arguments)
        await lock_owner(db, owner_id)
        alarm_id = write_identity(owner_id, turn_id, "alarm")
        alarm = await db.get(OwnerAlarm, alarm_id)
        if alarm is None:
            item = await db.scalar(
                select(TelegramIntegration).where(
                    TelegramIntegration.owner_id == owner_id,
                    TelegramIntegration.enabled.is_(True),
                    TelegramIntegration.deleted_at.is_(None),
                    TelegramIntegration.encrypted_token.is_not(None),
                    TelegramIntegration.owner_telegram_id.is_not(None),
                )
            )
            if telegram_job and (not item or not telegram_job.bound_to(item)):
                raise ValueError("Owner Telegram binding changed")
            alarm = OwnerAlarm(
                id=alarm_id,
                owner_id=owner_id,
                kind=args.kind,
                title=args.title,
                notify_at=args.notify_at,
                telegram_at=args.notify_at if item else None,
                integration_id=item.id if item else None,
                recipient_id=item.owner_telegram_id if item else None,
                bot_id=item.bot_id if item else None,
            )
            db.add(alarm)
            await db.flush()
        return {
            "kind": alarm.kind,
            "id": alarm.id,
            "title": alarm.title,
            "notify_at": utc(alarm.notify_at).isoformat(),
            "notification_channels": ["in_app", "telegram"] if alarm.recipient_id else ["in_app"],
        }

    schema = ScheduledAlarm if approval else AlarmInput
    registry.register(
        ToolDescriptor(
            "create_alarm",
            "Schedule a standalone Aelys notification after a countdown or at a local time. "
            "Private Telegram delivery follows quiet hours.",
            "reminders.write",
            validate,
            create,
            input_schema=schema.model_json_schema(),
        )
    )
