"""Verified owner direct messages manage only the trigger in the current request."""

from types import SimpleNamespace

import pytest
from app.ai import api as ai_api
from app.core.models import AIRunEvent
from app.integrations import telegram_service as service
from app.integrations.telegram_models import TelegramIntegration
from sqlalchemy import select
from test_telegram_personal import bound, ordinary
from test_telegram_personal_dialogue import Service, provider

pytest_plugins = ("test_telegram_business", "test_telegram_agent_delivery")


@pytest.mark.parametrize("intent,quoted", [("list", False), ("pause", False), ("pause", True)])
async def test_private_trigger_management(setup, monkeypatch, intent, quoted):
    from app.ai.trigger_management import LIST, PAUSE
    from app.core.models import AutomationRule
    from app.integrations import telegram_personal_dialogue as dialogue

    _, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    async with sessions() as db:
        item = await db.get_one(TelegramIntegration, integration_id)
        rule = AutomationRule(
            owner_id=item.owner_id,
            name="Ежедневная сводка",
            trigger_kind="telegram.message",
            policy_ref="personal_agent",
            conditions_json={"chat_id": -987654321},
            actions_json=[{"kind": "run_personal_agent", "args": {"instruction": "private-instruction"}}],
        )
        db.add(rule)
        await db.commit()
        rule_id = rule.id
    tool = LIST if intent == "list" else PAUSE
    command = (
        "Какие у меня настроены автозапуски?" if intent == "list" else "Поставь на паузу ежедневную сводку"
    )
    model = Service()
    model.requests = []
    model.response = SimpleNamespace(
        text="",
        tool_calls=({"id": "one", "name": tool, "input": {}}, {"id": "retry", "name": tool, "input": {}}),
    )
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    fake.updates = [ordinary(1, command, **({"reply_to_message": {"text": "quote"}} if quoted else {}))]
    await service.poll_once(integration_id, timeout=0)
    await dialogue.personal_iteration(integration_id)
    await dialogue.wait_for_personal_turns()
    assert (tool in {entry["name"] for entry in model.requests[0][1]["tools"]}) != quoted
    async with sessions() as db:
        rule = await db.get_one(AutomationRule, rule_id)
        paused = intent == "pause" and not quoted
        assert rule.enabled != paused and rule.version == (2 if paused else 1)
        if not quoted:
            results = (
                await db.scalars(select(AIRunEvent).where(AIRunEvent.event_type == "ai.tool.result"))
            ).all()
            assert len(results) >= 2
            assert all(
                "private-instruction" not in str(r.payload)
                and "-987654321" not in str(r.payload)
                and "error" not in r.payload["result"]
                for r in results
            )


async def test_pausing_invalidates_pending_delivery(store):
    from app.ai.models import PermissionContext, ToolCall
    from app.ai.policy import ServerPolicyEngine
    from app.ai.tools import ToolRegistry
    from app.ai.trigger_management import PAUSE, Management, register_management
    from app.automation.api import dispatch_event
    from app.integrations.telegram_agent_delivery import deliver_agent_replies
    from test_telegram_agent_delivery import AT, enroll_and_queue

    sessions, sent = store
    async with sessions() as db:
        await enroll_and_queue(db)
        registry = ToolRegistry(ServerPolicyEngine())
        request = Management(kind="pause", target="Test")
        await register_management(registry, db, "owner", request)
        result = await registry.invoke(
            ToolCall(PAUSE, {}, "owner-pause"),
            PermissionContext(actor="owner", scopes=frozenset({request.scope})),
        )
        assert result == {"id": "rule", "version": 2, "enabled": False}
        await db.commit()
        assert await dispatch_event(db, "owner", "task.created", "after-pause", {}, outbox=True) == []
    await deliver_agent_replies("connector", at=AT)
    assert not sent
