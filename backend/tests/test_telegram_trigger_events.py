"""Exercise the real polling transaction with synthetic Bot API updates."""

import json
from datetime import timedelta

import pytest
from app.automation import hooks
from app.core.models import AutomationOutbox, AutomationRule, now
from app.integrations.telegram_models import (
    TelegramBusinessConnection,
    TelegramIntegration,
    TelegramUpdateReceipt,
)
from app.integrations.telegram_transport import TelegramError
from app.integrations.telegram_trigger_events import (
    EVENT_TEXT_LIMIT,
    MENTION,
    MESSAGE,
    telegram_event_source_is_current,
    telegram_event_text,
)
from sqlalchemy import select
from test_telegram_business import (
    CUSTOMER,
    OWNER,
    PREFIX,
    connect,
    connection,
    message,
    set_bound,
)

pytest_plugins = ("test_telegram_business",)
GROUP = -1001234


@pytest.fixture
async def source(setup, monkeypatch):
    client, sessions, fake = setup
    item = await connect(client)
    await set_bound(sessions, item["id"])

    async def leave_pending():
        pass

    monkeypatch.setattr(hooks, "deliver_pending", leave_pending)
    return client, sessions, fake, item["id"]


async def subscribe(db, item, kind, chat, *, share=False, **changes):
    fields = {
        "owner_id": item.owner_id,
        "name": kind,
        "trigger_kind": kind,
        "policy_ref": "personal_agent",
        "conditions_json": {"chat_id": chat},
        "actions_json": [
            {
                "kind": "run_personal_agent",
                "args": {
                    "instruction": "Summarize",
                    "include_event_text": share,
                },
            }
        ],
    }
    rule = AutomationRule(**(fields | changes))
    db.add(rule)
    await db.flush()
    return rule


def group(update_id, *, chat=GROUP, sender=CUSTOMER, text="hello", **fields):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": int(now().timestamp()),
            "chat": {"type": "supergroup", "id": chat},
            "from": {"id": sender, "is_bot": False},
            "text": text,
            **fields,
        },
    }


async def sync(client, fake, updates):
    fake.updates = updates
    response = await client.post(PREFIX + "/sync")
    assert response.status_code == 200, response.text
    await hooks.wait_for_automations()
    assert not fake.sent


async def test_scoped_message_and_entity_mention_with_replay_and_revocation(source):
    client, sessions, fake, item_id = source
    async with sessions() as db:
        item = await db.get(TelegramIntegration, item_id)
        plain = await subscribe(db, item, MESSAGE, GROUP)
        mention = await subscribe(db, item, MENTION, GROUP, share=True)
        await db.commit()
    username = "@AELYS_TEST_BOT"
    content = "😀 " + username + " private" * 200
    update = group(1, text=content, entities=[{"type": "mention", "offset": 3, "length": len(username)}])
    await sync(client, fake, [update, dict(update, update_id=2), group(3, chat=-9)])
    async with sessions() as db:
        rows = (await db.scalars(select(AutomationOutbox))).all()
        assert len(rows) == 2
        payloads = {row.kind: row.payload for row in rows}
        assert await telegram_event_source_is_current(db, plain, payloads[MESSAGE])
        assert telegram_event_text(plain, payloads[MESSAGE]) is None
        assert "encrypted_text" not in payloads[MESSAGE]
        assert "private" not in json.dumps(payloads)
        assert await telegram_event_source_is_current(db, mention, payloads[MENTION])
        assert telegram_event_text(mention, payloads[MENTION]) == content[:EVENT_TEXT_LIMIT]
        later = await subscribe(db, await db.get(TelegramIntegration, item_id), MENTION, GROUP, share=True)
        assert not await telegram_event_source_is_current(db, later, payloads[MENTION])
        item = await db.get(TelegramIntegration, item_id)
        item.encrypted_token = "rotated"
        await db.flush()
        assert not await telegram_event_source_is_current(db, mention, payloads[MENTION])


async def test_only_native_top_level_mentions_in_explicitly_subscribed_chat(source):
    client, sessions, fake, item_id = source
    async with sessions() as db:
        item = await db.get(TelegramIntegration, item_id)
        await subscribe(db, item, MENTION, GROUP)
        for options in (
            {"conditions_json": {}},
            {"enabled": False},
            {"conditions_json": {"chat_id": str(GROUP)}},
            {"actions_json": [{"kind": "create_note"}]},
            {"policy_ref": "default"},
        ):
            await subscribe(db, item, MESSAGE, GROUP, **options)
        await db.commit()
    entity = {"type": "text_mention", "offset": 0, "length": 1, "user": {"id": OWNER}}
    await sync(
        client,
        fake,
        [
            group(1, text="@aelys_test_bot"),
            group(2, reply_to_message={"text": "x", "entities": [entity]}),
            group(3, entities=[entity], forward_origin={"type": "user"}),
            group(4, sender=OWNER, entities=[entity]),
            group(5, entities=[entity], **{"from": {"id": 3, "is_bot": True}}),
            group(6, entities=[dict(entity, user={"id": 782})]),
            group(7, entities=[dict(entity, offset=99)]),
            group(8, entities=[entity]),
        ],
    )
    async with sessions() as db:
        row = (await db.scalars(select(AutomationOutbox))).one()
        assert row.kind == MENTION and row.payload["chat_id"] == GROUP


async def test_business_contact_trigger_and_disconnected_source(source):
    client, sessions, fake, item_id = source
    async with sessions() as db:
        rule = await subscribe(db, await db.get(TelegramIntegration, item_id), MESSAGE, CUSTOMER, share=True)
        await db.commit()
    await sync(
        client,
        fake,
        [
            {"update_id": 1, "business_connection": connection()},
            message(2),
            message(3),
            message(4, kind="edited_business_message", message_id=9),
            message(5, sender=OWNER, message_id=10),
        ],
    )
    async with sessions() as db:
        row = (await db.scalars(select(AutomationOutbox))).one()
        assert telegram_event_text(rule, row.payload) == "hello"
        assert await telegram_event_source_is_current(db, rule, row.payload)
        original = await db.get(TelegramBusinessConnection, row.payload["connection_id"])
        original.enabled = False
        await db.flush()
        assert not await telegram_event_source_is_current(db, rule, row.payload)


def addressed(update_id, text, *, kind="mention", chat=GROUP):
    return group(update_id, chat=chat, text="😀 " + text, entities=[{"type": kind, "offset": 3, "length": len(text)}])


async def test_owner_usernames_are_verified_once_per_poll(source, monkeypatch):
    client, sessions, fake, item_id = source
    async with sessions() as db:
        rule = await subscribe(db, await db.get(TelegramIntegration, item_id), MENTION, GROUP, share=True)
        await db.commit()
    calls = []

    async def get_chat(self, user_id):
        calls.append(user_id)
        return {"id": OWNER, "type": "private", "username": "Owner", "active_usernames": ["alias"]}

    monkeypatch.setattr(fake, "get_private_chat", get_chat, raising=False)
    await sync(client, fake, [addressed(1, "@OWNER"), addressed(2, "@Alias"), addressed(3, "@other")])
    assert calls == [OWNER]
    async with sessions() as db:
        rows = (await db.scalars(select(AutomationOutbox))).all()
        assert sorted(telegram_event_text(rule, row.payload) for row in rows) == ["😀 @Alias", "😀 @OWNER"]


async def test_native_commands_require_our_bot_and_skip_owner_lookup(source):
    client, sessions, fake, item_id = source
    async with sessions() as db:
        rule = await subscribe(db, await db.get(TelegramIntegration, item_id), MENTION, GROUP, share=True)
        await db.commit()
    await sync(client, fake, [
        addressed(1, "/ask@AELYS_TEST_BOT", kind="bot_command"),
        addressed(2, "/ask@other_bot", kind="bot_command"),
        addressed(3, "/ask", kind="bot_command"),
        group(4, text="/ask@aelys_test_bot"),
        addressed(5, "@owner", chat=-99),
    ])
    async with sessions() as db:
        row = (await db.scalars(select(AutomationOutbox))).one()
        assert telegram_event_text(rule, row.payload) == "😀 /ask@AELYS_TEST_BOT"


@pytest.mark.parametrize("case", ["wrong_id", "wrong_type", "missing", "disabled_rule", "unbound"])
async def test_unverified_owner_names_do_not_grant_mentions(source, monkeypatch, case):
    client, sessions, fake, item_id = source
    async with sessions() as db:
        item = await db.get(TelegramIntegration, item_id)
        await subscribe(db, item, MESSAGE, GROUP)
        await subscribe(db, item, MENTION, GROUP, enabled=case != "disabled_rule")
        if case == "unbound":
            item.owner_telegram_id = None
        await db.commit()
    calls = []

    async def get_chat(self, user_id):
        calls.append(user_id)
        if case == "missing":
            raise TelegramError(400)
        return {
            "id": CUSTOMER if case == "wrong_id" else OWNER,
            "type": "group" if case == "wrong_type" else "private",
            "username": "owner",
        }

    monkeypatch.setattr(fake, "get_private_chat", get_chat, raising=False)
    await sync(client, fake, [addressed(1, "@owner")])
    assert calls == ([] if case in ("disabled_rule", "unbound") else [OWNER])
    async with sessions() as db:
        assert list(await db.scalars(select(AutomationOutbox.kind))) == ([] if case == "unbound" else [MESSAGE])


async def test_mixed_entities_isolate_grants_by_target(source):
    client, sessions, fake, item_id = source
    async with sessions() as db:
        item = await db.get_one(TelegramIntegration, item_id)
        generic = await subscribe(db, item, MENTION, GROUP)
        owner = await subscribe(db, item, MENTION, GROUP, share=True,
                                conditions_json={"chat_id": GROUP, "mention_target": "owner"})
        bot = await subscribe(db, item, MENTION, GROUP,
                              conditions_json={"chat_id": GROUP, "mention_target": "bot"})
        await db.commit()
    update = group(1, text="you /help@aelys_test_bot", entities=[
        {"type": "text_mention", "offset": 0, "length": 3, "user": {"id": OWNER}},
        {"type": "bot_command", "offset": 4, "length": 20},
    ])
    await sync(client, fake, [update, dict(update, update_id=2)])
    async with sessions() as db:
        rows = (await db.scalars(select(AutomationOutbox))).all()
        assert len(rows) == 3
        for row in rows:
            target = row.payload.get("mention_target")
            rule = {None: generic, "owner": owner, "bot": bot}[target]
            assert row.payload["rule_versions"] == {rule.id: rule.version}
            assert await telegram_event_source_is_current(db, rule, row.payload)
            assert ("encrypted_text" in row.payload) == (rule.id == owner.id)


@pytest.mark.parametrize("code", ["network_error", "timeout", 429, 502])
async def test_transient_resolution_replays_update_atomically(source, monkeypatch, code):
    client, sessions, fake, item_id = source
    async with sessions() as db:
        item = await db.get_one(TelegramIntegration, item_id)
        await subscribe(db, item, MENTION, GROUP, conditions_json={"chat_id": GROUP, "mention_target": "owner"})
        await subscribe(db, item, MESSAGE, GROUP)
        await db.commit()

    attempts = []

    async def get_chat(self, user_id):
        attempts.append(user_id)
        if len(attempts) == 1:
            raise TelegramError(code, 50 if code == 429 else None)
        return {"id": OWNER, "type": "private", "username": "owner"}

    monkeypatch.setattr(fake, "get_private_chat", get_chat, raising=False)
    update = addressed(2, "@owner")
    fake.updates = [group(1), update]
    before = now()
    assert (await client.post(PREFIX + "/sync")).status_code == 503
    async with sessions() as db:
        item = await db.get_one(TelegramIntegration, item_id)
        assert item.last_update_id == 1 and await db.get(TelegramUpdateReceipt, (item_id, 2)) is None
        assert list(await db.scalars(select(AutomationOutbox.kind))) == [MESSAGE]
        if code == 429:
            from app.integrations.telegram_service import utc
            assert utc(item.lease_expires_at) >= before + timedelta(seconds=50)
            item.lease_expires_at = before
            await db.commit()
    await sync(client, fake, [update, dict(update, update_id=3)])
    assert attempts == [OWNER, OWNER]
    async with sessions() as db:
        assert sorted(await db.scalars(select(AutomationOutbox.kind))) == sorted([MESSAGE, MESSAGE, MENTION])
        assert await db.get(TelegramUpdateReceipt, (item_id, 2))


async def test_enabled_group_mention_queues_group_reply_and_agent_event(source):
    from app.integrations.telegram_models import TelegramGroupMessage
    from app.integrations.telegram_service import poll_once

    _, sessions, fake, item_id = source
    async with sessions() as db:
        await subscribe(db, await db.get_one(TelegramIntegration, item_id), MENTION, GROUP)
        await db.commit()
    mention = '@aelys_test_bot'
    fake.updates = [
        group(1, sender=OWNER, text='/aelys_enable'),
        group(2, text=mention, entities=[{'type': 'mention', 'offset': 0, 'length': len(mention)}]),
    ]
    assert await poll_once(item_id, timeout=0) == 2
    async with sessions() as db:
        reply = await db.scalar(select(TelegramGroupMessage).where(TelegramGroupMessage.message_id == 2))
        assert reply is not None and reply.reply_state == 'queued'
        assert (await db.scalars(select(AutomationOutbox.kind))).all() == [MENTION]
