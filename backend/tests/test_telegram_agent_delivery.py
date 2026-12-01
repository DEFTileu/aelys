import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from app.ai.crypto import encrypt_secret
from app.core import db as database
from app.core.db import Base
from app.core.models import (
    AIConversation,
    AIMessage,
    AIRun,
    AutomationExecution,
    AutomationRule,
    User,
)
from app.integrations import telegram_service
from app.integrations.telegram_agent_delivery import (
    TelegramBindingRequired,
    configure_rule_delivery,
    deliver_agent_replies,
    enqueue_agent_reply,
)
from app.integrations.telegram_models import TelegramAgentReply, TelegramIntegration
from app.integrations.telegram_transport import TelegramError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

AT = datetime(2026, 11, 5, 12, tzinfo=UTC)


@pytest.fixture
async def store(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/agent.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    sent = []

    class FakeTelegram:
        def __init__(self, token):
            assert token == "original token"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send_message(self, chat_id, text):
            async with sessions() as db:
                assert (await db.get(TelegramAgentReply, "execution")).claimed
            sent.append((chat_id, text))
            raise TimeoutError  # Outcome unknown. This send must never replay.

    monkeypatch.setattr(telegram_service, "TelegramClient", FakeTelegram)
    async with sessions() as db:
        db.add_all([
            User(id="owner"), TelegramIntegration(id="connector", owner_id="owner", bot_id=33,
                bot_name="test", bot_username="test_bot", encrypted_token=encrypt_secret("original token"),
                business_capable=True, owner_telegram_id=111),
            AutomationRule(id="rule", owner_id="owner", name="Test", policy_ref="personal_agent",
                trigger_kind="task.created", actions_json=[{"kind": "run_personal_agent", "args": {"delivery": "telegram"}}]),
            AIConversation(id="chat", owner_id="owner", tool_scope_json={"scopes": ["tasks.read"]}),
            AIMessage(id="answer", conversation_id="chat", role="assistant", content="private answer"),
            AIRun(id="execution", owner_id="owner", conversation_id="chat", provider="test", model="test",
                  idempotency_key="automation:execution", status="completed", tool_scope_json={"scopes": ["tasks.read"]}),
        ])
        await db.commit()
    try:
        yield sessions, sent
    finally:
        await engine.dispose()


async def enroll_and_queue(db):
    rule = await db.get(AutomationRule, "rule")
    await configure_rule_delivery(db, rule, "telegram")
    db.add(AutomationExecution(id="execution", owner_id="owner", rule_id="rule", event_id="event", run_status="completed"))
    await db.flush()
    for _ in range(2):
        await enqueue_agent_reply(db, rule, await db.get(AutomationExecution, "execution"), await db.get(AIMessage, "answer"))
    await db.commit()


async def test_quiet_then_one_bound_attempt_after_timeout(store):
    sessions, sent = store
    async with sessions() as db:
        item = await db.get(TelegramIntegration, "connector")
        item.quiet_start, item.quiet_end = "11:00", "13:00"
        await enroll_and_queue(db)
    await deliver_agent_replies("connector", at=AT)
    assert sent == []
    await asyncio.gather(*(deliver_agent_replies("connector", at=AT + timedelta(hours=1)) for _ in range(2)))
    await deliver_agent_replies("connector", at=AT + timedelta(hours=2))
    assert sent == [(111, "private answer")]


async def test_explicit_flood_limit_retries_once_after_retry_after(store, monkeypatch):
    sessions, attempts = store

    async def send(self, recipient, text):
        attempts.append((recipient, text))
        if len(attempts) == 1:
            raise TelegramError(429, 60)

    monkeypatch.setattr(telegram_service.TelegramClient, "send_message", send)
    async with sessions() as db:
        await enroll_and_queue(db)
    await deliver_agent_replies("connector", at=AT)
    await deliver_agent_replies("connector", at=AT + timedelta(seconds=59))
    assert attempts == [(111, "private answer")]
    await asyncio.gather(*(deliver_agent_replies("connector", at=AT + timedelta(seconds=60)) for _ in range(2)))
    await deliver_agent_replies("connector", at=AT + timedelta(hours=1))
    assert attempts == [(111, "private answer")] * 2


@pytest.mark.parametrize("changed", ["recipient", "bot", "policy", "version", "opt_out", "reenroll",
                                     "failed_run", "failed_execution", "foreign_message", "foreign_owner", "sources"])
async def test_worker_rechecks_before_send(store, changed):
    sessions, sent = store
    async with sessions() as db:
        await enroll_and_queue(db)
        rule = await db.get(AutomationRule, "rule")
        item = await db.get(TelegramIntegration, "connector")
        if changed == "sources":
            (await db.get(AIConversation, "chat")).tool_scope_json = {"scopes": []}
        elif changed == "recipient":
            item.owner_telegram_id = 222
        elif changed == "bot":
            item.bot_id = 44
        elif changed == "policy":
            rule.policy_ref = "local"
        elif changed == "version":
            rule.version += 1
        elif changed == "opt_out":
            await configure_rule_delivery(db, rule, "app")
        elif changed == "reenroll":
            item.owner_telegram_id = 222
            await configure_rule_delivery(db, rule, "telegram")
        elif changed == "failed_run":
            (await db.get(AIRun, "execution")).status = "unknown"
        elif changed == "failed_execution":
            (await db.get(AutomationExecution, "execution")).run_status = "failed"
        elif changed == "foreign_message":
            (await db.get(AIMessage, "answer")).conversation_id = "another-chat"
        elif changed == "foreign_owner":
            (await db.get(AIConversation, "chat")).owner_id = "other"
        await db.commit()
    await deliver_agent_replies("connector", at=AT)
    assert sent == []


async def test_unbound_enrollment_and_default_app_only(store):
    sessions, sent = store
    async with sessions() as db:
        rule = await db.get(AutomationRule, "rule")
        (await db.get(TelegramIntegration, "connector")).owner_telegram_id = None
        with pytest.raises(TelegramBindingRequired):
            await configure_rule_delivery(db, rule, "telegram")
        rule.actions_json = [{"kind": "run_personal_agent", "args": {}}]
        await configure_rule_delivery(db, rule, "app")
        db.add(AutomationExecution(id="execution", owner_id="owner", rule_id="rule", event_id="event", run_status="completed"))
        await db.flush()
        await enqueue_agent_reply(db, rule, await db.get(AutomationExecution, "execution"), await db.get(AIMessage, "answer"))
        await db.commit()
        assert await db.get(TelegramAgentReply, "execution") is None
    assert sent == []


async def test_new_recipient_cannot_receive_completion_of_an_inflight_run(store):
    sessions, sent = store
    async with sessions() as db:
        rule = await db.get(AutomationRule, "rule")
        await configure_rule_delivery(db, rule, "telegram")
        execution = AutomationExecution(id="execution", owner_id="owner", rule_id="rule",
                                        event_id="event", run_status="completed")
        db.add(execution)
        await db.commit()
        (await db.get(TelegramIntegration, "connector")).owner_telegram_id = 222
        await configure_rule_delivery(db, rule, "telegram")
        await enqueue_agent_reply(db, rule, execution, await db.get(AIMessage, "answer"))
        await db.commit()
        assert await db.get(TelegramAgentReply, execution.id) is None
    await deliver_agent_replies("connector", at=AT)
    assert sent == []
