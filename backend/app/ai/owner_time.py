"""Resolve owner-relative time at the original message, before approval or delivery."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from app.domains.recurrence import utc
from pydantic import BaseModel, ConfigDict, Field, StrictInt


class Countdown(BaseModel):
    model_config = ConfigDict(extra="forbid")
    in_minutes: StrictInt = Field(ge=1, le=525600)


class WallTime(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: Literal["today", "tomorrow"] | Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    local_time: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


Schedule = Countdown | WallTime


def resolve_schedule(schedule: Schedule, at: datetime, timezone: str, *, alarm: bool = False) -> datetime:
    instant = utc(at)
    if isinstance(schedule, Countdown):
        return instant + timedelta(minutes=schedule.in_minutes)
    if alarm and not schedule.local_time:
        raise ValueError("An alarm requires a local time")
    zone = ZoneInfo(timezone)
    today = instant.astimezone(zone).date()
    if schedule.day in ("today", "tomorrow"):
        day = today + timedelta(days=int(schedule.day == "tomorrow"))
    else:
        day = date.fromisoformat(schedule.day)
    if (day - today).days > 365:
        raise ValueError("Schedules may be at most one year ahead")
    wall = datetime.combine(day, time.fromisoformat(schedule.local_time or "23:59"))
    candidates = sorted({utc(wall.replace(tzinfo=zone, fold=fold)) for fold in (0, 1)})
    for candidate in candidates:
        if candidate > instant and candidate.astimezone(zone).replace(tzinfo=None) == wall:
            return candidate
    raise ValueError("Requested local time is past or does not exist in the owner's timezone")


_ALARM_REQUEST = re.compile(
    r"^\s*(?:(?:пожалуйста|please)[, ]+)?(?:"
    r"(?:(?:(?:поставь|заведи|установи|запусти|создай|включи)|можешь\s+(?:поставить|завести|установить))\s+(?:мне\s+)?)?(?:таймер|будильник)"
    r"|разбуди\s+меня|wake\s+me\s+up"
    r"|напомни\s+мне(?=.{0,240}\b(?:через\b|завтра\b|сегодня\b|в\s+\d))"
    r"|remind\s+me(?=.{0,240}\b(?:in\s+\d|tomorrow\b|today\b|at\s+\d))"
    r"|(?:(?:(?:can|could) you )?(?:set|start|create)\s+(?:(?:an?|the)\s+)?)?(?:timer|alarm))\b",
    re.IGNORECASE,
)


def alarm_request(text: str) -> bool:
    return bool(_ALARM_REQUEST.match(text))
