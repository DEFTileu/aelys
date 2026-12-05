import json
from types import SimpleNamespace

import pytest
from app.ai import api as ai_api
from app.ai.models import ProviderKind, Usage
from app.integrations import telegram_service as service
from sqlalchemy import select, text
from test_telegram_answer_trace import delivered_card
from test_telegram_business import OWNER, TOKEN
from test_telegram_personal import bound
from test_telegram_personal_dialogue import Service, provider

pytest_plugins = ("test_telegram_business",)


def group(update_id, body, *, room=-100123, sender=OWNER, edit=False, reply=None, topic=None):
    message = {
        "chat": {"id": room, "type": "supergroup"},
        "message_id": update_id, "from": {"id": sender, "first_name": "Участник", "is_bot": False},
        "text": body, "date": 1795622400,
    }
    if reply:
        message["reply_to_message"] = {"from": {"id": reply, "is_bot": True}, "message_id": 500}
    if topic:
        message.update(is_topic_message=True, message_thread_id=topic)
    return {"update_id": update_id, "edited_message" if edit else "message": message}


async def send_group_reply(self, chat_id, content, **kwargs):
    self.sent.append((chat_id, content, kwargs))
    return {"message_id": 500 + len(self.sent)}


async def test_group_uses_only_enabled_room_and_topic_history_to_answer_any_member(setup, monkeypatch):
    from app.integrations.telegram_group import group_iteration
    from app.integrations.telegram_models import TelegramGroupMessage

    client, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    monkeypatch.setattr(fake, "send_message", send_group_reply)
    model = Service()
    model.requests = []
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    fake.updates = [
        group(10, "До подключения"),
        group(11, "/aelys_enable@aelys_test_bot", room=-100456, sender=888),
        group(12, "Не подключено", room=-100456),
        group(13, "/aelys_enable@aelys_test_bot"),
        group(14, "Договорились встретиться вечером", sender=888, topic=10),
        group(15, "Детали другой темы", sender=888, topic=11),
        group(16, "@aelys_test_bot О чём договорились?", sender=777, topic=10),
    ]
    await service.poll_once(integration_id, timeout=0)
    await group_iteration(integration_id)
    await group_iteration(integration_id)

    assert len(model.requests) == 1
    messages, request = model.requests[0]
    assert "Договорились встретиться вечером" in "\n".join(m.content for m in messages if m.untrusted)
    assert "Детали другой темы" not in str(messages) and "Не подключено" not in str(messages)
    assert {tool["name"] for tool in request["tools"]} == {"get_weather", "get_exchange_rate", "read_group_history"}
    room, wire, options = fake.sent[-1]
    assert (room, wire, options["reply_to_message_id"], options["message_thread_id"]) == (
        -100123, "Ответ\n\nКак я ответил", 16, 10,
    )
    url = options["entities"][-1]["url"]
    card = await delivered_card(client, url, token=TOKEN, user_id=OWNER)
    assert (card["question"], card["answer"]) == ("@aelys_test_bot О чём договорились?", "Ответ")
    await delivered_card(client, url, token=TOKEN, user_id=777, status=401)
    assert (await client.get("/api/v1/ai/conversations")).json() == []
    async with sessions() as db:
        texts = set((await db.scalars(select(TelegramGroupMessage.body))).all())
        assert {"Договорились встретиться вечером", "Детали другой темы", "Ответ"} <= texts
        assert "До подключения" not in texts and "Не подключено" not in texts
        encrypted = await db.scalar(text("SELECT body FROM telegram_group_messages WHERE message_id = 14"))
        assert encrypted and "Договорились" not in encrypted
    edited = group(16, "@aelys_test_bot Новый вопрос", sender=777, topic=10, edit=True)
    edited["update_id"] = 17
    fake.updates = [edited]
    await service.poll_once(integration_id, timeout=0)
    await delivered_card(client, url, token=TOKEN, user_id=OWNER, status=404)


async def test_group_disable_erases_archive_and_blocks_later_messages(setup):
    from app.integrations.telegram_group import group_iteration
    from app.integrations.telegram_models import TelegramGroup, TelegramGroupMessage

    _, sessions, fake, integration_id = await bound(setup)
    fake.updates = [
        group(10, "/aelys_enable@aelys_test_bot"),
        group(11, "Сообщение группы"),
        group(12, "/aelys_disable@aelys_test_bot"),
        group(13, "После отключения"),
    ]
    await service.poll_once(integration_id, timeout=0)
    await group_iteration(integration_id)
    async with sessions() as db:
        assert (await db.scalars(select(TelegramGroup))).all() == []
        assert (await db.scalars(select(TelegramGroupMessage))).all() == []


async def test_group_reply_can_find_an_edited_message_outside_recent_context(setup, monkeypatch):
    from app.integrations.telegram_group import group_iteration

    client, sessions, fake, integration_id = await bound(setup)
    monkeypatch.setattr(fake, "send_message", send_group_reply)
    await provider(sessions, integration_id)

    class Model(Service):
        async def complete(self, _run_id, _request, messages, **kwargs):
            self.requests.append(messages)
            if len(self.requests) == 1:
                assert "Уточнённый адрес" not in str(messages)
                reply = SimpleNamespace(text="", tool_calls=({
                    "id": "read-history", "name": "read_group_history", "input": {"query": "Уточнённый адрес"},
                },))
            else:
                assert "Площадь Республики" in messages[-1].content and messages[-1].untrusted
                assert "Старая площадь" not in messages[-1].content
                reply = SimpleNamespace(text="Площадь Республики.", tool_calls=())
            return SimpleNamespace(provider=ProviderKind.CLAUDE, model="test", response=reply,
                                   usage=SimpleNamespace(usage=Usage(5, 2), estimated_cost=0))

    model = Model()
    model.requests = []
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    original = group(11, "Старая площадь", sender=888)
    edit = group(11, "Уточнённый адрес: Площадь Республики", sender=888, edit=True)
    edit["update_id"] = 35
    fake.updates = [
        group(10, "/aelys_enable@aelys_test_bot"), original,
        *(group(index, "Обычное сообщение", sender=888) for index in range(12, 35)),
        edit, group(36, "Где встречаемся?", sender=777, reply=1),
    ]
    await service.poll_once(integration_id, timeout=0)
    for _ in range(3):
        await group_iteration(integration_id)
    assert len(model.requests) == 2
    assert fake.sent[-1][:2] == (-100123, "Площадь Республики.\n\nКак я ответил")
    assert fake.sent[-1][2]["reply_to_message_id"] == 36
    card = await delivered_card(client, fake.sent[-1][2]["entities"][-1]["url"], token=TOKEN, user_id=OWNER)
    assert [(step["kind"], step["status"]) for step in card["steps"]] == [("read_group_history", "completed")]
    assert "Старая площадь" not in str(card)



@pytest.mark.parametrize("long_messages", [False, True])
async def test_group_can_read_one_hundred_messages_and_continue_from_cursor(setup, monkeypatch, long_messages):
    from app.ai.chat_history import MAX_PAGE_BYTES
    from app.integrations.telegram_group import group_iteration

    _, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)

    class Model(Service):
        async def complete(self, _run_id, _request, messages, **kwargs):
            self.requests.append(messages)
            step = len(self.requests)
            if step == 1:
                recent = json.loads(messages[-2].content)
                assert len(recent) == 18
                calls = ({"id": "history-1", "name": "read_group_history", "input": {"limit": 100}},)
            elif step == 2:
                assert messages[-1].untrusted
                page = json.loads(messages[-1].content)
                count = len(page["messages"])
                if long_messages:
                    assert 0 < count < 100
                    assert all(row["truncated"] for row in page["messages"])
                    assert len(json.dumps(page["messages"], ensure_ascii=False).encode("utf-8")) <= MAX_PAGE_BYTES
                else:
                    assert count == 100
                assert [row["id"] for row in page["messages"]] == list(range(135, 135 - count, -1))
                assert page["next_before_message_id"] == 136 - count
                calls = ({"id": "history-2", "name": "read_group_history",
                          "input": {"limit": 100, "before_message_id": page["next_before_message_id"]}},)
            else:
                page = json.loads(messages[-1].content)
                previous_page = json.loads(self.requests[-2][-1].content)
                start = previous_page["next_before_message_id"] - 1
                if long_messages:
                    count = len(page["messages"])
                    assert 0 < count < 100
                    assert [row["id"] for row in page["messages"]] == list(range(start, start - count, -1))
                    assert page["next_before_message_id"] == start - count + 1
                else:
                    assert [row["id"] for row in page["messages"]] == list(range(35, 10, -1))
                    assert page["next_before_message_id"] is None
                calls = ()
            return SimpleNamespace(
                provider=ProviderKind.CLAUDE, model="test",
                response=SimpleNamespace(text="" if calls else "История просмотрена.", tool_calls=calls),
                usage=SimpleNamespace(usage=Usage(5, 2), estimated_cost=0),
            )

    model = Model()
    model.requests = []
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    suffix = "я" * 1200 if long_messages else ""
    updates = [
        group(10, "/aelys_enable@aelys_test_bot"),
        *(group(index, f"Сообщение {index}{suffix}", sender=888, topic=10) for index in range(11, 136)),
        group(136, "Другая тема", sender=888, topic=20),
        group(137, "@aelys_test_bot Прочитай историю", sender=777, topic=10),
    ]
    for start in range(0, len(updates), 100):
        fake.updates = updates[start:start + 100]
        await service.poll_once(integration_id, timeout=0)
    await group_iteration(integration_id)
    await group_iteration(integration_id)
    assert len(model.requests) == 3
    assert fake.sent[-1][1] == "История просмотрена.\n\nКак я ответил"


async def test_failed_group_answer_carries_the_owner_trace_link(setup, monkeypatch):
    from app.ai.errors import ProviderError
    from app.integrations.telegram_group import group_iteration

    client, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    monkeypatch.setattr(fake, "send_message", send_group_reply)

    class FailingService(Service):
        async def complete(self, *args, **kwargs):
            raise ProviderError("opaque provider body", http_status=503)

    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: FailingService())
    fake.updates = [group(10, "/aelys_enable@aelys_test_bot"), group(11, "@aelys_test_bot Что нового?", sender=777)]
    await service.poll_once(integration_id, timeout=0)
    await group_iteration(integration_id)
    await group_iteration(integration_id)
    _, wire, options = fake.sent[-1]
    assert wire == "Не удалось получить ответ. Попробуй ещё раз.\n\nКак я ответил"
    card = await delivered_card(client, options["entities"][-1]["url"], token=TOKEN, user_id=OWNER)
    assert (card["status"], card["outcome"], card["channel"]) == ("failed", "failed", "Telegram Group")
    assert (card["question"], card["error"]["code"]) == ("@aelys_test_bot Что нового?", "PROVIDER_UPSTREAM_FAILED")
    assert card["provider_called"] is True and "opaque provider body" not in str(card)


async def test_blocked_group_mention_never_echoes_its_text(setup, monkeypatch):
    from app.ai.egress import ensure_safe_request
    from app.ai.models import ProviderRequest
    from app.integrations.telegram_group import group_iteration

    client, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    monkeypatch.setattr(fake, "send_message", send_group_reply)

    class EgressService(Service):
        last_provider_called = False  # the egress check runs before any HTTP request

        async def complete(self, run_id, request, messages, **kwargs):
            ensure_safe_request(ProviderRequest("test", messages))
            return await super().complete(run_id, request, messages, **kwargs)

    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: EgressService())
    email = "fixture.person@example.org"
    fake.updates = [group(10, "/aelys_enable@aelys_test_bot"), group(11, f"@aelys_test_bot напиши {email}", sender=777)]
    await service.poll_once(integration_id, timeout=0)
    await group_iteration(integration_id)
    await group_iteration(integration_id)
    _, wire, options = fake.sent[-1]
    assert wire.startswith("Не удалось получить ответ.") and email not in wire
    card = await delivered_card(client, options["entities"][-1]["url"], token=TOKEN, user_id=OWNER)
    # The delivered fallback notice is not an answer, so it never lifts redaction of the question.
    assert (card["status"], card["outcome"], card["answer"], card["question"]) == ("failed", "blocked", None, None)
    assert (card["provider_called"], card["error"]["sensitive_categories"]) == (False, ["email"])
    assert email not in json.dumps(card, ensure_ascii=False)
