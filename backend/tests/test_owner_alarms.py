"""Verified private owner input through the durable queue, including restart and rebind."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.ai import api as ai_api
from app.ai.owner_time import WallTime, resolve_schedule
from app.core.models import Notification, OwnerAlarm, Task
from app.domains.owner_alarms import deliver_alarms
from app.domains.recurrence import utc
from app.integrations import telegram_personal_dialogue as dialogue
from app.integrations import telegram_service as service
from app.integrations.telegram_models import TelegramIntegration, TelegramPersonalJob
from app.integrations.telegram_transport import TelegramError
from sqlalchemy import select
from test_telegram_business import OWNER
from test_telegram_personal import bound, ordinary
from test_telegram_personal_dialogue import Service, provider

pytest_plugins = ("test_telegram_business",)
AT = (datetime.now(UTC) - timedelta(days=2)).replace(hour=17, minute=6, second=43, microsecond=0)


@pytest.mark.parametrize("rebind,quiet,prompt", [
    (False, False, "Поставь таймер на 10 минут"),
    (True, False, "Разбуди меня через 10 минут"),
    (False, True, "Напомни мне про чай через 10 минут"),
])
async def test_timer_due_once_in_bell_and_bound_owner_chat(setup, monkeypatch, rebind, quiet, prompt):
    client, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    model = Service()
    model.requests = []
    model.response = SimpleNamespace(
        text="",
        tool_calls=(
            {
                "name": "create_alarm",
                "id": "c1",
                "input": {"schedule": {"in_minutes": 10}, "title": "Чай готов"},
            },
        ),
    )
    monkeypatch.setattr(ai_api, "_service", lambda *a, **kw: model)
    fake.updates = [ordinary(1, prompt)]
    fake.updates[0]["message"]["date"] = int(AT.timestamp())
    await service.poll_once(integration_id, timeout=0)
    async with sessions() as db:
        job = (await db.scalars(select(TelegramPersonalJob))).one()
        assert utc(job.owner_message_at) == AT
        assert utc(job.created_at) > AT
    await dialogue.personal_iteration(integration_id)
    await dialogue.wait_for_personal_turns()
    assert "create_alarm" in {t["name"] for t in model.requests[0][1]["tools"]}
    async with sessions() as db:
        alarm = (await db.scalars(select(OwnerAlarm))).one()
        assert utc(alarm.notify_at) == AT + timedelta(minutes=10)
        assert await db.scalar(select(Task.id)) is None
        item = await db.get(TelegramIntegration, integration_id)
        if rebind:
            item.owner_telegram_id = OWNER + 1
        if quiet:
            item.timezone, item.quiet_start, item.quiet_end = "UTC", "17:00", "18:00"
        await db.commit()
    due = AT + timedelta(minutes=10)
    await deliver_alarms(due - timedelta(microseconds=1))
    async with sessions() as db:
        assert not await db.scalar(select(Notification.id).where(Notification.kind == "owner.timer"))
    await deliver_alarms(due)
    if quiet:
        assert not [m for m in fake.sent if m[1] == "Чай готов"]
    await deliver_alarms(due + timedelta(hours=1))
    await deliver_alarms(due + timedelta(hours=2))
    reminders = [n for n in (await client.get("/api/v1/notifications")).json() if n["kind"] == "owner.timer"]
    assert [n["title"] for n in reminders] == ["Чай готов"]
    assert [m[0] for m in fake.sent if m[1] == "Чай готов"] == ([] if rebind else [OWNER])


def test_wall_time_skipped_and_repeated_minutes():
    with pytest.raises(ValueError, match="does not exist"):
        resolve_schedule(
            WallTime(day="tomorrow", local_time="02:30"),
            datetime(2026, 3, 7, 18, tzinfo=UTC),
            "America/New_York",
        )
    wall = WallTime(day="today", local_time="01:30")
    assert resolve_schedule(wall, datetime(2026, 11, 1, 5, 40, tzinfo=UTC), "America/New_York") == datetime(
        2026, 11, 1, 6, 30, tzinfo=UTC
    )


async def test_throttled_alarm_retries_at_telegram_deadline(setup):
    _, sessions, fake, integration_id = await bound(setup)
    async with sessions() as db:
        item = await db.get_one(TelegramIntegration, integration_id)
        db.add(OwnerAlarm(id="tea", owner_id=item.owner_id, kind="timer", title="Tea", notify_at=AT,
                          telegram_at=AT, recipient_id=OWNER, bot_id=item.bot_id, integration_id=item.id))
        await db.commit()
    fake.send_error = TelegramError(429, 60)
    await deliver_alarms(AT)
    assert [(chat_id, title) for chat_id, title, _ in fake.sent] == [(OWNER, "Tea")]
    async with sessions() as db:
        alarm = await db.get_one(OwnerAlarm, "tea")
        assert utc(alarm.telegram_at) == AT + timedelta(seconds=60)
    fake.send_error = None
    await deliver_alarms(AT + timedelta(seconds=59))
    assert len(fake.sent) == 1
    await deliver_alarms(AT + timedelta(seconds=60))
    await deliver_alarms(AT + timedelta(hours=1))
    assert [(chat_id, title) for chat_id, title, _ in fake.sent] == [(OWNER, "Tea")] * 2
    async with sessions() as db:
        assert list(await db.scalars(select(Notification.title).where(Notification.kind == "owner.timer"))) == ["Tea"]


async def test_private_task_relative_deadline(setup, monkeypatch):
    _, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    model = Service()
    model.response = SimpleNamespace(
        text="",
        tool_calls=(
            {"name": "create_task", "id": "c1", "input": {"title": "Звонок", "deadline": {"in_minutes": 20}}},
        ),
    )
    monkeypatch.setattr(ai_api, "_service", lambda *a, **kw: model)
    fake.updates = [ordinary(1, "Создай задачу Звонок через 20 минут")]
    fake.updates[0]["message"]["date"] = int(AT.timestamp())
    await service.poll_once(integration_id, timeout=0)
    await dialogue.personal_iteration(integration_id)
    await dialogue.wait_for_personal_turns()
    async with sessions() as db:
        task = (await db.scalars(select(Task))).one()
        assert utc(task.due_at) == AT + timedelta(minutes=20)


async def test_stable_alarm_call_replay_in_a_fresh_registry(setup):
    from app.ai.models import PermissionContext, ToolCall
    from app.ai.personal_tools import personal_tool_registry

    _, sessions, _, integration_id = await bound(setup)
    context = PermissionContext(actor="verified-owner", scopes=frozenset({"reminders.write"}))
    for run, tool_id in [("first", "one"), ("retry", "one"), ("retry", "two")]:
        async with sessions() as db:
            owner = (await db.get(TelegramIntegration, integration_id)).owner_id
            registry = personal_tool_registry(
                db, owner, run, source_message_id="the-owner-message", at=AT, allow_alarm=True
            )
            await registry.invoke(
                ToolCall("create_alarm", {"schedule": {"in_minutes": 10}}, tool_id), context
            )
            await db.commit()
    async with sessions() as db:
        assert len((await db.scalars(select(OwnerAlarm))).all()) == 2


@pytest.mark.parametrize("delay,quote,created", [
    (5, {}, True), (31, {}, False),
    (5, {"reply_to_message": {"message_id": 100, "text": "alarm tomorrow"}}, False),
    (5, {"entities": [{"type": "blockquote", "offset": 0, "length": 7}]}, False),
])
async def test_private_alarm_clarification_across_midnight(setup, monkeypatch, delay, quote, created):
    _, sessions, fake, integration_id = await bound(setup)
    edits = []

    async def edit(self, chat_id, message_id, content, **kwargs):
        edits.append(content)
        return {"message_id": message_id}

    monkeypatch.setattr(fake, "edit_message_text", edit, raising=False)
    await provider(sessions, integration_id)
    async with sessions() as db:
        item = await db.get(TelegramIntegration, integration_id)
        item.timezone = "UTC"
        await db.commit()
    start = (datetime.now(UTC) - timedelta(days=2)).replace(hour=23, minute=58, second=0, microsecond=0)
    model = Service()
    model.requests = []
    monkeypatch.setattr(ai_api, "_service", lambda *a, **kw: model)

    async def turn(index, text, at):
        update = ordinary(index, text)
        update["message"]["date"] = int(at.timestamp())
        if index == 2:
            update["message"].update(quote)
        fake.updates = [update]
        await service.poll_once(integration_id, timeout=0)
        await dialogue.personal_iteration(integration_id)
        await dialogue.wait_for_personal_turns()

    await turn(1, "Будильник завтра", start)
    assert any("На какое время" in content for content in edits)
    model.response = SimpleNamespace(text="", tool_calls=(
        {"name": "create_alarm", "id": "clock", "input": {"schedule": {"day": "tomorrow", "local_time": "08:15"}}},
    ))
    await turn(2, "в 07:30", start + timedelta(minutes=delay))
    assert ("create_alarm" in {t["name"] for t in model.requests[1][1]["tools"]}) == created
    async with sessions() as db:
        alarms = (await db.scalars(select(OwnerAlarm))).all()
        if created:
            assert [utc(a.notify_at) for a in alarms] == [(start + timedelta(days=1)).replace(hour=7, minute=30)]
        else:
            assert not alarms


@pytest.mark.parametrize("prompt,quoted,cancelled", [
    ("Отмени таймер", False, None),
    ("Отмени таймер Чай", False, "tea"),
    ("Отмени таймер tea", False, "tea"),
    ("Отмени все таймеры", False, None),
    ("Отмени таймер Чай", True, None),
])
async def test_private_owner_cancel_deferred_dm(setup, monkeypatch, prompt, quoted, cancelled):
    _, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    later = datetime.now(UTC) + timedelta(hours=1)
    async with sessions() as db:
        item = await db.get_one(TelegramIntegration, integration_id)
        for alarm_id, title in [("tea", "Чай"), ("cook", "Каша")]:
            db.add(OwnerAlarm(id=alarm_id, owner_id=item.owner_id, kind="timer", title=title,
                              notify_at=AT, notified=True, telegram_at=later, integration_id=item.id,
                              recipient_id=OWNER, bot_id=item.bot_id))
        await db.commit()
    model = Service()
    model.response = SimpleNamespace(text="", tool_calls=(
        {"name": "cancel_alarm", "id": "cancel", "input": {}},
        {"name": "cancel_alarm", "id": "replay", "input": {}},
    ))
    monkeypatch.setattr(ai_api, "_service", lambda *a, **kw: model)
    update = ordinary(1, prompt)
    if quoted:
        update["message"]["reply_to_message"] = {"message_id": 100, "text": "Отмени таймер"}
    fake.updates = [update]
    await service.poll_once(integration_id, timeout=0)
    await dialogue.personal_iteration(integration_id)
    await dialogue.wait_for_personal_turns()
    async with sessions() as db:
        assert list(await db.scalars(select(OwnerAlarm.id).where(OwnerAlarm.cancel_key.is_not(None)))) == (
            [cancelled] if cancelled else [])
    await deliver_alarms(later)
    assert {text for _, text, _ in fake.sent if text in {"Чай", "Каша"}} == (
        {"Каша"} if cancelled else {"Чай", "Каша"})


async def test_telegram_cancellation_stays_bound_while_model_waits(setup, monkeypatch):
    _, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    due = datetime.now(UTC) + timedelta(hours=1)
    async with sessions() as db:
        owner = (await db.get_one(TelegramIntegration, integration_id)).owner_id
        db.add(OwnerAlarm(id="first-tea", owner_id=owner, kind="timer", title="Чай", notify_at=due))
        await db.commit()

    model = Service()
    model.started, model.gate = asyncio.Event(), asyncio.Event()
    model.response = SimpleNamespace(text="", tool_calls=({"name": "cancel_alarm", "id": "cancel", "input": {}},))
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    fake.updates = [ordinary(1, "Отмени таймер Чай")]
    await service.poll_once(integration_id, timeout=0)
    await dialogue.personal_iteration(integration_id)
    try:
        await asyncio.wait_for(model.started.wait(), timeout=5)
        await deliver_alarms(due)
        async with sessions() as db:
            db.add(OwnerAlarm(id="second-tea", owner_id=owner, kind="timer", title="Чай",
                              notify_at=due + timedelta(hours=1)))
            await db.commit()
    finally:
        model.gate.set()
        await dialogue.wait_for_personal_turns()

    async with sessions() as db:
        assert (await db.get_one(OwnerAlarm, "first-tea")).notified
        assert (await db.get_one(OwnerAlarm, "second-tea")).cancel_key is None


async def test_private_bounded_list_is_not_context_for_next_quote(setup, monkeypatch):
    import json

    _, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    due = datetime.now(UTC) + timedelta(hours=1)
    async with sessions() as db:
        item = await db.get_one(TelegramIntegration, integration_id)
        for i in range(2):
            db.add(OwnerAlarm(id=f"timer-{i}", owner_id=item.owner_id, kind="timer",
                              title=f"PRIVATE-TIMER-{i}", notify_at=due))
        await db.commit()

    class Report(Service):
        async def complete(self, run_id, request, messages, **kwargs):
            if messages[-1].role == "tool":
                data = json.loads(messages[-1].content)
                if data["has_more"]:
                    assert [row["id"] for row in data["items"]] == ["timer-0"]
                    self.response = SimpleNamespace(text="", tool_calls=({
                        "name": "list_alarms", "id": "next",
                        "input": {"limit": 1, "after_id": data["next_after_id"]},
                    },))
                else:
                    assert data["next_after_id"] is None and [row["id"] for row in data["items"]] == ["timer-1"]
                    self.response = SimpleNamespace(text=data["items"][0]["title"], tool_calls=())
            return await super().complete(run_id, request, messages, **kwargs)

    edits = []

    async def edit(self, chat_id, message_id, content, **kwargs):
        edits.append((chat_id, content))
        return {"message_id": message_id}

    monkeypatch.setattr(fake, "edit_message_text", edit, raising=False)
    model = Report()
    model.requests = []
    model.response = SimpleNamespace(text="", tool_calls=({"name": "list_alarms", "id": "list", "input": {"limit": 1}},))
    monkeypatch.setattr(ai_api, "_service", lambda *a, **kw: model)
    fake.updates = [ordinary(1, "Какие у меня таймеры?")]
    await service.poll_once(integration_id, timeout=0)
    await dialogue.personal_iteration(integration_id)
    await dialogue.wait_for_personal_turns()
    assert any(chat == OWNER and "PRIVATE-TIMER-1" in text for chat, text in edits)
    model.requests.clear()
    model.response = SimpleNamespace(text="OK", tool_calls=())
    fake.updates = [ordinary(2, "Покажи таймеры", reply_to_message={"text": "Чужая цитата"})]
    await service.poll_once(integration_id, timeout=0)
    await dialogue.personal_iteration(integration_id)
    await dialogue.wait_for_personal_turns()
    messages, options = model.requests[0]
    assert "list_alarms" not in {tool["name"] for tool in options["tools"]}
    assert all("PRIVATE-TIMER" not in message.content for message in messages)
