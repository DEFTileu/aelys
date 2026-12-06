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
    if mode == "no_reply":
        assert not fake.sent and not fake.stickers
        card = await delivered_card(client, f"https://t.me/aelys_test_bot?startapp=run__{run.id}",
                                    token=TOKEN, user_id=OWNER)
        assert (card["outcome"], card["provider_called"], card["answer"], card["question"]) == (
            "no_reply", True, None, "hello")
        assert card["outcome_note"] is None and card["chat_title"]
        return
    if mode == "edited":
        # The owner's own text replaced the draft, so the run no longer certifies any message.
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


PRIVATE = "must-never-appear-in-business-trace"
PHONE = "+7 (701) 555-12-34"


async def harness(client, sessions, fake, monkeypatch, texts, *, instructions=PRIVATE, decision=None, first_media=None):
    """Real AI harness: only the HTTP post is replaced, so egress checks run as in production."""
    from app.ai import api as ai_api
    from app.ai.providers import HttpResponse
    from test_telegram_business import (
        connect,
        connection,
        enable_test_auto_reply,
        set_bound,
    )

    item = await connect(client)
    await set_bound(sessions, item["id"])
    fake.updates = [{"update_id": 1, "business_connection": connection()},
                    *(message(index + 2, text, message_id=index + 6) for index, text in enumerate(texts))]
    assert (await client.post(PREFIX + "/sync")).status_code == 200
    await enable_test_auto_reply(sessions, item["id"], delay=0)
    async with sessions.begin() as db:
        (await db.get(TelegramIntegration, item["id"])).instructions = instructions
        if first_media:
            first = await db.scalar(select(TelegramBusinessMessage).order_by(TelegramBusinessMessage.telegram_message_id))
            first.media_metadata = json.dumps(first_media)
    requests = []

    async def post(self, url, *, headers, json):
        requests.append(json)
        return HttpResponse(200, {"id": "response", "choices": [{"message": {"content": decision}}],
                                  "usage": {"prompt_tokens": 11, "completion_tokens": 7}})

    monkeypatch.setattr(ai_api.HttpxTransport, "post", post)
    await service.auto_reply_once(item["id"])
    return requests


@pytest.mark.parametrize("where,source", [("incoming", "incoming_message"), ("history", "chat_history"),
                                          ("instructions", "instructions")])
async def test_blocked_auto_reply_opens_a_safe_card_from_the_owner_notice(setup, monkeypatch, where, source):
    client, sessions, fake = setup
    texts = [f"мой номер {PHONE}", "hello"] if where == "history" else [f"позвони {PHONE}" if where == "incoming" else "hello"]
    instructions = f"Мой телефон {PHONE}. {PRIVATE}" if where == "instructions" else PRIVATE
    requests = await harness(client, sessions, fake, monkeypatch, texts, instructions=instructions)
    assert requests == []
    owner, text, options = fake.sent[-1]
    assert owner == OWNER and text.startswith("Автоответчик Telegram · Customer\n") and "SENSITIVE_DATA_BLOCKED" in text
    button, = options["reply_markup"]["inline_keyboard"][0]
    async with sessions() as db:
        run = (await db.scalars(select(AIRun))).one()
        source_row = await db.scalar(select(TelegramBusinessMessage).where(TelegramBusinessMessage.draft_run_id == run.id))
    assert button == {"text": "Как я ответил", "url": f"https://t.me/aelys_test_bot?startapp=run__{run.id}"}
    assert (run.status, source_row.draft_status) == ("failed", "failed")
    card = await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER)
    assert (card["status"], card["outcome"], card["provider_called"]) == ("failed", "blocked", False)
    assert (card["channel"], card["chat_title"], card["provider"], card["model"]) == (
        "Telegram Business", "Customer", "openrouter", "test-model")
    assert card["error"]["code"] == "SENSITIVE_DATA_BLOCKED"
    assert (card["error"]["sensitive_categories"], card["error"]["sensitive_sources"]) == (["phone"], [source])
    assert card["question"] == (None if where == "incoming" else "hello") and card["answer"] is None
    raw = json.dumps(card, ensure_ascii=False)
    assert "555-12-34" not in raw and PRIVATE not in raw and "owner_note" not in raw
    await delivered_card(client, button["url"], token=TOKEN, user_id=CUSTOMER, status=401)
    await ingest(sessions, source_row.integration_id,
                 message(20, "edited", kind="edited_business_message", message_id=source_row.telegram_message_id), fake)
    await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER, status=404)


async def test_handoff_notice_and_card_show_the_note_without_media_ids(setup, monkeypatch):
    client, sessions, fake = setup
    decision = json.dumps({"action": "handoff", "text": None, "owner_note": "Клиент просит перезвонить"})
    requests = await harness(client, sessions, fake, monkeypatch, ["hello"], decision=decision)
    assert len(requests) == 1
    owner, text, options = fake.sent[-1]
    assert owner == OWNER and text == "Customer\nКлиент просит перезвонить"
    button, = options["reply_markup"]["inline_keyboard"][0]
    card = await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER)
    assert (card["outcome"], card["provider_called"], card["outcome_note"], card["error"]) == (
        "handoff", True, "Клиент просит перезвонить", None)
    assert card["usage"]["input_tokens"] == 11 and PRIVATE not in json.dumps(card, ensure_ascii=False)


async def test_local_media_handoff_never_reaches_provider_and_hides_file_id(setup, monkeypatch):
    client, sessions, fake = setup
    requests = await harness(client, sessions, fake, monkeypatch, ["voice caption", "hello"],
                             first_media={"kind": "voice", "file_id": "private-file-id"})
    assert requests == []
    owner, text, options = fake.sent[-1]
    assert owner == OWNER and "голосовое" in text
    button, = options["reply_markup"]["inline_keyboard"][0]
    card = await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER)
    assert (card["outcome"], card["provider_called"], card["status"]) == ("handoff", False, "completed")
    assert "голосовое" in card["outcome_note"] and card["error"] is None
    raw = json.dumps(card, ensure_ascii=False)
    assert "private-file-id" not in raw and PRIVATE not in raw


async def test_provider_key_in_a_business_message_never_reaches_the_trace(setup, monkeypatch):
    from app.ai.crypto import encrypt_secret
    from app.core.models import AIProviderSecret

    client, sessions, fake = setup
    key = "synthetic-provider-secret"
    requests = await harness(client, sessions, fake, monkeypatch, [f"мой ключ {key}"])
    assert requests == []
    owner, text, options = fake.sent[-1]
    assert owner == OWNER and key not in text
    button, = options["reply_markup"]["inline_keyboard"][0]
    card = await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER)
    assert (card["outcome"], card["provider_called"], card["question"], card["answer"]) == ("blocked", False, None, None)
    assert (card["error"]["sensitive_categories"], card["error"]["sensitive_sources"]) == (
        ["known_secret"], ["incoming_message"])
    assert key not in json.dumps(card, ensure_ascii=False)
    # After a rotation no reading-time check knows the old key, so it must stay withheld by category.
    async with sessions.begin() as db:
        (await db.scalar(select(AIProviderSecret))).encrypted_value = encrypt_secret("rotated-provider-secret")
    card = await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER)
    assert card["question"] is None and key not in json.dumps(card, ensure_ascii=False)


async def test_provider_key_in_question_stays_withheld_when_instructions_also_trigger_block(setup, monkeypatch):
    from app.ai.crypto import encrypt_secret
    from app.core.models import AIProviderSecret

    client, sessions, fake = setup
    key = "synthetic-provider-secret"
    requests = await harness(client, sessions, fake, monkeypatch, [f"мой ключ {key}"], instructions=f"Телефон {PHONE}")
    assert requests == []
    button, = fake.sent[-1][2]["reply_markup"]["inline_keyboard"][0]
    card = await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER)
    assert (card["outcome"], card["provider_called"], card["question"], card["answer"]) == ("blocked", False, None, None)
    assert (card["error"]["sensitive_categories"], card["error"]["sensitive_sources"]) == (
        ["known_secret", "phone"], ["incoming_message", "instructions"])
    assert key not in json.dumps(card, ensure_ascii=False)
    assert "555-12-34" not in json.dumps(card, ensure_ascii=False)
    async with sessions.begin() as db:
        (await db.scalar(select(AIProviderSecret))).encrypted_value = encrypt_secret("rotated-provider-secret")
    card = await delivered_card(client, button["url"], token=TOKEN, user_id=OWNER)
    assert card["question"] is None and key not in json.dumps(card, ensure_ascii=False)


async def test_stale_business_draft_marks_run_failed_with_reason_and_preserves_usage(setup, monkeypatch):
    client, sessions, fake = setup
    decision = json.dumps({"action": "reply", "text": "A generated answer", "owner_note": None})
    original = service.check_automatic_reply_current

    async def stale_after_generation(db, item, msg):
        if msg.draft_status == "generating":
            raise service.error(409, "NEWER_MESSAGE_EXISTS", "Есть более новое входящее сообщение.")
        await original(db, item, msg)

    monkeypatch.setattr(service, "check_automatic_reply_current", stale_after_generation)
    requests = await harness(client, sessions, fake, monkeypatch, ["hello"], decision=decision)
    assert len(requests) == 1
    async with sessions() as db:
        source = (await db.scalars(select(TelegramBusinessMessage))).one()
        run = await db.get(AIRun, source.draft_run_id)
    assert (source.draft_status, source.draft_error_code) == ("failed", "NEWER_MESSAGE_EXISTS")
    assert run is not None and run.status == "failed" and run.token_counts == {"input": 11, "output": 7}
    card = await delivered_card(client, f"https://t.me/aelys_test_bot?startapp=run__{run.id}",
                                token=TOKEN, user_id=OWNER)
    assert (card["status"], card["outcome"], card["provider_called"], card["answer"]) == ("failed", "failed", True, None)
    assert card["error"]["code"] == "NEWER_MESSAGE_EXISTS"
    assert card["usage"]["input_tokens"] == 11


@pytest.mark.parametrize("change", ["edit", "revert", "media", "delete"])
async def test_failure_link_survives_a_manual_retry_until_the_question_changes(setup, monkeypatch, change):
    client, sessions, fake = setup
    decision = json.dumps({"action": "reply", "text": "A generated answer", "owner_note": None})
    requests = await harness(client, sessions, fake, monkeypatch, ["hello"], instructions=f"Телефон {PHONE}",
                             decision=decision)
    assert requests == []
    first, = fake.sent[-1][2]["reply_markup"]["inline_keyboard"][0]
    first_run = first["url"].rsplit("run__", 1)[1]
    async with sessions.begin() as db:
        item = (await db.scalars(select(TelegramIntegration))).one()
        item.instructions = PRIVATE
        source = await db.scalar(select(TelegramBusinessMessage).where(TelegramBusinessMessage.draft_run_id == first_run))
    retry = await client.post(f"{PREFIX}/messages/{source.id}/draft", json={"version": source.version})
    assert retry.status_code == 200, retry.text
    async with sessions() as db:
        relinked = await db.get(TelegramBusinessMessage, source.id)
    assert len(requests) == 1 and relinked.draft_status == "ready" and relinked.draft_run_id not in {None, first_run}
    card = await delivered_card(client, first["url"], token=TOKEN, user_id=OWNER)
    assert (card["status"], card["outcome"], card["question"], card["answer"]) == ("failed", "blocked", "hello", None)
    assert "555-12-34" not in json.dumps(card, ensure_ascii=False)
    if change == "edit":
        await ingest(sessions, item.id, message(20, "edited", kind="edited_business_message",
                                                message_id=source.telegram_message_id), fake)
    elif change == "revert":
        await ingest(sessions, item.id, message(20, "edited", kind="edited_business_message",
                                                message_id=source.telegram_message_id), fake)
        await ingest(sessions, item.id, message(21, "hello", kind="edited_business_message",
                                                message_id=source.telegram_message_id), fake)
    elif change == "media":
        media_edit = message(20, "hello", kind="edited_business_message", message_id=source.telegram_message_id)
        media_edit["edited_business_message"]["caption"] = media_edit["edited_business_message"].pop("text")
        media_edit["edited_business_message"]["photo"] = [{"file_id": "new-photo", "file_unique_id": "p2", "width": 10, "height": 10}]
        await ingest(sessions, item.id, media_edit, fake)
    else:
        await ingest(sessions, item.id, {"update_id": 20, "deleted_business_messages": {
            "business_connection_id": "business-1", "chat": {"id": CUSTOMER, "type": "private"},
            "message_ids": [source.telegram_message_id]}}, fake)
    await delivered_card(client, first["url"], token=TOKEN, user_id=OWNER, status=404)
