"""Inspect and cancel standalone alarms only on an explicit owner turn."""

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.core.models import AIConversation, OwnerAlarm
from app.domains.recurrence import utc
from app.integrations.telegram_models import TelegramIntegration, TelegramPersonalJob
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .policy import ServerPolicyEngine
from .tools import ToolDescriptor, ToolRegistry

_ALARMS = r"(?:будильник(?:и|ов|а)?|таймер(?:ы|ов|а)?|alarms?|timers?)"
_MODIFIER = (
    r"(?:у меня|мне|мои|моих|все|всех|ещ[её]|сейчас|активны[ех]?|ожидающи[ех]|"
    r"стоят|есть|установлены|запланированы|на очереди|the|my|me|are|all|active|pending|scheduled)"
)
_LIST = re.compile(
    rf"(?:(?:пожалуйста|please)[, ]+)?(?:какие|покажи|перечисли|список|есть ли|list|show|what)"
    rf"(?: {_MODIFIER})* (?P<kinds>{_ALARMS}(?: (?:и|или|and|or) {_ALARMS})*)"
    rf"(?: {_MODIFIER})*(?: (?:на )?(?P<day>сегодня|завтра|today|tomorrow))?[.!?]?",
    re.IGNORECASE,
)
_CANCEL = re.compile(
    r"(?:(?:пожалуйста|please)[, ]+)?(?:отмени|выключи|сними|cancel) "
    r"(?:(?:мой|единственный|the|my) )?(таймер|будильник|timer|alarm)"
    r"(?:\s+([^\n]{1,300})|[.!?])?",
    re.IGNORECASE,
)
_CLOCK = re.compile(
    r"(?:(?:на )?(?P<day>сегодня|завтра|today|tomorrow) )?(?:(?:на|в|at) )?"
    r"(?P<hour>[01]?[0-9]|2[0-3]):(?P<minute>[0-5][0-9])[.!?]?", re.IGNORECASE,
)


def _local_date(day: str, at: datetime, zone: ZoneInfo) -> date:
    today = utc(at).astimezone(zone).date()
    return today + timedelta(days=1) if day.casefold() in {"завтра", "tomorrow"} else today


def _on_local_day(day: date, zone: ZoneInfo) -> ColumnElement[bool]:
    start = datetime.combine(day, time.min, zone)
    end = datetime.combine(day + timedelta(days=1), time.min, zone)
    return and_(OwnerAlarm.notify_at >= utc(start), OwnerAlarm.notify_at < utc(end))


class NoArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AlarmTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    version: int
    title: str
    kind: str
    timezone: str
    notify_at: str
    state: str
    telegram_at: str | None


class AlarmList(NoArguments):
    limit: int = Field(default=10, ge=1, le=25)
    after_id: str | None = Field(default=None, min_length=1, max_length=36)


def pending(at: datetime) -> ColumnElement[bool]:
    return and_(
        OwnerAlarm.cancel_key.is_(None),
        or_(
            and_(OwnerAlarm.notified.is_(False), OwnerAlarm.notify_at > at),
            and_(OwnerAlarm.notified.is_(True), OwnerAlarm.telegram_at.is_not(None)),
        ),
    )


def describe(alarm: OwnerAlarm, timezone: str) -> dict[str, Any]:
    zone = ZoneInfo(timezone)
    return AlarmTarget(
        id=alarm.id,
        version=alarm.version,
        title=alarm.title,
        kind=alarm.kind,
        notify_at=utc(alarm.notify_at).astimezone(zone).isoformat(),
        timezone=timezone,
        telegram_at=utc(alarm.telegram_at).astimezone(zone).isoformat()
        if alarm.telegram_at
        else None,
        state="telegram_pending" if alarm.notified else "scheduled",
    ).model_dump()


async def _requested_alarm(db: AsyncSession, owner_id: str, command: re.Match[str],
                           timezone: str, at: datetime) -> dict[str, Any] | None:
    kind, selector = command.groups()
    query = select(OwnerAlarm).where(
        OwnerAlarm.owner_id == owner_id,
        OwnerAlarm.kind == ("timer" if kind.casefold() in {"таймер", "timer"} else "alarm"),
        pending(datetime.now(UTC)),
    ).execution_options(populate_existing=True)
    zone = ZoneInfo(timezone)
    wall = None
    if selector:
        selector = selector.strip()
        if (selector[:1], selector[-1:]) in {("«", "»"), ('"', '"'), ("“", "”")}:
            selector = selector[1:-1]
            if not selector.strip():
                return None
        elif clock := _CLOCK.fullmatch(selector):
            wall = (int(clock["hour"]), int(clock["minute"]))
            if day := clock["day"]:
                query = query.where(_on_local_day(_local_date(day, at, zone), zone))
        if wall is None:
            query = query.where(or_(OwnerAlarm.id == selector, OwnerAlarm.title == selector))
    if wall is None:
        matches = list(await db.scalars(query.limit(2)))
    else:
        matches = []
        rows = await db.stream_scalars(query.execution_options(yield_per=64))
        try:
            async for row in rows:
                local = utc(row.notify_at).astimezone(zone)
                if (local.hour, local.minute) == wall:
                    matches.append(row)
                    if len(matches) == 2:
                        break
        finally:
            await rows.close()
    return describe(matches[0], timezone) if len(matches) == 1 else None


def pending_target(owner_id: str, target: Mapping[str, Any]) -> ColumnElement[bool]:
    return and_(OwnerAlarm.owner_id == owner_id, OwnerAlarm.id == target["id"],
                OwnerAlarm.version == target["version"], pending(datetime.now(UTC)))


async def target_is_current(db: AsyncSession, owner_id: str, target: Mapping[str, Any]) -> bool:
    return await db.scalar(select(OwnerAlarm.id).where(pending_target(owner_id, target))) is not None


async def has_alarm_grant(db: AsyncSession, owner_id: str, conversation_id: str) -> bool:
    conversation = await db.get(AIConversation, conversation_id, populate_existing=True, with_for_update=True)
    return bool(
        conversation
        and conversation.owner_id == owner_id
        and not conversation.deleted_at
        and "tasks.read" in (conversation.tool_scope_json or {}).get("scopes", ())
    )


async def management_registry(
    db: AsyncSession,
    owner_id: str,
    *,
    prompt: str = "",
    timezone: str = "UTC",
    at: datetime | None = None,
    job: TelegramPersonalJob | None = None,
    approved_action: str | None = None,
) -> ToolRegistry | None:
    text = prompt.strip()
    listing_request = _LIST.fullmatch(text)
    match = _CANCEL.fullmatch(text)
    if not listing_request and not approved_action and not match:
        return None
    registry = ToolRegistry(ServerPolicyEngine())
    received_at = at or datetime.now(UTC)
    if listing_request:
        words = listing_request["kinds"].casefold()
        kinds = []
        if "будильник" in words or "alarm" in words:
            kinds.append("alarm")
        if "таймер" in words or "timer" in words:
            kinds.append("timer")
        query = select(OwnerAlarm).where(OwnerAlarm.owner_id == owner_id, OwnerAlarm.kind.in_(kinds))
        if day := listing_request["day"]:
            zone = ZoneInfo(timezone)
            query = query.where(_on_local_day(_local_date(day, received_at, zone), zone))

        async def listing(args: Mapping[str, Any]) -> Mapping[str, Any]:
            limit = args["limit"]
            page = query.where(pending(datetime.now(UTC)))
            if after_id := args["after_id"]:
                previous = await db.scalar(query.where(OwnerAlarm.id == after_id))
                if previous is None:
                    raise ValueError("Unknown alarm cursor. Request the first page again.")
                page = page.where(or_(
                    OwnerAlarm.notify_at > previous.notify_at,
                    and_(OwnerAlarm.notify_at == previous.notify_at, OwnerAlarm.id > previous.id),
                ))
            rows = (
                await db.scalars(
                    page.order_by(OwnerAlarm.notify_at, OwnerAlarm.id).limit(limit + 1)
                )
            ).all()
            return {
                "items": [describe(row, timezone) for row in rows[:limit]],
                "has_more": len(rows) > limit,
                "next_after_id": rows[limit - 1].id if len(rows) > limit else None,
            }

        registry.register(
            ToolDescriptor(
                "list_alarms",
                "List pending alarms or timers requested by the owner. "
                "To continue, pass next_after_id as after_id. "
                "telegram_pending means the in-app bell already fired.",
                "tasks.read",
                lambda args: AlarmList.model_validate(args).model_dump(),
                listing,
                input_schema=AlarmList.model_json_schema(),
            )
        )
        return registry

    # Resolve the owner's wording before inference. A later alarm can have the same name and time.
    target = await _requested_alarm(db, owner_id, match, timezone, received_at) if match else None
    if job and target is None:
        prior = await db.scalar(select(OwnerAlarm).where(OwnerAlarm.owner_id == owner_id, OwnerAlarm.cancel_key == job.id))
        if prior:
            target = describe(prior, timezone)

    def validate(args: Mapping[str, Any]) -> Mapping[str, Any]:
        if approved_action:
            return AlarmTarget.model_validate(args).model_dump()
        NoArguments.model_validate(args)
        if target is None:
            raise ValueError("No unique pending alarm. Ask the owner for the exact title or ID.")
        return target

    async def cancel(args: Mapping[str, Any]) -> Mapping[str, Any]:
        if job:
            connection = await db.get(
                TelegramIntegration,
                job.integration_id,
                populate_existing=True,
                with_for_update=True,
            )
            if not connection or not job.bound_to(connection):
                raise ValueError("Owner binding changed")
            if not job.conversation_id or not await has_alarm_grant(db, owner_id, job.conversation_id):
                raise ValueError("Conversation source changed")
            key = job.id
        elif approved_action:
            key = approved_action
        else:
            raise ValueError("Owner approval required")
        prior = await db.scalar(
            select(OwnerAlarm).where(OwnerAlarm.owner_id == owner_id, OwnerAlarm.cancel_key == key)
        )
        if prior:
            return {
                "id": prior.id,
                "state": "telegram_cancelled" if prior.notified else "cancelled",
            }
        row = (
            await db.execute(
                update(OwnerAlarm)
                .where(pending_target(owner_id, args))
                .values(cancel_key=key, telegram_at=None, version=OwnerAlarm.version + 1)
                .returning(OwnerAlarm.id, OwnerAlarm.notified)
            )
        ).one_or_none()
        if row is None:
            raise ValueError("Alarm expired, changed, or already delivered")
        return {
            "id": row.id,
            "state": "telegram_cancelled" if row.notified else "cancelled",
        }

    schema = AlarmTarget if approved_action else NoArguments
    registry.register(
        ToolDescriptor(
            "cancel_alarm",
            "Cancel exactly the pending alarm named in this owner message. "
            "If selection fails ask for an exact title or ID.",
            "reminders.write",
            validate,
            cancel,
            input_schema=schema.model_json_schema(),
        )
    )
    return registry
