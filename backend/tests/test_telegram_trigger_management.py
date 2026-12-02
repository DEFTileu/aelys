"""Verified owner direct messages manage only the trigger in the current request."""

from types import SimpleNamespace

import pytest
from app.ai import api as ai_api
from app.ai.errors import ProviderError
from app.core.models import AIRunEvent, AutomationRule
from app.integrations import telegram_personal_dialogue as dialogue
from app.integrations import telegram_service as service
from app.integrations.telegram_models import TelegramIntegration, TelegramPersonalJob
from sqlalchemy import select
from test_telegram_personal import bound, ordinary
from test_telegram_personal_dialogue import Service, provider

pytest_plugins = ("test_telegram_business", "test_telegram_agent_delivery", "test_telegram_personal_dialogue")


@pytest.fixture
async def trigger_chat(setup):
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
        return sessions, fake, integration_id, rule.id


@pytest.mark.parametrize("intent,quoted", [("list", False), ("pause", False), ("pause", True)])
async def test_private_trigger_management(trigger_chat, monkeypatch, intent, quoted):
    from app.ai.trigger_management import LIST, PAUSE

    sessions, fake, integration_id, rule_id = trigger_chat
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


@pytest.mark.parametrize("command,tool,already_paused,changed", [
    ("Поставь на паузу ежедневную сводку", "pause_personal_agent_trigger", False, True),
    ("Поставь на паузу ежедневную сводку", "pause_personal_agent_trigger", True, False),
    ("Поставь на паузу Несуществующее", "pause_personal_agent_trigger", False, False),
    ("Какие у меня настроены автозапуски?", "list_personal_agent_triggers", False, False),
])
async def test_owner_receives_confirmed_changes_after_provider_failure(
    trigger_chat, editable_transport, monkeypatch, command, tool, already_paused, changed
):
    sessions, fake, integration_id, rule_id = trigger_chat
    edits = editable_transport(fake)
    if already_paused:
        async with sessions() as db:
            rule = await db.get_one(AutomationRule, rule_id)
            rule.enabled, rule.version = False, 2
            await db.commit()

    class FailAfterTools(Service):
        async def complete(self, *args, **kwargs):
            if self.requests:
                raise ProviderError("synthetic upstream failure", http_status=503)
            return await super().complete(*args, **kwargs)

    model = FailAfterTools()
    model.requests = []
    model.response = SimpleNamespace(text="", tool_calls=(
        {"id": "first", "name": tool, "input": {}},
        {"id": "retry", "name": tool, "input": {}},
    ))
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    fake.updates = [ordinary(1, command)]
    await service.poll_once(integration_id, timeout=0)
    await dialogue.personal_iteration(integration_id)
    await dialogue.wait_for_personal_turns()

    async with sessions() as db:
        job = (await db.scalars(select(TelegramPersonalJob))).one()
        rule = await db.get_one(AutomationRule, rule_id)
        assert job.state == "failed" and job.error_code == "PROVIDER_UPSTREAM_FAILED"
        paused = already_paused or changed
        assert rule.enabled is not paused and rule.version == (2 if paused else 1)
        recipient, _, notice, _ = edits[-1]
        assert recipient == job.recipient_telegram_id and job.run_id in notice
        if changed:
            assert "Правило на паузе." in notice
            assert "До сбоя подтверждено изменений: 1." in notice
        else:
            assert "Правило на паузе." not in notice and "подтверждено изменений" not in notice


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
