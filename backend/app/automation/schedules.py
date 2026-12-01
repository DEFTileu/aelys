"""Materialize due wall-clock occurrences in the existing durable event outbox."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.models import AutomationExecution, AutomationOutbox, AutomationRule
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

KINDS = ("schedule.once", "schedule.daily")


def _schedule(
    kind: str, conditions: dict[str, Any]
) -> datetime | tuple[time, ZoneInfo]:
    try:
        if kind == "schedule.once" and set(conditions) in ({"at"}, {"at", "timezone"}):
            if "timezone" in conditions:
                ZoneInfo(conditions["timezone"])
            instant = datetime.fromisoformat(conditions["at"])
            if instant.tzinfo is not None:
                return instant.astimezone(UTC)
        if kind == "schedule.daily" and set(conditions) == {"time", "timezone"}:
            clock = conditions["time"]
            if re.fullmatch(r"[0-9]{2}:[0-9]{2}", clock):
                return time(int(clock[:2]), int(clock[3:])), ZoneInfo(
                    conditions["timezone"]
                )
    except (TypeError, ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        pass
    raise ValueError(
        "Expected an offset-aware 'at' or daily 'time' (HH:MM) and IANA 'timezone'"
    )


def validate_conditions(kind: str, conditions: dict[str, Any]) -> None:
    if kind in KINDS:
        _schedule(kind, conditions)


def _utc(value: datetime) -> datetime:
    # SQLite returns naive UTC even for DateTime(timezone=True).
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _latest_due(rule: AutomationRule, instant: datetime) -> datetime | None:
    spec = _schedule(rule.trigger_kind, rule.conditions_json)
    if isinstance(spec, datetime):
        if rule.version > 1 and spec < _utc(rule.updated_at):
            return None
        return spec if spec <= instant else None

    clock, zone = spec
    day = instant.astimezone(zone).date()
    # fold=0 gives the earlier instant on overlap, or advances by the gap on a jump.
    due = datetime.combine(day, clock, zone).astimezone(UTC)
    if due > instant:
        due = datetime.combine(day - timedelta(days=1), clock, zone).astimezone(UTC)
    return due if due >= _utc(rule.updated_at) and due <= instant else None


def _event_id(rule: AutomationRule, due: datetime) -> str:
    return f"{rule.id}:{due.isoformat()}"


def matches(
    rule: AutomationRule, event_id: str, payload: dict[str, Any], instant: datetime
) -> bool:
    """Recheck the queued occurrence against the current rule and server clock."""
    if not isinstance(payload.get("scheduled_at"), str):
        return False
    try:
        due = datetime.fromisoformat(payload["scheduled_at"])
        if due.tzinfo is None:
            return False
        due = due.astimezone(UTC)
        return (
            due <= instant
            and payload
            == {
                "rule_id": rule.id,
                "version": rule.version,
                "scheduled_at": due.isoformat(),
            }
            and _latest_due(rule, due) == due
            and event_id == _event_id(rule, due)
        )
    except (ValueError, OverflowError):
        return False


async def enqueue_due(db: AsyncSession, instant: datetime) -> None:
    """Stage the latest missed occurrence per active rule. Caller commits the batch."""
    rules = (
        await db.scalars(
            select(AutomationRule)
            .where(
                AutomationRule.enabled.is_(True),
                AutomationRule.deleted_at.is_(None),
                AutomationRule.trigger_kind.in_(KINDS),
            )
            .order_by(AutomationRule.id)
        )
    ).all()
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    for rule in rules:
        try:
            due = _latest_due(rule, instant)
        except ValueError:
            continue  # Legacy arbitrary trigger conditions can predate schedule validation.
        if due is None:
            continue
        event_id = _event_id(rule, due)
        receipt = await db.scalar(
            select(AutomationExecution.id).where(
                AutomationExecution.rule_id == rule.id,
                AutomationExecution.event_id == event_id,
            )
        )
        if receipt is None:
            await db.execute(
                insert(AutomationOutbox)
                .values(
                    owner_id=rule.owner_id,
                    kind=rule.trigger_kind,
                    event_id=event_id,
                    payload={
                        "rule_id": rule.id,
                        "version": rule.version,
                        "scheduled_at": due.isoformat(),
                    },
                    available_at=instant,
                    created_at=instant,
                )
                .on_conflict_do_nothing(index_elements=["owner_id", "kind", "event_id"])
            )
