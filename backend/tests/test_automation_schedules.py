from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from app.automation import api, hooks, schedules
from app.core.models import (
    AutomationExecution,
    AutomationOutbox,
    AutomationRule,
    Notification,
)
from sqlalchemy import select
from test_automation_api import _owner, _rule

pytest_plugins = ("test_automation_api",)


async def add_rule(client, headers, kind, conditions, *, agent=False):
    rule = {**_rule(), "trigger_kind": kind, "conditions": conditions}
    if agent:
        rule.update(
            policy_ref="personal_agent",
            actions=[
                {
                    "kind": "run_personal_agent",
                    "args": {"instruction": "Review the agenda"},
                }
            ],
        )
    else:
        rule["actions"] = [
            {"kind": "create_notification", "args": {"title": "Scheduled"}}
        ]
    result = await client.post("/api/v1/automations", json=rule, headers=headers)
    assert result.status_code == 200, result.text
    return result.json()["id"]


def set_clock(monkeypatch, instant):
    monkeypatch.setattr(api, "now", lambda: instant)
    monkeypatch.setattr(hooks, "now", lambda: instant)


async def test_only_enqueued_rule_can_consume_shared_due_time(
    automation_client, monkeypatch
):
    client, factory = automation_client
    headers = await _owner(client)
    due = datetime(2030, 1, 1, tzinfo=UTC)
    conditions = {"at": due.isoformat()}
    target = await add_rule(client, headers, "schedule.once", conditions)
    set_clock(monkeypatch, due)
    async with factory() as db:
        await schedules.enqueue_due(db, due)
        await db.commit()
        row = (await db.scalars(select(AutomationOutbox))).one()
        event = {
            "event_kind": row.kind,
            "event_id": row.event_id,
            "payload": row.payload,
        }
    await add_rule(client, headers, "schedule.once", conditions)
    # An alternate offset for the same instant must not mint another receipt.
    async with factory() as db:
        alternate = "2029-12-31T19:00:00-05:00"
        db.add(
            AutomationOutbox(
                owner_id=row.owner_id,
                kind=row.kind,
                available_at=due,
                event_id=f"{target}:{alternate}",
                payload={**row.payload, "scheduled_at": alternate},
            )
        )
        await db.commit()
    response = await client.post(
        "/api/v1/automations/dispatch", headers=headers, json=event
    )
    assert response.json()["results"] == []
    await hooks.deliver_pending()
    async with factory() as db:
        assert (await db.scalars(select(AutomationExecution.rule_id))).all() == [target]


async def test_one_shot_recovers_after_restart_and_concurrent_ticks(
    automation_client, monkeypatch
):
    client, factory = automation_client
    headers = await _owner(client)
    due = datetime(2030, 1, 1, tzinfo=UTC)
    target = await add_rule(
        client, headers, "schedule.once", {"at": due.isoformat()}, agent=True
    )
    await add_rule(
        client,
        headers,
        "schedule.once",
        {"at": (due + timedelta(days=10)).isoformat()},
        agent=True,
    )
    calls = []

    async def run(db, rule, execution, action, context, title):
        calls.append((rule.id, action.args.instruction, context.actor))

    monkeypatch.setattr(api.agent, "run_agent", run)
    set_clock(monkeypatch, due - timedelta(seconds=1))
    await hooks.automation_tick()
    async with factory() as db:
        await schedules.enqueue_due(db, due)
        await db.commit()  # Process stops with the wakeup still in its outbox.
        row = (await db.scalars(select(AutomationOutbox))).one()
        forged = {
            "event_kind": row.kind,
            "event_id": row.event_id,
            "payload": row.payload,
        }
    response = await client.post(
        "/api/v1/automations/dispatch", headers=headers, json=forged
    )
    assert response.json()["results"] == []
    assert not calls

    set_clock(monkeypatch, due + timedelta(days=3))
    await asyncio.gather(hooks.automation_tick(), hooks.automation_tick())
    await hooks.automation_tick()
    assert calls == [(target, "Review the agenda", f"automation:{target}")]
    async with factory() as db:
        assert (await db.scalars(select(AutomationExecution.run_status))).all() == [
            "completed"
        ]
        assert not (await db.scalars(select(AutomationOutbox))).all()


@pytest.mark.parametrize(
    ("clock", "days"),
    [
        ("02:30", ("2030-03-09T07:30", "2030-03-10T07:30", "2030-03-11T06:30")),
        ("01:30", ("2030-11-02T05:30", "2030-11-03T05:30", "2030-11-04T06:30")),
    ],
)
async def test_daily_clock_and_missed_ticks(
    automation_client, monkeypatch, clock, days
):
    client, factory = automation_client
    headers = await _owner(client)
    rule_id = await add_rule(
        client,
        headers,
        "schedule.daily",
        {"time": clock, "timezone": "America/New_York"},
    )
    async with factory() as db:
        rule = await db.get(AutomationRule, rule_id)
        rule.created_at = rule.updated_at = datetime(2030, 1, 1, tzinfo=UTC)
        await db.commit()
    ids = []
    for day in days:
        due = datetime.fromisoformat(day).replace(tzinfo=UTC)
        # Delayed tick, including the second 01:30 in the fall.
        set_clock(monkeypatch, due + timedelta(hours=1, minutes=5))
        await hooks.automation_tick()
        await hooks.automation_tick()
        ids.append(f"{rule_id}:{due.isoformat()}")
    async with factory() as db:
        assert (
            sorted((await db.scalars(select(AutomationExecution.event_id))).all())
            == ids
        )
        assert len((await db.scalars(select(Notification))).all()) == len(days)


@pytest.mark.parametrize(
    "patch", [{"enabled": False}, {"conditions": {"at": "2031-01-01T00:00Z"}}]
)
async def test_edit_before_dispatch(automation_client, monkeypatch, patch):
    client, factory = automation_client
    headers = await _owner(client)
    due = datetime(2030, 1, 1, tzinfo=UTC)
    rule_id = await add_rule(client, headers, "schedule.once", {"at": due.isoformat()})
    async with factory() as db:
        await schedules.enqueue_due(db, due)
        await db.commit()
    response = await client.patch(
        f"/api/v1/automations/{rule_id}", headers=headers, json=patch
    )
    assert response.status_code == 200
    set_clock(monkeypatch, due)
    await hooks.automation_tick()
    async with factory() as db:
        assert not (await db.scalars(select(AutomationExecution))).all()
        assert not (await db.scalars(select(Notification))).all()
        assert not (await db.scalars(select(AutomationOutbox))).all()


@pytest.mark.parametrize(
    ("kind", "conditions"),
    [
        ("schedule.once", {"at": "2030-01-01T08:00"}),
        ("schedule.daily", {"time": "24:00", "timezone": "UTC"}),
        ("schedule.daily", {"time": "8:00", "timezone": "UTC"}),
        ("schedule.daily", {"time": "08:00", "timezone": "missing/zone"}),
        ("schedule.daily", {"time": "08:00", "timezone": "UTC", "ignore": True}),
    ],
)
async def test_invalid_schedule_rejected_on_post_and_patch(
    automation_client, kind, conditions
):
    client, factory = automation_client
    headers = await _owner(client)
    rule = {**_rule(), "trigger_kind": kind, "conditions": conditions}
    assert (
        await client.post("/api/v1/automations", headers=headers, json=rule)
    ).status_code == 422
    rule_id = await add_rule(client, headers, "task.created", {})
    patch = {"trigger_kind": kind, "conditions": conditions}
    assert (
        await client.patch(
            f"/api/v1/automations/{rule_id}", headers=headers, json=patch
        )
    ).status_code == 422
    async with factory() as db:
        assert (await db.get(AutomationRule, rule_id)).trigger_kind == "task.created"
