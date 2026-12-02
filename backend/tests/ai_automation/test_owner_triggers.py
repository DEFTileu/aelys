"""Owner trigger registration through the app's actual proposal and approval routes."""
from datetime import UTC, datetime, timedelta

import pytest
from app.ai.owner_trigger_tools import TOOL, owner_trigger_request
from app.core.models import AIAction, AIMessage, AIRun, AutomationRule
from app.domains.recurrence import utc
from sqlalchemy import select
from test_ai_chat_design import chat, payloads, run, tool_use
from test_personal_agent_chat import conversation

AT = datetime(2030, 1, 5, 22, tzinfo=UTC)


async def test_owner_trigger_approval_and_repeated_call(tmp_path, monkeypatch):
    replies = [[tool_use(TOOL, "first")], [tool_use(TOOL, "retry")], [{"type": "text", "text": "Pending."}]]
    async with chat(tmp_path, monkeypatch, replies) as (client, _, factory):
        cid = await conversation(client, [])
        events = await run(client, cid, "Wake up in 5 minutes; read tasks.read: Review my tasks", "trigger")
        [proposal] = payloads(events, "ai.action.proposed")
        assert proposal["summary"] == "Review my tasks"
        async with factory() as db:
            assert await db.scalar(select(AutomationRule)) is None
        url = f"/api/v1/ai/actions/{proposal['action_id']}/approve"
        first = (await client.post(url)).json()
        assert first["status"] == "approved", first
        assert (await client.post(url)).json()["result"] == first["result"]
        async with factory() as db:
            [rule] = (await db.scalars(select(AutomationRule))).all()
            assert rule.enabled and rule.trigger_kind == "schedule.once" and rule.policy_ref == "personal_agent"
            due = datetime.fromisoformat(rule.conditions_json["at"])
            action = await db.get_one(AIAction, proposal["action_id"])
            origin = await db.get_one(AIRun, action.run_id)
            message = await db.get_one(AIMessage, origin.prompt_message_id)
            assert due == utc(message.created_at) + timedelta(minutes=5)
            assert rule.conditions_json["timezone"] == "UTC"
            assert action.arguments_json["trigger"] == {"kind": "schedule.once", **rule.conditions_json}
            assert rule.actions_json == [{"kind": "run_personal_agent", "args": {
                "instruction": "Review my tasks", "read_scopes": ["tasks.read"], "include_event_text": False, "delivery": "app"}}]


@pytest.mark.parametrize("header", [
    "Wake up in 0 minutes", "Wake up in 525601 minutes", "Daily at 24:00", "Once at 2030-01-05T01:00",
    "On Telegram message in *", "On Telegram mention in 0", "On Telegram message in 4503599627370496",
    "Daily at 09:30; read notes.write", "Daily at 09:30; include event text", "> Wake up in 5 minutes",
    'The document says "Wake up in 5 minutes', "Daily at 09:30; send money",
])
def test_invalid_or_untrusted_request(header):
    assert owner_trigger_request(header + ": act", "Asia/Almaty", at=AT) is None


@pytest.mark.parametrize(("header", "expected"), [
    ("Ежедневно в 08:12", {"kind": "schedule.daily", "time": "08:12", "timezone": "Asia/Almaty"}),
    ("Once at 2030-12-02T09:00:00+05:00", {"kind": "schedule.once", "at": "2030-12-02T09:00:00+05:00", "timezone": "Asia/Almaty"}),
    ("Завтра в 00:05", {"kind": "schedule.once", "at": "2030-01-06T19:05:00Z", "timezone": "Asia/Almaty"}),
    ("Когда меня упомянут в чате -123", {"kind": "telegram.mention", "chat_id": -123, "mention_target": "owner"}),
    ("Когда упомянут бота в чате -123", {"kind": "telegram.mention", "chat_id": -123, "mention_target": "bot"}),
    ("On Telegram mention in -123; include event text", {"kind": "telegram.mention", "chat_id": -123}),
])
def test_owner_specification(header, expected):
    seed = owner_trigger_request(header + ": Check status", "Asia/Almaty", at=AT)
    assert seed.trigger.model_dump(mode="json", exclude_none=True) == expected
    assert seed.include_event_text == ("event text" in header)
    assert seed.read_scopes == []


def test_conversational_delay_and_explicit_delivery():
    text = "Проснись через 5 минут и подготовь сводку, пришли мне в Telegram"
    seed = owner_trigger_request(text, "UTC", at=AT)
    assert seed.trigger.at == AT + timedelta(minutes=5) and seed.instruction == "подготовь сводку" and seed.delivery == "telegram"
    assert owner_trigger_request("Wake up in 2 minutes and check in", "UTC", at=AT).instruction == "check in"
    assert owner_trigger_request("Через 2 минуты; напиши мне сюда: Проверь", "UTC", at=AT) is None
    assert owner_trigger_request("Через 2 минуты; напиши мне сюда: Проверь", "UTC", at=AT, telegram=True).delivery == "telegram"


@pytest.mark.parametrize("patch", [
    {"trigger": {"kind": "delay", "minutes": True}},
    {"trigger": {"kind": "telegram.message", "chat_id": "-123"}},
    {"trigger": {"kind": "schedule.daily", "time": "23:17", "timezone": "../etc"}},
    {"read_scopes": ["finance.read"]}, {"read_scopes": ["notes.read", "notes.read"]},
    {"include_event_text": 1}, {"include_event_text": True}, {"instruction": " "},
    {"delivery": "telegram:-123"}, {"chat_id": -123},
])
def test_stored_action_is_revalidated(patch):
    from app.ai.owner_trigger_tools import OwnerTrigger
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        OwnerTrigger.model_validate({"trigger": {"kind": "delay", "minutes": 5}, "instruction": "Review", **patch})


@pytest.mark.parametrize('enrolled', [True, False])
async def test_delivery_snapshot_commits_with_rule(tmp_path, monkeypatch, enrolled):
    import sys
    from types import ModuleType
    from unittest.mock import AsyncMock

    module = ModuleType('app.integrations.telegram_agent_delivery')
    snapshot = AsyncMock(side_effect=None if enrolled else RuntimeError('owner enrollment required'))
    monkeypatch.setattr(module, 'configure_rule_delivery', snapshot, raising=False)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    replies = [[tool_use(TOOL, 'register')], [{'type': 'text', 'text': 'Pending'}]]
    async with chat(tmp_path, monkeypatch, replies) as (client, _, factory):
        cid = await conversation(client, [])
        events = await run(client, cid, 'Daily at 09:30; пришли мне в Telegram: Review status', 'delivery')
        [card] = payloads(events, 'ai.action.proposed')
        url = f"/api/v1/ai/actions/{card['action_id']}/approve"
        result = (await client.post(url)).json()
        assert result['status'] == ('approved' if enrolled else 'failed')
        assert (await client.post(url)).json()['result'] == result['result']
        snapshot.assert_awaited_once()
        async with factory() as db:
            rules = (await db.scalars(select(AutomationRule))).all()
            assert len(rules) == int(enrolled)
            if enrolled:
                assert rules[0].actions_json[0]['args']['delivery'] == 'telegram'


async def test_model_cannot_replace_owner_grants(tmp_path, monkeypatch):
    replies = [[tool_use(TOOL, 'extra', read_scopes=['notes.read'], delivery='telegram')],
               [{'type': 'text', 'text': 'No action.'}]]
    async with chat(tmp_path, monkeypatch, replies) as (client, _, factory):
        cid = await conversation(client, [])
        events = await run(client, cid, 'Daily at 09:30: Review status', 'extra-grant')
        assert payloads(events, 'ai.run.completed')
        assert not payloads(events, 'ai.action.proposed')
        async with factory() as db:
            assert await db.scalar(select(AutomationRule)) is None

@pytest.mark.parametrize(("text", "due"), [
    ("Пожалуйста, через час отправь мне в Телеграм список задач", AT + timedelta(hours=1)),
    ("Через час пришли мне в Telegram мои задачи", AT + timedelta(hours=1)),
    ("Через 2 часа пришли мне в Telegram список моих задач", AT + timedelta(hours=2)),
    ("Завтра в 9:05 пришли мне в Telegram мои задачи", datetime(2030, 1, 7, 4, 5, tzinfo=UTC)),
])
def test_relative_owner_time(text, due):
    seed = owner_trigger_request(text, "Asia/Almaty", at=AT)
    assert seed.trigger.at == due and seed.read_scopes == ["tasks.read"]


@pytest.mark.parametrize("text", [
    "Через 20 минут пришли мне в Telegram список моих задач?",
    "Не через 20 минут пришли мне в Telegram список моих задач",
    "Он сказал: Через 20 минут пришли мне в Telegram список моих задач",
    "«При новом сообщении в чате -100123 кратко перескажи его»",
    "Поставь таймер на 20 минут", "Через 20 минут создай задачу",
    "При новом сообщении в чате -100123 не пересказывай его",
])
def test_other_intents_do_not_offer_registration(text):
    assert owner_trigger_request(text, "UTC", at=AT) is None


def test_unknown_object_grants_no_sources():
    seed = owner_trigger_request("Через 20 минут пришли мне в Telegram сводку про задачи и календарь", "UTC", at=AT)
    assert seed.read_scopes == [] and not seed.include_event_text


async def test_stale_absolute_trigger_fails_without_rule(tmp_path, monkeypatch):
    replies = [[tool_use(TOOL, "first")], [{"type": "text", "text": "Pending."}]]
    async with chat(tmp_path, monkeypatch, replies) as (client, _, factory):
        cid = await conversation(client, [])
        events = await run(client, cid, "Once at 2000-01-01T12:00:00Z: Check status", "stale")
        [proposal] = payloads(events, "ai.action.proposed")
        url = f"/api/v1/ai/actions/{proposal['action_id']}/approve"
        result = (await client.post(url)).json()
        assert result["status"] == "failed" and result["result"]["error"]["code"] == "ACTION_EXPIRED"
        async with factory() as db:
            assert await db.scalar(select(AutomationRule)) is None

async def test_rejected_natural_rule_stays_uninstalled(tmp_path, monkeypatch):
    replies = [[tool_use(TOOL, "first")], [{"type": "text", "text": "Pending."}]]
    async with chat(tmp_path, monkeypatch, replies) as (client, _, factory):
        cid = await conversation(client, [])
        events = await run(client, cid, "При новом сообщении в чате -100123 кратко перескажи его", "reject")
        [card] = payloads(events, "ai.action.proposed")
        assert {"title": "Execution limit", "detail": "10 in 24 hours", "meta": ""} in card["items"]
        url = f"/api/v1/ai/actions/{card['action_id']}"
        assert (await client.post(url + "/reject")).json()["status"] == "rejected"
        assert (await client.post(url + "/approve")).status_code == 409
        async with factory() as db:
            assert await db.scalar(select(AutomationRule)) is None


@pytest.mark.parametrize("legacy", [False, True])
async def test_delay_keeps_owner_message_time_before_approval(tmp_path, monkeypatch, legacy):
    replies = [[tool_use(TOOL, "first")], [{"type": "text", "text": "Pending."}]]
    async with chat(tmp_path, monkeypatch, replies) as (client, _, factory):
        cid = await conversation(client, [])
        command = "Через 20 минут пришли мне в Telegram список моих задач"
        events = await run(client, cid, command, "natural")
        [card] = payloads(events, "ai.action.proposed")
        async with factory() as db:
            action = await db.get_one(AIAction, card["action_id"])
            origin = await db.get_one(AIRun, action.run_id)
            message = await db.get_one(AIMessage, origin.prompt_message_id)
            due = utc(message.created_at) + timedelta(minutes=20)
            assert action.arguments_json == {
                "trigger": {"kind": "schedule.once", "at": due.isoformat().replace("+00:00", "Z"), "timezone": "UTC"},
                "instruction": "пришли мне в Telegram список моих задач", "read_scopes": ["tasks.read"],
                "delivery": "telegram", "include_event_text": False,
            }
            assert utc(action.expires_at) == due
            if legacy:
                # A pending pre-upgrade card references the assistant answer and stores a delay.
                action.expires_at = None
                action.arguments_json = {**action.arguments_json, "trigger": {"kind": "delay", "minutes": 20}}
                message.created_at -= timedelta(hours=1)
                await db.commit()
        if legacy:
            result = (await client.post(f"/api/v1/ai/actions/{card['action_id']}/approve")).json()
            assert result["status"] == "failed" and "future" in result["result"]["error"]["message"]
            async with factory() as db:
                assert await db.scalar(select(AutomationRule)) is None
