"""Bounded local-calendar recurrence projection; never creates duplicate events."""
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from itertools import islice
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

MAX_ITERATIONS = 50_000
MAX_OCCURRENCES = 1_000


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def day_wall_time(instant: datetime, zone: ZoneInfo) -> datetime:
    """Recover date-only midnight when a clock change stored it as 01:00."""
    local = utc(instant).astimezone(zone)
    midnight = datetime.combine(local.date(), time.min, zone)
    return midnight if utc(midnight) == utc(instant) else local


def occurrence_instant(wall: datetime, zone: ZoneInfo, *, all_day: bool) -> datetime | None:
    instant = utc(wall)
    observed = instant.astimezone(zone)
    if observed.replace(tzinfo=None) == wall.replace(tzinfo=None):
        return instant
    # Where clocks advance at midnight, an all-day event still occupies that date.
    if all_day and wall.time() == time.min and observed.date() == wall.date():
        return instant
    return None


def parse_rule(value: str, starts_at: datetime, timezone_name: str, *, all_day: bool = False):
    zone = ZoneInfo(timezone_name)
    text = value.removeprefix('RRULE:').upper()
    if not text or len(text) > 500 or '\n' in text or '\r' in text:
        raise ValueError('Supply one RRULE of at most 500 characters')
    parts = text.split(';')
    fields = dict(part.split('=', 1) for part in parts)
    if len(fields) != len(parts) or fields.get('FREQ') not in {'DAILY', 'WEEKLY', 'MONTHLY', 'YEARLY'}:
        raise ValueError('Supported recurrence frequencies: DAILY, WEEKLY, MONTHLY, YEARLY')
    if any(key in fields for key in ('BYSECOND', 'BYMINUTE', 'BYHOUR')):
        raise ValueError('Sub-day recurrence selectors are not supported')
    if int(fields.get('INTERVAL', '1')) < 1 or int(fields.get('COUNT', '1')) < 1:
        raise ValueError('INTERVAL and COUNT must be positive')
    if 'COUNT' in fields and 'UNTIL' in fields:
        raise ValueError('Use COUNT or UNTIL, not both')
    start = day_wall_time(starts_at, zone) if all_day else utc(starts_at).astimezone(zone)
    return rrulestr(text, dtstart=start)


def recurrence_starts(starts_at: datetime, timezone_name: str, rule: str | None, *,
                      all_day: bool = False) -> Iterator[datetime]:
    if not rule:
        yield utc(starts_at)
        return
    zone = ZoneInfo(timezone_name)
    values = parse_rule(rule, starts_at, timezone_name, all_day=all_day)
    fields = dict(part.split('=', 1) for part in rule.removeprefix('RRULE:').upper().split(';'))
    count = int(fields['COUNT']) if 'COUNT' in fields else None
    if count:
        values = values.replace(count=None)
    valid_count = 0
    for index, value in enumerate(islice(values, MAX_ITERATIONS + 1)):
        if index >= MAX_ITERATIONS:
            raise ValueError('Recurrence scan limit exceeded; shorten the series')
        instant = occurrence_instant(value, zone, all_day=all_day)
        if instant is None:
            continue
        valid_count += 1
        if count and valid_count > count:
            return
        yield instant


def occurrences(starts_at: datetime, ends_at: datetime, timezone_name: str, rule: str | None,
                window_start: datetime, window_end: datetime, *, all_day: bool = False) -> list[tuple[datetime, datetime]]:
    """All-day repeats keep local date boundaries. Timed repeats keep elapsed duration."""
    start, end, lower, upper = map(utc, (starts_at, ends_at, window_start, window_end))
    duration = end - start
    wall_end = None
    days = timedelta()
    if all_day and rule:
        zone = ZoneInfo(timezone_name)
        wall_end = day_wall_time(end, zone)
        days = wall_end.date() - start.astimezone(zone).date()
    result: list[tuple[datetime, datetime]] = []
    for instant in recurrence_starts(start, timezone_name, rule, all_day=all_day):
        if instant >= upper:
            break
        if wall_end:
            last_date = instant.astimezone(wall_end.tzinfo).date() + days
            finish = utc(datetime.combine(last_date, wall_end.timetz()))
        else:
            finish = instant + duration
        if finish > lower:
            result.append((instant, finish))
            if len(result) > MAX_OCCURRENCES:
                raise ValueError('Occurrence limit exceeded; choose a smaller window')
    return result


def next_occurrence(starts_at: datetime, timezone_name: str, rule: str | None, after: datetime, *,
                    all_day: bool = False) -> datetime | None:
    starts = recurrence_starts(starts_at, timezone_name, rule, all_day=all_day)
    return next((value for value in starts if value > utc(after)), None)
