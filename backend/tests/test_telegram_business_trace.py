"""Follow the actual Business reply button through a fresh Mini App request."""
import json

import pytest
from app.core.models import AIRun
from app.integrations import telegram_service as service
from app.integrations.telegram_models import (
    TelegramBusinessMessage,
    TelegramIntegration,
)
from sqlalchemy import select
from test_telegram_answer_trace import delivered_card
from test_telegram_business import CUSTOMER, OWNER, PREFIX, TOKEN, ingest, message
from test_telegram_chat_commands import configured

pytest_plugins = ("test_telegram_business",)


@pytest.mark.parametrize("mode", ["auto", "edited", "sticker", "no_reply"])
async def test_business_provider_delivery_card(setup, monkeypatch, mode):
    client, sessions, fake, integration_id, _, result = await configured(setup, monkeypatch)
    payload = {"action": "reply", "text": "A generated answer", "owner_note": None}
    if mode == "sticker":
        payload.update(text=None, sticker=1)
    elif mode == "no_reply":
        payload.update(action="no_reply", text=None)
    result.response.text = json.dumps(payload)
    async with sessions.begin() as db:
        item = await db.get(TelegramIntegration, integration_id)
        item.auto_reply = True
        item.reply_delay_seconds = 0
        source = await db.scalar(select(TelegramBusinessMessage))
        if mode == "sticker":
            source.media_metadata = json.dumps({"kind": "sticker", "file_id": "private-id", "emoji": "😃"})
        target = f"{PREFIX}/messages/{source.id}"
        version = source.version
    if mode == "edited":
        draft = await client.post(f"{target}/draft", json={"version": version})
        assert draft.status_code == 200, draft.text
        response = await client.post(f"{target}/send", json={"text": "owner edits", "version": draft.json()["version"]})
        assert response.status_code == 200, response.text
    else:
        await service.auto_reply_once(integration_id)
    async with sessions() as db:
        run = (await db.scalars(select(AIRun))).one()
    if mode in {"no_reply", "edited"}:
        if mode == "no_reply":
            assert not fake.sent and not fake.stickers
        else:
            assert fake.sent == [(CUSTOMER, "owner edits", {"business_connection_id": "business-1"})]
        await delivered_card(client, f"https://t.me/aelys_test_bot?startapp=run__{run.id}",
                             token=TOKEN, user_id=OWNER, status=404)
        return
    recipient, _, options = (fake.stickers if mode == "sticker" else fake.sent)[0]
    assert recipient == CUSTOMER
    button = options["reply_markup"]["inline_keyboard"][0][0]
    assert button["url"] == f"https://t.me/aelys_test_bot?startapp=run__{run.id}"
    card = await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER)
    assert card["answer"] == ("Стикер 😃" if mode == "sticker" else "A generated answer")
    assert card["question"] == "hello" and card["model"] == result.model
    assert "owner_note" not in str(card) and "private-id" not in str(card)
    await delivered_card(client, button["url"], token=TOKEN, user_id=CUSTOMER, status=401)
    if mode == "sticker":
        await ingest(sessions, integration_id, {"update_id": 10, "deleted_business_messages": {
            "business_connection_id": "business-1", "chat": {"id": CUSTOMER, "type": "private"},
            "message_ids": [501],
        }}, fake)
    else:
        await ingest(sessions, integration_id, message(10, "edited question", kind="edited_business_message"), fake)
    await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER, status=404)
