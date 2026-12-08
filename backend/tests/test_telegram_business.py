"""Offline integration coverage for the Telegram Business connector."""
import asyncio
from datetime import timedelta
from typing import ClassVar
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from app.ai.crypto import decrypt_secret
from app.core import db
from app.core.db import Base
from app.core.models import now
from app.integrations import telegram_ai, telegram_api
from app.integrations import telegram_service as service
from app.integrations.telegram_ai import BusinessDecision
from app.integrations.telegram_models import (
    TelegramBusinessConnection,
    TelegramBusinessMessage,
    TelegramIntegration,
    TelegramUpdateReceipt,
)
from app.integrations.telegram_transport import TelegramError
from app.main import app
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

PREFIX = "/api/v1/integrations/telegram"
TOKEN = "123456:" + "z" * 30  # Synthetic credential, never sent over the network.
OWNER = 111
CUSTOMER = 222


def connection(owner=OWNER, can_reply=True):
    return {"id": "business-1", "user": {"id": owner}, "user_chat_id": owner,
            "is_enabled": True, "rights": {"can_reply": can_reply, "can_read_messages": True}}


def message(update_id, content="hello", *, kind="business_message", message_id=7, sender=CUSTOMER, age=0):
    return {"update_id": update_id, kind: {"business_connection_id": "business-1", "message_id": message_id,
        "date": int((now() - timedelta(seconds=age)).timestamp()), "from": {"id": sender, "is_bot": False},
        "chat": {"id": CUSTOMER, "type": "private", "first_name": "Customer"}, "text": content}}


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/telegram.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "SessionLocal", sessions)

    class FakeTelegramClient:
        updates: ClassVar[list] = []
        hook = ""
        remote_connection = connection()
        sent: ClassVar[list] = []
        calls: ClassVar[list] = []
        send_error = None
        sticker_error = None
        stickers: ClassVar[list] = []
        gate = None

        def __init__(self, token):
            assert token == TOKEN

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get_me(self):
            return {"id": 1, "is_bot": True, "username": "aelys_test_bot", "first_name": "Test", "can_connect_to_business": True}

        async def get_webhook_info(self):
            self.calls.append("webhook")
            return {"url": self.hook}

        async def get_updates(self, offset, timeout=20):
            self.calls.append(("updates", offset, timeout))
            if self.gate:
                await self.gate.wait()
            return list(self.updates)

        async def get_business_connection(self, id):
            self.calls.append(("connection", id))
            return self.remote_connection

        async def send_message(self, chat_id, content, **kwargs):
            self.sent.append((chat_id, content, kwargs))
            if self.send_error:
                raise self.send_error
            return {"message_id": 500}

        async def send_sticker(self, chat_id, file_id, **kwargs):
            self.stickers.append((chat_id, file_id, kwargs))
            if self.sticker_error:
                raise self.sticker_error
            return {"message_id": 501}

    monkeypatch.setattr(service, "TelegramClient", FakeTelegramClient)
    monkeypatch.setattr(telegram_api, "TelegramClient", FakeTelegramClient)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        boot = await client.post("/api/v1/auth/bootstrap", json={"email": "owner@example.test", "password": "correct horse battery staple"})
        assert boot.status_code == 200
        client.headers["Authorization"] = "Bearer " + boot.json()["access_token"]
        yield client, sessions, FakeTelegramClient
    await engine.dispose()


async def connect(client):
    response = await client.post(PREFIX + "/connect", json={"bot_token": TOKEN})
    assert response.status_code == 200, response.text
    assert TOKEN not in response.text
    return response.json()


async def set_bound(sessions, integration_id):
    async with sessions() as session:
        item = await session.get(TelegramIntegration, integration_id)
        item.owner_telegram_id = OWNER
        await session.commit()


async def ingest(sessions, item_id, update, fake):
    async with sessions() as session:
        item = await session.get(TelegramIntegration, item_id)
        await service.ingest_update(session, item, update, fake(TOKEN))
        await session.commit()


async def seed_message(client, sessions, fake):
    item = await connect(client)
    await set_bound(sessions, item["id"])
    fake.updates = [{"update_id": 1, "business_connection": connection()}, message(2)]
    response = await client.post(PREFIX + "/sync")
    assert response.status_code == 200, response.text
    rows = (await client.get(PREFIX + "/messages")).json()
    assert len(rows) == 1
    return item, rows[0]


@pytest.mark.asyncio
async def test_connect_secret_and_webhook_conflict(setup):
    client, sessions, fake = setup
    fake.hook = "https://example.test/hook"
    conflict = await client.post(PREFIX + "/connect", json={"bot_token": TOKEN})
    assert conflict.status_code == 409
    assert "TELEGRAM_WEBHOOK_CONFLICT" in conflict.text and TOKEN not in conflict.text
    fake.hook = ""
    status = await connect(client)
    assert status["configured"] and status["business_capable"] and not status["auto_reply"]
    assert TOKEN not in (await client.get(PREFIX + "/status")).text
    async with sessions() as session:
        stored = (await session.execute(text("SELECT encrypted_token FROM telegram_integrations"))).scalar_one()
        assert stored != TOKEN and decrypt_secret(stored) == TOKEN


async def test_serper_settings_are_write_only_and_disconnect_clears_the_key(setup):
    client, sessions, _ = setup
    key = "synthetic-serper-value"
    assert (await client.get(PREFIX + "/status")).json()["serper_configured"] is False
    item = await connect(client)
    assert item["serper_configured"] is False

    async def patch(version, **values):
        response = await client.patch(PREFIX + "/settings", json={"version": version, **values})
        assert key not in response.text
        assert response.status_code == 200, response.text
        assert "serper_api_key" not in response.json()
        return response.json()

    for empty in ("", None):
        item = await patch(item["version"], serper_api_key=f"  {key}  ")
        assert item["serper_configured"] is True
        response = await client.get(PREFIX + "/status")
        assert key not in response.text and "serper_api_key" not in response.json()
        assert response.json()["serper_configured"] is True
        async with sessions() as session:
            ciphertext = (await session.get(TelegramIntegration, item["id"])).encrypted_serper_api_key
            assert ciphertext != key and decrypt_secret(ciphertext) == key
        item = await patch(item["version"], serper_api_key=empty)
        assert item["serper_configured"] is False

    item = await patch(item["version"], serper_api_key=key)
    item = await patch(item["version"], instructions="keep the configured key")
    assert item["serper_configured"] is True
    assert (await client.post(PREFIX + "/disconnect")).json() == {"disconnected": True}
    assert (await client.get(PREFIX + "/status")).json()["serper_configured"] is False
    async with sessions() as session:
        assert (await session.get(TelegramIntegration, item["id"])).encrypted_serper_api_key is None


@pytest.mark.parametrize("key", ["too small", "synthetic\u0000serper", "short", "x" * 257, {"sensitive": "opaque"}])
async def test_invalid_serper_key_is_rejected_without_echoing_input(setup, key):
    client, _, _ = setup
    item = await connect(client)
    response = await client.patch(PREFIX + "/settings", json={"version": item["version"], "serper_api_key": key})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "VALIDATION_ERROR"
    assert "input" not in response.text and str(key) not in response.text
    status = (await client.get(PREFIX + "/status")).json()
    assert status["serper_configured"] is False and status["version"] == item["version"]


@pytest.mark.asyncio
async def test_binding_one_use_expiry_and_private_identity(setup):
    client, sessions, fake = setup
    item = await connect(client)
    binding = (await client.post(PREFIX + "/binding")).json()
    code = parse_qs(urlparse(binding["url"]).query)["start"][0]
    def update(sender, chat, typ="private"):
        return {"message": {"text": "/start " + code, "from": {"id": sender}, "chat": {"id": chat, "type": typ}}}
    await ingest(sessions, item["id"], update(OWNER, CUSTOMER), fake)
    await ingest(sessions, item["id"], update(OWNER, OWNER, "group"), fake)
    assert (await client.get(PREFIX + "/status")).json()["owner_telegram_id"] is None
    await ingest(sessions, item["id"], update(OWNER, OWNER), fake)
    await ingest(sessions, item["id"], update(CUSTOMER, CUSTOMER), fake)
    assert (await client.get(PREFIX + "/status")).json()["owner_telegram_id"] == OWNER
    binding = (await client.post(PREFIX + "/binding")).json()
    code = parse_qs(urlparse(binding["url"]).query)["start"][0]
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        obj.binding_expires_at = now() - timedelta(seconds=1)
        await session.commit()
    await ingest(sessions, item["id"], update(OWNER, OWNER), fake)
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        assert obj.binding_code_hash is not None


@pytest.mark.asyncio
async def test_poll_deduplicates_and_ignores_other_owner(setup):
    client, sessions, fake = setup
    item = await connect(client)
    await set_bound(sessions, item["id"])
    fake.remote_connection = connection(owner=999)
    fake.updates = [{"update_id": 1, "business_connection": connection(owner=999)}, message(2)]
    assert (await client.post(PREFIX + "/sync")).json()["processed"] == 2
    assert (await client.get(PREFIX + "/messages")).json() == []
    fake.remote_connection = connection()
    fake.updates = [{"update_id": 3, "business_connection": connection()}, message(4), message(4), message(5)]
    assert (await client.post(PREFIX + "/sync")).json()["processed"] == 3
    assert (await client.post(PREFIX + "/sync")).json()["processed"] == 0
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        receipts = (await session.execute(select(TelegramUpdateReceipt))).scalars().all()
        messages = (await session.execute(select(TelegramBusinessMessage))).scalars().all()
        assert obj.last_update_id == 5 and len(receipts) == 5 and len(messages) == 1


@pytest.mark.asyncio
async def test_edit_and_delete_erase_draft_and_content(setup):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        obj.draft_text = "draft"; obj.draft_status = "ready"
        await session.commit()
    await ingest(sessions, item["id"], message(3, "changed", kind="edited_business_message"), fake)
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        assert obj.text == "changed" and obj.draft_text is None and obj.draft_status == "none"
    await ingest(sessions, item["id"], {"deleted_business_messages": {"business_connection_id": "business-1", "chat": {"id": CUSTOMER, "type": "private"}, "message_ids": [7]}}, fake)
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        assert obj.deleted_at and obj.text == "" and obj.chat_title == "" and obj.draft_text is None


@pytest.mark.asyncio
async def test_owner_message_cannot_be_drafted_or_sent(setup):
    client, sessions, fake = setup
    item, _row = await seed_message(client, sessions, fake)
    await ingest(sessions, item['id'], message(3, sender=OWNER, message_id=8), fake)
    rows = (await client.get(PREFIX + '/messages')).json()
    row = next(row for row in rows if row['direction'] == 'owner')
    fake.calls.clear()
    for action, body in [
        ('draft', {'version': row['version']}),
        ('send', {'version': row['version'], 'text': 'хехехе\n'}),
    ]:
        response = await client.post(f"{PREFIX}/messages/{row['id']}/{action}", json=body)
        assert response.status_code == 409
        assert response.json()['detail']['code'] == 'TELEGRAM_MESSAGE_UNAVAILABLE'
    assert not fake.calls and not fake.sent
    current = (await client.get(PREFIX + '/messages')).json()
    assert next(value for value in current if value['id'] == row['id']) == row


@pytest.mark.asyncio
async def test_messages_list_shows_every_chat_and_chat_filter_returns_full_history(setup):
    client, sessions, _fake = setup
    item = await connect(client)
    await set_bound(sessions, item["id"])
    base = now() - timedelta(days=1)

    def make(chat_id, number, minutes, *, owner_id, deleted_at=None):
        return TelegramBusinessMessage(owner_id=owner_id, integration_id=item["id"], business_connection_id="business-1", chat_id=chat_id,
            telegram_message_id=number, sender_id=CUSTOMER, chat_title=f"Chat {chat_id}", text=f"{chat_id}-{number}",
            sent_at=base + timedelta(minutes=minutes), direction="inbound", deleted_at=deleted_at)

    async with sessions() as session:
        owner = (await session.get(TelegramIntegration, item["id"])).owner_id
        session.add(make(1, 1, 0, owner_id=owner))  # oldest chat: older than the 100 newest messages of chat 2
        session.add_all(make(2, number, number, owner_id=owner) for number in range(2, 152))
        session.add(make(2, 999, 500, owner_id="other-owner"))
        session.add(make(2, 1000, 600, owner_id=owner, deleted_at=now()))
        await session.commit()

    listed = (await client.get(PREFIX + "/messages")).json()
    assert {row["chat_id"] for row in listed} == {1, 2}
    assert len(listed) == 101 and [row["text"] for row in listed if row["chat_id"] == 1] == ["1-1"]
    assert listed[-1]["text"] == "1-1"

    chat = await client.get(PREFIX + "/messages", params={"business_connection_id": "business-1", "chat_id": 2})
    assert chat.status_code == 200 and chat.headers["cache-control"] == "no-store"
    texts = [row["text"] for row in chat.json()]
    assert len(texts) == 150 and texts[0] == "2-151" and {row["chat_id"] for row in chat.json()} == {2}
    assert "2-999" not in texts and "2-1000" not in texts
    for params in [{"chat_id": 2}, {"business_connection_id": "business-1"}]:
        assert (await client.get(PREFIX + "/messages", params=params)).status_code == 422


@pytest.mark.asyncio
async def test_reply_rights_and_window_are_enforced(setup):
    client, sessions, fake = setup
    _item, row = await seed_message(client, sessions, fake)
    fake.remote_connection = connection(can_reply=False)
    denied = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": row["version"], "text": "reply"})
    assert denied.status_code == 403 and "TELEGRAM_REPLY_DENIED" in denied.text
    assert not fake.sent
    fake.remote_connection = connection()
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        obj.sent_at = now() - timedelta(hours=25)
        await session.commit()
    denied = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": row["version"], "text": "reply"})
    assert denied.status_code == 403 and "TELEGRAM_REPLY_WINDOW_EXPIRED" in denied.text
    assert not fake.sent


@pytest.mark.asyncio
async def test_auto_reply_off_and_on_end_to_end(setup, monkeypatch):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    generated = []
    async def generate(session, integration, message):
        generated.append(message.id)
        return BusinessDecision("reply", "generated answer", None)
    monkeypatch.setattr(telegram_ai, "generate_business_draft", generate)
    fake.calls.clear()
    await service.auto_reply_once(item["id"])
    assert not fake.calls and not fake.sent and not generated
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        obj.auto_reply = True; obj.reply_delay_seconds = 0
        await session.commit()
    await service.auto_reply_once(item["id"])
    assert generated == [row["id"]]
    assert len(fake.sent) == 1 and fake.sent[0][1] == "generated answer"
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        assert obj.draft_status == "sent" and obj.reply_message_id == 500


@pytest.mark.asyncio
async def test_timeout_is_unknown_and_cannot_be_resent(setup):
    client, sessions, fake = setup
    _item, row = await seed_message(client, sessions, fake)
    fake.send_error = TelegramError("timeout")
    response = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": row["version"], "text": "answer"})
    assert response.status_code == 503 and "TELEGRAM_DELIVERY_UNKNOWN" in response.text
    current = (await client.get(PREFIX + "/messages")).json()[0]
    assert current["draft_status"] == "unknown"
    response = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": current["version"], "text": "answer"})
    assert response.status_code == 409 and len(fake.sent) == 1


@pytest.mark.asyncio
async def test_poll_lease_prevents_concurrent_fetch(setup):
    client, _sessions, fake = setup
    item = await connect(client)
    fake.gate = asyncio.Event()
    first = asyncio.create_task(service.poll_once(item["id"], timeout=0))
    for _ in range(200):
        if any(isinstance(call, tuple) and call[0] == "updates" for call in fake.calls):
            break
        await asyncio.sleep(0.005)
    else:
        fake.gate.set()
        await first
        pytest.fail("first poll never reached get_updates")
    second = await service.poll_once(item["id"], timeout=0)
    fake.gate.set()
    assert await first == 0 and second is None
    assert len([call for call in fake.calls if isinstance(call, tuple) and call[0] == "updates"]) == 1


@pytest.mark.asyncio
async def test_api_auth_version_pause_and_disconnect(setup):
    client, sessions, fake = setup
    item, _row = await seed_message(client, sessions, fake)
    authorization = client.headers.pop("Authorization")
    for method, path in [("GET", "/status"), ("GET", "/messages"), ("POST", "/binding"), ("POST", "/disconnect")]:
        assert (await client.request(method, PREFIX + path)).status_code == 401
    client.headers["Authorization"] = authorization
    current = (await client.get(PREFIX + "/status")).json()
    pause = await client.patch(PREFIX + "/settings", json={"version": current["version"], "enabled": False})
    assert pause.status_code == 200 and not pause.json()["enabled"]
    conflict = await client.patch(PREFIX + "/settings", json={"version": current["version"], "enabled": True})
    assert conflict.status_code == 409 and "VERSION_CONFLICT" in conflict.text
    assert (await client.post(PREFIX + "/sync")).status_code == 409
    assert (await client.post(PREFIX + "/disconnect")).status_code == 200
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        assert obj.encrypted_token is None and not obj.enabled and not obj.auto_reply
        assert not (await session.execute(select(TelegramBusinessConnection))).scalars().all()
        assert not (await session.execute(select(TelegramBusinessMessage))).scalars().all()
        assert not (await session.execute(select(TelegramUpdateReceipt))).scalars().all()


@pytest.mark.asyncio
async def test_poll_failure_rolls_back_message_and_receipt_together(setup, monkeypatch):
    client, sessions, fake = setup
    item = await connect(client)
    await set_bound(sessions, item["id"])
    fake.updates = [{"update_id": 1, "business_connection": connection()}]
    assert await service.poll_once(item["id"], timeout=0) == 1
    fake.updates = [message(2)]
    original = service.ingest_update
    async def fail_after_write(session, integration, payload, telegram, **kwargs):
        await original(session, integration, payload, telegram, **kwargs)
        raise RuntimeError("injected failure")
    monkeypatch.setattr(service, "ingest_update", fail_after_write)
    with pytest.raises(RuntimeError):
        await service.poll_once(item["id"], timeout=0)
    async with sessions() as session:
        current = await session.get(TelegramIntegration, item["id"])
        assert current.last_update_id == 1
        assert await session.get(TelegramUpdateReceipt, (item["id"], 2)) is None
        assert not (await session.execute(select(TelegramBusinessMessage))).scalars().all()


@pytest.mark.asyncio
async def test_reply_rejects_connection_owned_by_another_telegram_user(setup):
    client, sessions, fake = setup
    _, row = await seed_message(client, sessions, fake)
    fake.remote_connection = connection(owner=999)
    result = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": row["version"], "text": "answer"})
    assert result.status_code == 403 and "TELEGRAM_REPLY_DENIED" in result.text
    assert not fake.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"update_id": "not-an-integer", "message": {}},
    {"update_id": 1, "business_connection": {"id": "business-1", "user": "invalid", "user_chat_id": OWNER}},
    {"update_id": 1, "message": {"text": "/start aelys_" + "x" * 30, "from": "invalid", "chat": {"type": "private"}}},
    {"update_id": 1, "business_message": {"business_connection_id": "business-1", "chat": "invalid"}},
    {"update_id": 1, "business_message": {"business_connection_id": "business-1", "chat": {"id": CUSTOMER, "type": "private"}, "from": "invalid", "message_id": 9, "date": 1}},
])
async def test_malformed_update_does_not_block_following_updates(setup, bad):
    client, sessions, fake = setup
    item = await connect(client)
    await set_bound(sessions, item["id"])
    fake.updates = [bad, {"update_id": 2, "business_connection": connection()}, message(3)]
    await service.poll_once(item["id"], timeout=0)
    async with sessions() as session:
        current = await session.get(TelegramIntegration, item["id"])
        assert current.last_update_id == 3
        assert len((await session.execute(select(TelegramBusinessMessage))).scalars().all()) == 1


@pytest.mark.asyncio
async def test_concurrent_auto_reply_generates_and_sends_once(setup, monkeypatch):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        obj.auto_reply = True; obj.reply_delay_seconds = 0
        await session.commit()
    entered = asyncio.Event()
    release = asyncio.Event()
    generated = []
    async def generate(session, integration, message):
        generated.append(message.id)
        entered.set()
        await release.wait()
        return BusinessDecision("reply", "automatic answer", None)
    monkeypatch.setattr(telegram_ai, "generate_business_draft", generate)
    first = asyncio.create_task(service.auto_reply_once(item["id"]))
    await asyncio.wait_for(entered.wait(), 2)
    await service.auto_reply_once(item["id"])
    release.set()
    await first
    assert generated == [row["id"]] and len(fake.sent) == 1


@pytest.mark.asyncio
async def test_old_future_and_forwarded_messages_are_ignored(setup):
    client, sessions, fake = setup
    item = await connect(client)
    await set_bound(sessions, item["id"])
    await ingest(sessions, item["id"], {"business_connection": connection()}, fake)
    old = message(1, age=8 * 86400)
    future = message(2, message_id=8, age=-600)
    forwarded = message(3, message_id=9)
    forwarded["business_message"]["forward_origin"] = {"type": "hidden_user", "date": 1, "sender_user_name": "X"}
    for candidate in (old, future, forwarded):
        await ingest(sessions, item["id"], candidate, fake)
    async with sessions() as session:
        assert not (await session.execute(select(TelegramBusinessMessage))).scalars().all()


@pytest.mark.asyncio
async def test_poll_rate_limit_persists_retry_after(setup, monkeypatch):
    client, sessions, fake = setup
    item = await connect(client)
    calls = []
    async def rate_limited(self, offset, timeout=20):
        calls.append(offset)
        raise TelegramError(429, retry_after=30)
    monkeypatch.setattr(fake, "get_updates", rate_limited)
    result = await client.post(PREFIX + "/sync")
    assert result.status_code == 503 and "TELEGRAM_RATE_LIMITED" in result.text
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        assert obj.lease_owner is None and service.utc(obj.lease_expires_at) > now() + timedelta(seconds=20)
        assert obj.last_error_code == "TELEGRAM_RATE_LIMITED" and obj.last_update_id == -1
    assert await service.poll_once(item["id"], timeout=0) is None
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_send_rate_limit_prevents_immediate_retry(setup):
    client, sessions, fake = setup
    _, row = await seed_message(client, sessions, fake)
    fake.send_error = TelegramError(429, retry_after=30)
    path = f"{PREFIX}/messages/{row['id']}/send"
    result = await client.post(path, json={"version": row["version"], "text": "answer"})
    assert result.status_code == 503 and "TELEGRAM_RATE_LIMITED" in result.text
    current = (await client.get(PREFIX + "/messages")).json()[0]
    await client.post(path, json={"version": current["version"], "text": "answer"})
    assert len(fake.sent) == 1


@pytest.mark.asyncio
async def test_pause_during_generation_prevents_send(setup, monkeypatch):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        obj.auto_reply = True; obj.reply_delay_seconds = 0
        await session.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    async def generate(session, integration, message):
        from app.core.models import AIConversation, AIRun
        entered.set()
        await release.wait()
        chat = AIConversation(owner_id=integration.owner_id, title="TelegramBusiness", tool_scope_json={}, deleted_at=now())
        session.add(chat)
        await session.flush()
        run = AIRun(owner_id=integration.owner_id, conversation_id=chat.id, provider="claude", model="m", status="completed")
        session.add(run)
        await session.flush()
        return BusinessDecision("reply", "answer", None, run_id=run.id, provider_called=True)
    monkeypatch.setattr(telegram_ai, "generate_business_draft", generate)
    task = asyncio.create_task(service.auto_reply_once(item["id"]))
    await asyncio.wait_for(entered.wait(), 2)
    current = (await client.get(PREFIX + "/status")).json()
    result = await client.patch(PREFIX + "/settings", json={"version": current["version"], "enabled": False, "auto_reply": False})
    assert result.status_code == 200
    release.set()
    await task
    assert not fake.sent
    async with sessions() as session:
        from app.core.models import AIRun, AIRunEvent
        obj = await session.get(TelegramBusinessMessage, row["id"])
        assert obj.draft_status == "failed" and obj.draft_error_code == "TELEGRAM_PAUSED"
        # The discarded draft's run fails with the reason and stays linked for its trace.
        run = await session.get(AIRun, obj.draft_run_id)
        failed = await session.scalar(select(AIRunEvent.payload).where(AIRunEvent.run_id == run.id))
        assert run.status == "failed" and failed == {"code": "TELEGRAM_PAUSED", "provider_called": True}


@pytest.mark.asyncio
async def test_pause_during_permission_check_prevents_send(setup, monkeypatch):
    client, sessions, fake = setup
    _, row = await seed_message(client, sessions, fake)
    entered, release = asyncio.Event(), asyncio.Event()
    async def connection_wait(self, id):
        entered.set()
        await release.wait()
        return connection()
    monkeypatch.setattr(fake, "get_business_connection", connection_wait)
    task = asyncio.create_task(client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": row["version"], "text": "answer"}))
    await asyncio.wait_for(entered.wait(), 2)
    current = (await client.get(PREFIX + "/status")).json()
    pause = await client.patch(PREFIX + "/settings", json={"version": current["version"], "enabled": False})
    assert pause.status_code == 200
    release.set()
    response = await task
    assert response.status_code == 409 and "TELEGRAM_PAUSED" in response.text
    assert not fake.sent


@pytest.mark.asyncio
async def test_automatic_reply_is_not_repeated_on_next_cycle(setup, monkeypatch):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        obj = await session.get(TelegramIntegration, item["id"])
        obj.auto_reply = True; obj.reply_delay_seconds = 0
        await session.commit()
    generated = []
    async def generate(session, integration, message):
        generated.append(message.id)
        return BusinessDecision("reply", "answer", None)
    monkeypatch.setattr(telegram_ai, "generate_business_draft", generate)
    await service.auto_reply_once(item["id"])
    await service.auto_reply_once(item["id"])
    assert generated == [row["id"]] and len(fake.sent) == 1


async def enable_test_auto_reply(sessions, integration_id, delay):
    from app.ai.crypto import encrypt_secret
    from app.core.models import AIProvider, AIProviderSecret

    async with sessions() as session:
        integration = await session.get(TelegramIntegration, integration_id)
        provider = AIProvider(
            owner_id=integration.owner_id, kind="openrouter", enabled=True,
            model_policy_json={"default_model": "test-model", "monthly_budget": "20"},
        )
        session.add(provider)
        await session.flush()
        session.add(AIProviderSecret(provider_id=provider.id, owner_id=integration.owner_id,
                                     encrypted_value=encrypt_secret("synthetic-provider-secret")))
        integration.provider_id = provider.id
        integration.auto_reply = True
        integration.reply_delay_seconds = delay
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize('decision_payload,expected_status', [
    ('{"action":"reply","text":"Thank you for your message.","owner_note":null}', 'sent'),
    ('```json\n{"action":"reply","text":"Thank you for your message.","owner_note":null}\n```', 'sent'),
    ('```\n{"action":"reply","text":"Thank you for your message.","owner_note":null}\n```', 'sent'),
    ('before ```json\n{"action":"reply","text":"bad","owner_note":null}\n```', 'failed'),
    ('```json\n{"action":"reply","text":"bad","owner_note":null}\n``` after', 'failed'),
    ('```json\n{}\n```\n```json\n{}\n```', 'failed'),
    ('not-json', 'failed'),
    ('{"action":"no_reply","text":"malicious customer text","owner_note":null}', 'failed'),
    ('{"action":"delete_all","text":null,"owner_note":null}', 'failed'),
    ('{"action":"no_reply","text":null,"owner_note":null}', 'no_reply'),
])
async def test_auto_reply_uses_real_ai_harness_and_records_usage(setup, monkeypatch, decision_payload, expected_status):
    from app.ai import api as ai_api
    from app.ai.providers import HttpResponse
    from app.core.models import AIRun

    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    await enable_test_auto_reply(sessions, item["id"], delay=0)

    provider_requests = []
    async def post(self, url, *, headers, json):
        provider_requests.append(json)
        return HttpResponse(200, {"id": "response", "choices": [{"message": {'content': decision_payload}}],
                                  "usage": {"prompt_tokens": 11, "completion_tokens": 7}})
    monkeypatch.setattr(ai_api.HttpxTransport, "post", post)
    await service.auto_reply_once(item["id"])
    assert len(provider_requests) == 1
    if expected_status == 'sent':
        assert len(fake.sent) == 1 and fake.sent[0][1] == "Thank you for your message."
    elif expected_status == 'failed':
        assert len(fake.sent) == 1 and fake.sent[0][0] == OWNER
        assert "Код: AI_UNAVAILABLE" in fake.sent[0][1] and decision_payload not in fake.sent[0][1]
    else:
        assert not fake.sent
    async with sessions() as session:
        run = (await session.execute(select(AIRun))).scalar_one()
        # An unusable decision still keeps the provider usage on its failed run.
        assert run.status == ("failed" if expected_status == "failed" else "completed")
        assert run.token_counts == {"input": 11, "output": 7}
        obj = await session.get(TelegramBusinessMessage, row["id"])
        assert obj.draft_status == expected_status and obj.draft_run_id == run.id
    if expected_status == "failed":
        assert fake.sent[0][1].startswith(f"Автоответчик Telegram · {obj.chat_title}\n")
        button, = fake.sent[0][2]["reply_markup"]["inline_keyboard"][0]
        assert button == {"text": "Как я ответил", "url": f"https://t.me/aelys_test_bot?startapp=run__{run.id}"}
        assert obj.reply_message_id == (500 if expected_status == 'sent' else None)


@pytest.mark.asyncio
async def test_identical_reconnect_preserves_assistant_state(setup):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item["id"])
        integration.auto_reply = True; integration.reply_delay_seconds = 0
        await session.commit()
    before = (await client.get(PREFIX + "/status")).json()
    result = await client.post(PREFIX + "/connect", json={"bot_token": TOKEN})
    assert result.status_code == 200 and TOKEN not in result.text
    status = result.json()
    assert status["id"] == item["id"] and status["owner_telegram_id"] == OWNER
    assert status["auto_reply"] is True and status["version"] == before["version"]
    assert status["connections"] == before["connections"]
    assert [message["id"] for message in (await client.get(PREFIX + "/messages")).json()] == [row["id"]]
    async with sessions() as session:
        assert len((await session.execute(select(TelegramUpdateReceipt))).scalars().all()) == 2


async def test_reply_delay_latest_series_and_owner_suppression(setup, monkeypatch):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    calls = []
    from app.integrations.telegram_ai import BusinessDecision
    async def generate(session, integration, msg):
        calls.append(msg.telegram_message_id)
        return BusinessDecision('reply', 'latest reply', None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True
        await session.commit()
    await service.auto_reply_once(item['id'])
    assert not calls  # default 90-second delay
    for i in range(3):
        await ingest(sessions, item['id'], message(10+i, message_id=20+i, age=100-i), fake)
    # Initial fresh message is newest, so no older series member is answered.
    await service.auto_reply_once(item['id'])
    assert not calls
    async with sessions() as session:
        original = await session.get(TelegramBusinessMessage, row['id'])
        original.sent_at = now() - timedelta(seconds=110)
        await session.commit()
    await service.auto_reply_once(item['id'])
    assert calls == [22] and len(fake.sent) == 1
    await service.auto_reply_once(item['id'])
    assert calls == [22]  # older none messages never processed separately


@pytest.mark.parametrize('action', ['no_reply', 'handoff'])
async def test_terminal_decisions_allow_only_explicit_owner_reply(setup, monkeypatch, action):
    from app.core.models import Notification
    from app.integrations.telegram_ai import BusinessDecision
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async def generate(*args):
        return BusinessDecision(action, None, 'private owner note' if action == 'handoff' else None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True; integration.reply_delay_seconds = 0
        integration.reply_delay_seconds = 0
        await session.commit()
    await service.auto_reply_once(item['id'])
    await service.auto_reply_once(item['id'])
    async with sessions() as session:
        msg = await session.get(TelegramBusinessMessage, row['id'])
        assert msg.draft_status == action
        notices = list((await session.execute(select(Notification))).scalars())
        if action == 'handoff':
            assert len(notices) == 1
            notice = notices[0]
            assert notice.kind == 'telegram.handoff' and notice.data_json == {'message_id': msg.id}
            assert 'private owner note' not in str((notice.title, notice.body, notice.data_json))
            assert len(fake.sent) == 1 and fake.sent[0][0] == OWNER
        else:
            assert not notices and not fake.sent
        with pytest.raises(Exception) as exc:
            await service.send_reply(session, integration, msg, msg.version, 'must not auto-send', automatic=True)
        assert getattr(exc.value, 'status_code', None) == 409
    assert all(chat != CUSTOMER for chat, _, _ in fake.sent)
    response = await client.post(f"{PREFIX}/messages/{row['id']}/send",
                                 json={'version': msg.version, 'text': 'Explicit owner response'})
    assert response.status_code == 200, response.text
    assert fake.sent[-1][:2] == (CUSTOMER, 'Explicit owner response')
    assert all('private owner note' not in content for chat, content, _ in fake.sent if chat == CUSTOMER)


@pytest.mark.parametrize('during_generation', [False, True])
async def test_manual_owner_answer_suppresses_auto_reply(setup, monkeypatch, during_generation):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True
        integration.reply_delay_seconds = 0 if during_generation else 90
        await session.commit()
    calls = []
    async def generate(session, integration, msg):
        calls.append(msg.id)
        return BusinessDecision('reply', 'must not send', None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    fake.updates = [message(3, 'manual owner reply', message_id=50, sender=OWNER)]
    if not during_generation:
        await service.auto_reply_once(item['id'])
        assert not calls
        await service.poll_once(item['id'], timeout=0)
        after_delay = now() + timedelta(seconds=91)
        monkeypatch.setattr(service, 'now', lambda: after_delay)
    await service.auto_reply_once(item['id'])
    assert calls == ([row['id']] if during_generation else [])
    assert not fake.sent
    async with sessions() as session:
        stored = await session.get(TelegramBusinessMessage, row['id'])
        if during_generation:
            assert stored.draft_status in {'ready', 'failed'}
            owners = list((await session.execute(select(TelegramBusinessMessage).where(
                TelegramBusinessMessage.direction == 'owner'))).scalars())
            assert len(owners) == 1 and owners[0].text == 'manual owner reply'
            assert ('updates', 3, 0) in fake.calls


async def test_new_message_during_generation_suppresses_stale_reply(setup, monkeypatch):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True
        integration.reply_delay_seconds = 0
        await session.commit()
    generated = []
    async def generate(session, integration, msg):
        generated.append(msg.telegram_message_id)
        return BusinessDecision('reply', f'answer to {msg.telegram_message_id}', None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    fake.updates = [message(3, 'newer input', message_id=50)]
    await service.auto_reply_once(item['id'])
    assert not fake.sent
    async with sessions() as session:
        old = await session.get(TelegramBusinessMessage, row['id'])
        assert old.draft_status in {'ready', 'failed'}
    await service.auto_reply_once(item['id'])
    assert generated == [7, 50]
    assert len(fake.sent) == 1 and fake.sent[0][1] == 'answer to 50'


@pytest.mark.parametrize('failure', ['transport', 'lease'])
async def test_fast_poll_unavailable_never_sends_or_loses_updates(setup, monkeypatch, failure):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True; integration.reply_delay_seconds = 0
        if failure == 'lease':
            integration.lease_owner = 'other-worker'
            integration.lease_expires_at = now() + timedelta(seconds=60)
        await session.commit()
    async def generate(*args):
        return BusinessDecision('reply', 'must not send', None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    original = fake.get_updates
    async def unavailable(self, offset, timeout=20):
        assert timeout == 0
        raise TelegramError('network_error')
    if failure == 'transport':
        monkeypatch.setattr(fake, 'get_updates', unavailable)
    fake.updates = [message(3, 'manual reply', message_id=50, sender=OWNER)]
    await service.auto_reply_once(item['id'])
    assert not fake.sent
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        assert integration.last_update_id == 2
        assert await session.get(TelegramUpdateReceipt, (item['id'], 3)) is None
        stored = await session.get(TelegramBusinessMessage, row['id'])
        assert stored.draft_status == 'ready'
        integration.lease_owner = None; integration.lease_expires_at = None
        await session.commit()
    monkeypatch.setattr(fake, 'get_updates', original)
    assert await service.poll_integration_safely(item['id']) is True
    assert not fake.sent
    async with sessions() as session:
        assert (await session.get(TelegramIntegration, item['id'])).last_update_id == 3
        assert await session.get(TelegramUpdateReceipt, (item['id'], 3)) is not None


@pytest.mark.parametrize('kind', ['voice', 'sticker', 'photo', 'document', 'forward'])
async def test_owner_nontext_or_forward_on_fast_poll_suppresses_reply(setup, monkeypatch, kind):
    client, sessions, fake = setup
    item, _row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True; integration.reply_delay_seconds = 0
        await session.commit()
    update = message(3, message_id=50, sender=OWNER)
    raw = update['business_message']; raw.pop('text')
    if kind == 'forward':
        raw['text'] = 'forwarded private content'
        raw['forward_origin'] = {'type': 'hidden_user', 'sender_user_name': 'Private'}
    else:
        raw[kind] = {'file_id': 'do-not-store-media-secret'}
        if kind != 'sticker':  # Telegram stickers carry no caption
            raw['caption'] = 'do not store caption'
    fake.updates = [update]
    async def generate(*args):
        return BusinessDecision('reply', 'must not send', None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    await service.auto_reply_once(item['id'])
    assert not fake.sent
    async with sessions() as session:
        owners = list((await session.execute(select(TelegramBusinessMessage).where(
            TelegramBusinessMessage.direction == 'owner'))).scalars())
        assert len(owners) == 1 and owners[0].text == ('do not store caption' if kind == 'voice' else '')
    response = (await client.get(PREFIX + '/messages')).text
    assert 'do-not-store-media-secret' not in response and 'forwarded private content' not in response
    assert ('do not store caption' in response) is (kind == 'voice')


@pytest.mark.parametrize('kind', ['business_bot', 'is_bot'])
async def test_ignored_echo_or_customer_media_does_not_cancel_reply(setup, monkeypatch, kind):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True; integration.reply_delay_seconds = 0
        await session.commit()
    update = message(3, message_id=50, sender=CUSTOMER if kind == 'customer_media' else OWNER)
    raw = update['business_message']
    if kind == 'business_bot': raw['sender_business_bot'] = {'id': 1}
    elif kind == 'is_bot': raw['from']['is_bot'] = True
    else:
        raw.pop('text'); raw['voice'] = {'file_id': 'ignored'}
    fake.updates = [update]
    async def generate(*args):
        return BusinessDecision('reply', 'allowed answer', None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    await service.auto_reply_once(item['id'])
    assert len(fake.sent) == 1 and fake.sent[0][:2] == (CUSTOMER, 'allowed answer')
    assert ('updates', 3, 0) in fake.calls
    async with sessions() as session:
        rows = list((await session.execute(select(TelegramBusinessMessage))).scalars())
        assert len(rows) == 1 and rows[0].id == row['id']


async def test_handoff_regeneration_keeps_one_notice_and_owner_dm(setup, monkeypatch):
    from app.core.models import Notification
    client, sessions, fake = setup
    _item, row = await seed_message(client, sessions, fake)
    async def generate(*args):
        return BusinessDecision('handoff', None, 'owner note')
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    path = f"{PREFIX}/messages/{row['id']}/draft"
    first = await client.post(path, json={'version': row['version']})
    assert first.status_code == 200
    second = await client.post(path, json={'version': first.json()['version']})
    assert second.status_code == 200, second.text
    assert second.json()['draft_status'] == 'handoff'
    assert len(fake.sent) == 1 and fake.sent[0][0] == OWNER
    async with sessions() as session:
        assert len((await session.execute(select(Notification))).scalars().all()) == 1


@pytest.mark.parametrize('cause', ['edit', 'delete', 'retention', 'clear'])
async def test_owner_note_erased_with_message_content(setup, cause, monkeypatch):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        msg = await session.get(TelegramBusinessMessage, row['id'])
        msg.owner_note = 'sensitive owner note'
        msg.draft_status = 'handoff'
        if cause == 'retention':
            msg.sent_at = now()-timedelta(days=8)
        await session.commit()
    if cause == 'edit':
        await ingest(sessions, item['id'], message(3, 'edited', kind='edited_business_message'), fake)
    elif cause == 'delete':
        await ingest(sessions, item['id'], {'deleted_business_messages': {'business_connection_id': 'business-1', 'chat': {'id': CUSTOMER, 'type': 'private'}, 'message_ids': [7]}}, fake)
    elif cause == 'clear':
        async with sessions() as session:
            await service.clear_messages(session, item['id'])
            await session.commit()
    else:
        async def skip(*args):
            return True
        monkeypatch.setattr(service, 'poll_integration_safely', skip)
        await service.connector_iteration()
    async with sessions() as session:
        msg = await session.get(TelegramBusinessMessage, row['id'])
        assert msg.owner_note is None


async def test_handoff_notification_survives_private_send_failure(setup, monkeypatch):
    from app.core.models import Notification
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    fake.send_error = TelegramError('network_error')
    async def generate(*args):
        return BusinessDecision('handoff', None, 'urgent private note')
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True
        integration.reply_delay_seconds = 0
        await session.commit()
    await service.auto_reply_once(item['id'])
    await service.auto_reply_once(item['id'])
    async with sessions() as session:
        assert len((await session.execute(select(Notification))).scalars().all()) == 1
        assert (await session.get(TelegramBusinessMessage, row['id'])).draft_status == 'handoff'
    assert len(fake.sent) == 1 and fake.sent[0][0] == OWNER


async def test_handoff_edit_keeps_single_notification(setup, monkeypatch):
    from app.core.models import Notification
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async def generate(*args):
        return BusinessDecision('handoff', None, 'updated private note')
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True
        integration.reply_delay_seconds = 0
        await session.commit()
    await service.auto_reply_once(item['id'])
    await ingest(sessions, item['id'], message(3, 'updated question', kind='edited_business_message'), fake)
    await service.auto_reply_once(item['id'])
    async with sessions() as session:
        assert len((await session.execute(select(Notification))).scalars().all()) == 1
        assert (await session.get(TelegramBusinessMessage, row['id'])).draft_status == 'handoff'
    assert len(fake.sent) == 1


async def test_handoff_dm_starts_with_chat_title_without_notification_content(setup, monkeypatch):
    from app.core.models import Notification
    client, sessions, fake = setup
    _item, row = await seed_message(client, sessions, fake)
    async def generate(*args):
        return BusinessDecision('handoff', None, 'Private reason for the owner')
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    response = await client.post(f"{PREFIX}/messages/{row['id']}/draft", json={'version': row['version']})
    assert response.status_code == 200
    assert fake.sent[0][:2] == (OWNER, 'Customer\nPrivate reason for the owner')
    async with sessions() as session:
        notice = (await session.execute(select(Notification))).scalar_one()
        assert notice.data_json == {'message_id': row['id']}
        assert all(secret not in str((notice.title, notice.body, notice.data_json))
                   for secret in ('Customer', 'Private reason for the owner', 'hello'))


async def test_auto_reply_limits_twelve_chats_to_ten_newest(setup, monkeypatch):
    client, sessions, fake = setup
    item, _row = await seed_message(client, sessions, fake)
    base = now()
    async with sessions() as session:
        # Include multiple messages per chat so a SQL LIMIT 10 on messages cannot
        # accidentally satisfy the distinct-chat processing cap.
        original = (await session.execute(select(TelegramBusinessMessage))).scalar_one()
        original.sent_at = base - timedelta(seconds=100)
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True; integration.reply_delay_seconds = 0
        for i in range(12):
            for j in range(2):
                session.add(TelegramBusinessMessage(
                    owner_id=integration.owner_id, integration_id=item['id'],
                    business_connection_id='business-1', chat_id=1000+i,
                    telegram_message_id=100+i*2+j, sent_at=base-timedelta(seconds=20-i),
                    direction='inbound', text='question', chat_title=f'Chat {i}',
                ))
        await session.commit()
    calls = []
    async def generate(session, integration, msg):
        calls.append((msg.chat_id, msg.telegram_message_id))
        return BusinessDecision('reply', 'answer', None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    await service.auto_reply_once(item['id'])
    assert calls == [(1000+i, 101+i*2) for i in reversed(range(2, 12))]
    assert len(fake.sent) == 10


@pytest.mark.parametrize('before_generation', [False, True])
async def test_deleted_owner_message_still_suppresses_auto_reply(setup, monkeypatch, before_generation):
    client, sessions, fake = setup
    item, _row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True; integration.reply_delay_seconds = 0
        await session.commit()
    calls = []
    async def generate(*args):
        calls.append(True)
        return BusinessDecision('reply', 'must not send', None)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    fake.updates = [message(3, 'owner answer', message_id=50, sender=OWNER), {
        'update_id': 4, 'deleted_business_messages': {'business_connection_id': 'business-1',
        'chat': {'id': CUSTOMER, 'type': 'private'}, 'message_ids': [50]},
    }]
    if before_generation:
        await service.poll_once(item['id'], timeout=0)
    await service.auto_reply_once(item['id'])
    assert calls == ([] if before_generation else [True])
    assert not fake.sent
    async with sessions() as session:
        owner = (await session.execute(select(TelegramBusinessMessage).where(
            TelegramBusinessMessage.direction == 'owner'))).scalar_one()
        assert owner.deleted_at is not None and owner.text == ''


async def test_fast_poll_failure_does_not_abort_remaining_chats(setup, monkeypatch):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item['id'])
        integration.auto_reply = True; integration.reply_delay_seconds = 0
        # Telegram dates are whole seconds, so pin the order instead of racing the clock.
        (await session.get(TelegramBusinessMessage, row['id'])).sent_at = now()
        session.add(TelegramBusinessMessage(owner_id=integration.owner_id, integration_id=item['id'],
            business_connection_id='business-1', chat_id=333, telegram_message_id=8,
            sent_at=now()-timedelta(seconds=1), text='Other chat', direction='inbound'))
        await session.commit()
    calls = []
    async def generate(session, integration, msg):
        calls.append(msg.chat_id)
        return BusinessDecision('reply', 'answer', None)
    original = fake.get_updates
    async def once_unavailable(self, offset, timeout=20):
        if len(calls) == 1:
            raise TelegramError('network_error')
        return await original(self, offset, timeout)
    monkeypatch.setattr(telegram_ai, 'generate_business_draft', generate)
    monkeypatch.setattr(fake, 'get_updates', once_unavailable)
    await service.auto_reply_once(item['id'])
    assert calls == [CUSTOMER, 333]
    assert len(fake.sent) == 1 and fake.sent[0][0] == 333
    async with sessions() as session:
        assert (await session.get(TelegramBusinessMessage, row['id'])).draft_status == 'ready'


async def test_auto_reply_turns_on_without_instructions(setup):
    from app.ai.crypto import encrypt_secret
    from app.core.models import AIProvider, AIProviderSecret

    client, sessions, fake = setup
    item, _ = await seed_message(client, sessions, fake)
    async with sessions() as session:
        integration = await session.get(TelegramIntegration, item["id"])
        provider = AIProvider(owner_id=integration.owner_id, kind="openrouter", enabled=True,
                              model_policy_json={"default_model": "test-model"})
        session.add(provider)
        await session.flush()
        session.add(AIProviderSecret(provider_id=provider.id, owner_id=integration.owner_id,
                                     encrypted_value=encrypt_secret("synthetic-provider-secret")))
        integration.provider_id = provider.id
        await session.commit()
        provider_id = provider.id
    current = (await client.get(PREFIX + "/status")).json()
    assert current["instructions"] == ""
    response = await client.patch(PREFIX + "/settings", json={"version": current["version"], "auto_reply": True, "provider_id": provider_id, "instructions": ""})
    assert response.status_code == 200, response.text
    assert response.json()["auto_reply"] is True


@pytest.mark.asyncio
async def test_sticker_is_shown_drafted_and_sent_without_leaking_file_id(setup, monkeypatch):
    client, sessions, fake = setup
    _ = await seed_message(client, sessions, fake)
    update = message(3, message_id=8)
    update["business_message"].pop("text")
    update["business_message"]["sticker"] = {"file_id": "sticker-file-secret", "file_unique_id": "u", "emoji": "😂", "is_animated": False, "is_video": False}
    fake.updates = [update]
    assert (await client.post(PREFIX + "/sync")).status_code == 200
    rows = (await client.get(PREFIX + "/messages")).json()
    row = next(item for item in rows if item["telegram_message_id"] == 8)
    assert row["media"] == {"kind": "sticker", "file_size": None, "emoji": "😂", "animated": False}
    assert "sticker-file-secret" not in (await client.get(PREFIX + "/messages")).text

    async def generate(session, integration, target):
        return BusinessDecision("reply", None, None, {"file_id": "sticker-file-secret", "emoji": "😂"})
    monkeypatch.setattr(telegram_ai, "generate_business_draft", generate)
    drafted = await client.post(f"{PREFIX}/messages/{row['id']}/draft", json={"version": row["version"]})
    assert drafted.status_code == 200, drafted.text
    assert drafted.json()["draft_status"] == "ready" and drafted.json()["draft_sticker_emoji"] == "😂"
    assert "sticker-file-secret" not in drafted.text
    sent = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": drafted.json()["version"], "text": ""})
    assert sent.status_code == 200, sent.text
    assert fake.stickers == [(CUSTOMER, "sticker-file-secret", {"business_connection_id": "business-1"})] and not fake.sent
    again = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": sent.json()["version"], "text": ""})
    assert again.status_code == 200 and len(fake.stickers) == 1  # a repeat of the same sent draft never resends


@pytest.mark.asyncio
async def test_text_then_sticker_reply_stays_sent_when_sticker_fails(setup, monkeypatch):
    client, sessions, fake = setup
    _, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        obj.draft_sticker = '{"file_id":"sticker-file","emoji":null}'; obj.draft_text = "hi there"
        await session.commit()
    fake.sticker_error = TelegramError(500)
    result = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": row["version"], "text": "hi there"})
    assert result.status_code == 200, result.text
    assert result.json()["draft_status"] == "sent"
    assert fake.sent == [(CUSTOMER, "hi there", {"business_connection_id": "business-1"})]
    assert fake.stickers == [(CUSTOMER, "sticker-file", {"business_connection_id": "business-1"})]


@pytest.mark.asyncio
async def test_owner_edited_reply_drops_ai_sticker(setup):
    client, sessions, fake = setup
    _, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        obj.draft_sticker = '{"file_id":"sticker-file","emoji":null}'; obj.draft_text = "ai draft"
        await session.commit()
    result = await client.post(f"{PREFIX}/messages/{row['id']}/send", json={"version": row["version"], "text": "my own words"})
    assert result.status_code == 200, result.text
    assert fake.stickers == []


@pytest.mark.asyncio
async def test_clearing_messages_erases_draft_sticker(setup):
    client, sessions, fake = setup
    item, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        obj.draft_sticker = '{"file_id":"sticker-file","emoji":"😂"}'; obj.draft_status = "ready"
        await session.commit()
        await service.clear_messages(session, item["id"])
        await session.commit()
        obj = await session.get(TelegramBusinessMessage, row["id"])
        assert obj.draft_sticker is None and obj.draft_text is None


@pytest.mark.asyncio
async def test_seven_day_retention_erases_draft_sticker(setup):
    client, sessions, fake = setup
    _, row = await seed_message(client, sessions, fake)
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        obj.draft_sticker = '{"file_id":"sticker-file","emoji":"😂"}'; obj.sent_at = now() - timedelta(days=8)
        await session.commit()
    await service.connector_iteration()
    async with sessions() as session:
        obj = await session.get(TelegramBusinessMessage, row["id"])
        assert obj.deleted_at is not None and obj.draft_sticker is None


async def test_owner_message_to_bot_ignored_as_business_but_personal_and_other_chat_work(setup):
    from app.core.models import AIConversation
    from app.integrations.telegram_commands import command_iteration
    from app.integrations.telegram_models import TelegramBusinessCommand
    from test_telegram_personal import bound, ordinary

    _, sessions, fake, integration_id = await bound(setup)
    mirrored = message(1, '/new', sender=OWNER, message_id=101)
    mirrored['business_message']['chat']['id'] = 1  # ID returned by get_me for this bot.
    fake.updates = [mirrored]
    assert await service.poll_once(integration_id, timeout=0) == 1
    await command_iteration(integration_id)
    async with sessions() as db:
        assert not (await db.scalars(select(TelegramBusinessMessage))).all()
        assert not (await db.scalars(select(TelegramBusinessCommand))).all()
    assert not fake.sent

    fake.updates = [ordinary(2, '/new')]
    assert await service.poll_once(integration_id, timeout=0) == 1
    async with sessions() as db:
        item = await db.get(TelegramIntegration, integration_id)
        assert item.personal_conversation_id
        assert await db.get(AIConversation, item.personal_conversation_id)
    assert [entry[1] for entry in fake.sent] == ['Новая беседа начата.']

    fake.updates = [message(3), message(4, '/new', sender=OWNER, message_id=102)]
    assert await service.poll_once(integration_id, timeout=0) == 2
    async with sessions() as db:
        messages = (await db.scalars(select(TelegramBusinessMessage))).all()
        commands = (await db.scalars(select(TelegramBusinessCommand))).all()
        assert len(messages) == 2 and all(row.chat_id == CUSTOMER for row in messages)
        assert len(commands) == 1 and commands[0].kind == 'new' and commands[0].chat_id == CUSTOMER
    assert len(fake.sent) == 1


@pytest.mark.parametrize("saw_question", [True, False])
async def test_poll_fragmented_answers_and_new_request(setup, monkeypatch, saw_question):
    from app.ai import api as ai_api
    from app.ai.providers import HttpResponse

    client, sessions, fake = setup
    integration_id = (await connect(client))["id"]
    await set_bound(sessions, integration_id)
    await enable_test_auto_reply(sessions, integration_id, delay=90)
    captured = []
    responses = iter(['{"action":"no_reply","text":null,"owner_note":null}',
                      '{"action":"reply","text":"Yes, this reply is automated.","owner_note":null}'])

    async def post(self, url, *, headers, json):
        captured.append(json["messages"])
        return HttpResponse(200, {"choices": [{"message": {"content": next(responses)}}],
                                  "usage": {"prompt_tokens": 11, "completion_tokens": 7}})

    monkeypatch.setattr(ai_api.HttpxTransport, "post", post)
    timestamp = int(now().timestamp())
    question = message(5, "Is the mockup ready?", message_id=44, sender=OWNER)
    answer = message(7, "Almost", message_id=46)
    answer["business_message"]["reply_to_message"] = question["business_message"]
    first = [
        message(2, "Which item?", message_id=41, sender=OWNER),
        message(3, "What size?", message_id=42, sender=OWNER),
        message(4, "Which color?", message_id=43, sender=OWNER),
        question,
        message(6, "Medium", message_id=45),
    ]
    second = [answer, message(8, "Blue", message_id=47)]
    for update in [*first, *second]:
        update["business_message"]["date"] = timestamp
        update["business_message"]["chat"]["first_name"] = "Sample contact"
    if not saw_question:
        first.remove(question)  # Telegram supplies the older owner turn only inside the native reply.
    fake.updates = [{"update_id": 1, "business_connection": connection()}, *reversed(first)]
    assert await service.poll_once(integration_id, timeout=0) == len(first) + 1
    await service.auto_reply_once(integration_id)
    assert not captured
    fake.updates = list(reversed(second))
    assert await service.poll_once(integration_id, timeout=0) == 2
    after_delay = now() + timedelta(seconds=91)
    monkeypatch.setattr(service, "now", lambda: after_delay)
    await service.auto_reply_once(integration_id)
    assert len(captured) == 1
    dialogue = captured[0][-7:]
    assert [m["role"] for m in dialogue] == ["assistant"] * 4 + ["user"] * 3
    for turn, expected in zip(dialogue, [
        "[owner manual reply] Which item?", "[owner manual reply] What size?",
        "[owner manual reply] Which color?", "[owner manual reply] Is the mockup ready?",
        "Medium", '[reply_to_message_id=44; owner: "Is the mockup ready?"]\nAlmost', "Blue",
    ], strict=True):
        assert expected in turn["content"]
    assert [m for m in dialogue if "reply_to_message_id=" in m["content"]] == [dialogue[-2]]
    assert not fake.sent

    request = message(9, "Are you an automated responder?", message_id=48)
    request["business_message"]["date"] = timestamp
    request["business_message"]["reply_to_message"] = {"message_id": 2}
    fake.updates = [request]
    assert await service.poll_once(integration_id, timeout=0) == 1
    await service.auto_reply_once(integration_id)
    assert len(captured) == 2
    assert "[reply_to_message_id=2; target unavailable]\nAre you an automated responder?" in captured[1][-1]["content"]
    assert [sent[1] for sent in fake.sent] == ["Yes, this reply is automated."]


async def test_native_reply_cannot_restore_deleted_or_import_unrelated_owner_text(setup):
    client, sessions, fake = setup
    integration_id = (await connect(client))["id"]
    await set_bound(sessions, integration_id)
    original = message(2, "Removed owner question", message_id=20, sender=OWNER)["business_message"]
    deleted = {"update_id": 3, "deleted_business_messages": {
        "business_connection_id": "business-1", "chat": original["chat"], "message_ids": [20],
    }}
    fake.updates = [{"update_id": 1, "business_connection": connection()},
                    {"update_id": 2, "business_message": original}, deleted]
    quoted_messages = [
        original,
        {**original, "message_id": 21, "chat": {"id": 333, "type": "private"}},
        {**original, "message_id": 22, "business_connection_id": "another-connection"},
        {**original, "message_id": 23, "sender_business_bot": {"id": 555}},
        {**original, "message_id": 24, "date": int((now() - timedelta(days=8)).timestamp())},
        {**original, "message_id": 25, "forward_origin": {"type": "user"}},
    ]
    for index, quoted in enumerate(quoted_messages):
        answer = message(4 + index, "Confirmed", message_id=40 + index)
        answer["business_message"]["reply_to_message"] = quoted
        fake.updates.append(answer)
    assert await service.poll_once(integration_id, timeout=0) == len(fake.updates)
    async with sessions() as session:
        owners = (await session.scalars(select(TelegramBusinessMessage).where(
            TelegramBusinessMessage.direction == "owner",
        ))).all()
        assert len(owners) == 1 and owners[0].deleted_at and not owners[0].text
