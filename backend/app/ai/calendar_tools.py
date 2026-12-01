"""Owner calendar reads use the same bounded recurrence projection."""
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from app.core.models import CalendarEvent
from app.domains.google_calendar_projection import project_google_calendar_events
from app.domains.recurrence import utc
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .tools import ToolDescriptor, ToolRegistry

MAX_CALENDAR_RECORDS = 10_000
MAX_CALENDAR_SERIES = 200


class CalendarWindow(BaseModel):
    model_config = ConfigDict(extra='forbid')
    starts_at: AwareDatetime = Field(description='Inclusive start, ISO timestamp with offset')
    ends_at: AwareDatetime = Field(description='Exclusive end, ISO timestamp with offset')

    @model_validator(mode='after')
    def bounded_range(self):
        span = utc(self.ends_at) - utc(self.starts_at)
        if not timedelta(0) < span <= timedelta(days=31):
            raise ValueError('Calendar range must be positive and at most 31 days')
        return self


class FreeTimeArgs(CalendarWindow):
    duration_minutes: StrictInt = Field(ge=1, le=31 * 24 * 60)
    limit: StrictInt = Field(default=5, ge=1, le=20)

    @field_validator('starts_at', 'ends_at', mode='before')
    @classmethod
    def require_timestamp(cls, value: object) -> object:
        if isinstance(value, datetime) or (isinstance(value, str) and 'T' in value):
            return value
        raise ValueError('Use an ISO timestamp with an explicit offset')


async def owner_occurrences(
    db: AsyncSession, owner_id: str, window: CalendarWindow,
) -> list[tuple[CalendarEvent, datetime, datetime]]:
    # Deleted exception placeholders are needed to suppress cancelled occurrences.
    rows = list(await db.scalars(select(CalendarEvent).where(CalendarEvent.owner_id == owner_id)
                                 .limit(MAX_CALENDAR_RECORDS + 1)))
    if len(rows) > MAX_CALENDAR_RECORDS:
        raise ValueError('CALENDAR_RANGE_LIMIT: Calendar exceeds record limit')
    instances = project_google_calendar_events(rows, window.starts_at, window.ends_at)
    if len({item.id for item, _, _ in instances}) > MAX_CALENDAR_SERIES:
        raise ValueError('CALENDAR_RANGE_LIMIT: Narrow the calendar range')
    return instances


def register_free_time(registry: ToolRegistry, db: AsyncSession, owner_id: str) -> None:
    def validate(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        return FreeTimeArgs.model_validate(arguments).model_dump(mode='json')

    async def find_free_time(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        args = FreeTimeArgs.model_validate(arguments)
        cursor, upper = utc(args.starts_at), utc(args.ends_at)
        minimum = timedelta(minutes=args.duration_minutes)
        gaps = []
        for event, start, end in await owner_occurrences(db, owner_id, args):
            imported = (event.external_source or '').startswith('google_calendar:')
            if imported and event.external_metadata.get('transparency') == 'transparent':
                continue
            if start - cursor >= minimum:
                gaps.append({'starts_at': cursor.isoformat(), 'ends_at': start.isoformat()})
            cursor = max(cursor, end)
        if upper - cursor >= minimum:
            gaps.append({'starts_at': cursor.isoformat(), 'ends_at': upper.isoformat()})
        return {'intervals': gaps[:args.limit], 'timezone': 'UTC', 'truncated': len(gaps) > args.limit}

    registry.register(ToolDescriptor('find_free_time',
        'Find free calendar intervals that fit the requested duration. Resolve the window using the trusted '
        'owner clock and timezone. Returned UTC intervals are maximal gaps, earliest first; suggest a slot '
        'of the requested length within a gap in owner local time.',
        'calendar.read', validate, find_free_time, input_schema=FreeTimeArgs.model_json_schema()))
