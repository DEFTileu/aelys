import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.ai import api as ai_api
from app.ai.models import Capability, ProviderKind, Usage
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
    assert {tool["name"] for tool in request["tools"]} == {
        "get_weather", "get_exchange_rate", "read_group_history", "web_search", "send_group_photo",
        "find_web_photo", "send_web_photo",
    }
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


# --- Photos, reply chains, deep search, web search and atomic delivery ---

BOT = 1
VISION = SimpleNamespace(model="test", enabled=True, privacy_classes={"personal"},
                         capabilities=frozenset({Capability.TOOL_CALLING, Capability.IMAGES}))


def msg(message_id, body="", *, room=-100123, sender=888, topic=None, reply_to=None, reply_from=888,
        photo=False, edit=False, update_id=None, username=None, extra=None):
    message = {"chat": {"id": room, "type": "supergroup"}, "message_id": message_id, "date": 1795622400,
               "from": {"id": sender, "first_name": "Участник", "is_bot": False}}
    if username:
        message["from"].update(first_name="Анна", last_name="Петрова", username=username)
    if body:
        message["caption" if photo else "text"] = body
    if photo:
        message["photo"] = [{"file_id": f"thumb_{message_id}", "width": 90, "height": 90, "file_size": 900},
                            {"file_id": f"photo_{message_id}", "width": 800, "height": 600, "file_size": 50_000}]
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to, "from": {"id": reply_from, "is_bot": reply_from == BOT}}
    if topic:
        message.update(is_topic_message=True, message_thread_id=topic)
    message.update(extra or {})
    return {"update_id": update_id or message_id, "edited_message" if edit else "message": message}


def reply(text="", calls=(), cost=0, usage=(5, 2)):
    return SimpleNamespace(provider=ProviderKind.CLAUDE, model="test",
                           response=SimpleNamespace(text=text, tool_calls=tuple(calls)),
                           usage=SimpleNamespace(usage=Usage(*usage), estimated_cost=Decimal(cost)))


def call(name, call_id, **arguments):
    return {"id": call_id, "name": name, "input": arguments}


class Scripted(Service):
    """Main steps follow the script; nested search and vision calls are answered separately."""

    def __init__(self, *steps, images=False, search_cost=0, vision_cost=0):
        self.steps, self.main, self.nested = list(steps), [], []
        self.search_cost, self.vision_cost = search_cost, vision_cost
        if images:
            self.models = (VISION,)

    async def complete(self, _run_id, request, messages, **kwargs):
        if "web_search" in kwargs:
            self.nested.append((messages, request, kwargs))
            if kwargs["web_search"]:
                response = SimpleNamespace(
                    text="Найдено: https://news.example/a и https://evil.example/x", tool_calls=(), search_used=True,
                    sources=("https://news.example/a",),
                    source_details=(SimpleNamespace(url="https://news.example/a", title="Новости"),),
                )
                return SimpleNamespace(provider=ProviderKind.CLAUDE, model="test", response=response,
                                       usage=SimpleNamespace(usage=Usage(3, 1), estimated_cost=Decimal(self.search_cost)))
            return reply("На фото кот.", cost=self.vision_cost, usage=(7, 3))
        self.main.append((messages, request, kwargs))
        step = self.steps.pop(0)
        return step(messages) if callable(step) else step


async def send_photo(self, chat_id, photo, **kwargs):
    self.photos.append((chat_id, photo, kwargs))
    if self.photo_error:
        raise self.photo_error
    return {"message_id": 900 + len(self.photos)}


@pytest.fixture
def photos(setup, monkeypatch):
    from app.integrations import telegram_group, telegram_group_media

    fake = setup[2]
    monkeypatch.setattr(fake, "send_message", send_group_reply)
    monkeypatch.setattr(fake, "send_photo", send_photo, raising=False)
    monkeypatch.setattr(fake, "photos", [], raising=False)
    monkeypatch.setattr(fake, "photo_error", None, raising=False)
    downloads = []

    async def download(item, ref, **kwargs):
        downloads.append(ref.file_id)
        return b"\xff\xd8\xff" + ref.file_id.encode(), "image/jpeg"

    monkeypatch.setattr(telegram_group_media, "download_group_photo", download)
    monkeypatch.setattr(telegram_group, "download_group_photo", download)
    return downloads


async def start(setup, monkeypatch, model, updates, *, encrypted_serper_key=None):
    from app.integrations.telegram_group import group_iteration
    from app.integrations.telegram_models import TelegramIntegration

    client, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    if encrypted_serper_key:
        async with sessions() as db:
            (await db.get(TelegramIntegration, integration_id)).encrypted_serper_api_key = encrypted_serper_key
            await db.commit()
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    fake.updates = [msg(1, "/aelys_enable@aelys_test_bot", sender=OWNER), *updates]
    await service.poll_once(integration_id, timeout=0)
    while await group_iteration(integration_id):
        pass
    del fake.sent[0]  # the enable notice
    return client, sessions, fake, integration_id


async def rows(sessions):
    from app.integrations.telegram_models import TelegramGroupMessage

    async with sessions() as db:
        return {row.message_id: row for row in (await db.scalars(select(TelegramGroupMessage))).all()}


async def test_photo_only_reply_to_bot_is_archived_encrypted_and_traced_without_vision(setup, monkeypatch, photos):
    model = Scripted(reply("Вижу фото."))
    client, sessions, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, photo=True, sender=777, reply_to=500, reply_from=BOT),
        msg(12, photo=True, sender=777),  # neither addressed nor a reply: archived only
    ])
    assert photos == [] and len(model.main) == 1
    messages, request, _ = model.main[0]
    assert messages[-2].media == () and Capability.IMAGES not in request.required_capabilities
    assert messages[-1].content == "Посмотри на фото и ответь.\n\n(К запросу приложено фото id=11; просмотр недоступен.)"
    saved = await rows(sessions)
    assert (saved[11].media_kind, saved[11].reply_state, saved[12].reply_state) == ("photo", "sent", "none")
    assert json.loads(saved[11].media_metadata)["file_id"] == "photo_11"
    async with sessions() as db:
        raw = await db.scalar(text("SELECT media_metadata FROM telegram_group_messages WHERE message_id = 11"))
    assert raw and "photo_11" not in raw
    card = await delivered_card(client, fake.sent[-1][2]["entities"][-1]["url"], token=TOKEN, user_id=OWNER)
    assert (card["question"], card["answer"]) == ("[фото]", "Вижу фото.")


async def test_captioned_photo_mention_attaches_image_for_a_vision_model(setup, monkeypatch, photos):
    model = Scripted(reply("Кот."), images=True)
    await start(setup, monkeypatch, model, [msg(11, "@aelys_test_bot кто это?", photo=True, sender=777)])
    assert photos == ["photo_11"]
    messages, request, _ = model.main[0]
    assert [media.mime_type for media in messages[-2].media] == ["image/jpeg"] and messages[-2].untrusted
    assert Capability.IMAGES in request.required_capabilities
    assert messages[-1].content.startswith("кто это?") and "id=11" in messages[-1].content
    assert "просмотр недоступен" not in messages[-1].content


@pytest.mark.parametrize("case", ["archived", "cross-topic", "cross-group", "future", "unarchived"])
async def test_reply_to_member_photo_attaches_only_an_archived_in_scope_photo(setup, monkeypatch, photos, case):
    target = {"archived": 11, "cross-topic": 12, "cross-group": 13, "future": 40, "unarchived": 14}[case]
    extra = {"reply_to_message": {"message_id": 14, "from": {"id": 888, "is_bot": False},
                                  "photo": [{"file_id": "raw_payload_photo", "width": 10, "height": 10}]}}
    updates = [
        msg(11, photo=True, topic=10),
        msg(12, photo=True, topic=11),
        msg(2, "/aelys_enable@aelys_test_bot", room=-100999, sender=OWNER),
        msg(13, photo=True, room=-100999, topic=10),
        msg(40, photo=True, topic=10),
        msg(30, "@aelys_test_bot что на фото?", sender=777, topic=10, reply_to=target,
            extra=extra if case == "unarchived" else None),
    ]
    model = Scripted(reply("Ответ"), images=True)
    await start(setup, monkeypatch, model, updates)
    assert photos == (["photo_11"] if case == "archived" else [])
    messages = model.main[0][0]
    assert len(messages[-2].media) == (case == "archived")
    assert "raw_payload_photo" not in str(messages)


async def test_reply_chain_hydrates_four_same_topic_hops_and_stops_on_topic_or_cycle(setup, monkeypatch, photos):
    filler = [msg(index, f"Шум {index}", topic=10) for index in range(40, 60)]
    model = Scripted(reply("Цепочка"), reply("Цикл"), reply("Чужая тема"))
    updates = [
        msg(11, "Звено 1", topic=10), msg(12, "Звено 2", topic=10, reply_to=11),
        msg(13, "Звено 3", topic=10, reply_to=12), msg(14, "Звено 4", topic=10, reply_to=13),
        msg(15, "Звено 5", topic=10, reply_to=14),
        msg(16, "Цикл А", topic=20, reply_to=17), msg(17, "Цикл Б", topic=20, reply_to=16),
        msg(18, "Другая тема", topic=21), msg(19, "Ссылка наружу", topic=22, reply_to=18),
        msg(20, "Корень", topic=23, reply_to=23),
        msg(21, "Битая тема", extra={"is_topic_message": True, "message_thread_id": "x"}),
        *filler,
        msg(60, "@aelys_test_bot итог?", sender=777, topic=10, reply_to=15),
        msg(61, "@aelys_test_bot а тут?", sender=777, topic=20, reply_to=17),
        msg(62, "@aelys_test_bot и тут?", sender=777, topic=22, reply_to=19),
    ]
    await start(setup, monkeypatch, model, updates)
    chains = [[entry["id"] for entry in json.loads(messages[-2].content) if entry.get("in_reply_chain")]
              for messages, _, _ in model.main]
    assert chains == [[12, 13, 14, 15], [16, 17], [19]]
    context = json.loads(model.main[0][0][-2].content)
    assert [entry["id"] for entry in context] == sorted(entry["id"] for entry in context)
    assert "Звено 1" not in str(context)
    saved = await rows(setup[1])
    assert saved[20].reply_to_id is None and saved[20].thread_id == 23
    assert 21 not in saved


async def seed_history(sessions, count, *, topic=10):
    from app.integrations.telegram_models import TelegramGroup, TelegramGroupMessage

    async with sessions() as db:
        room = await db.scalar(select(TelegramGroup))
        other = TelegramGroup(integration_id=room.integration_id, chat_id=-100777, conversation_id=room.conversation_id)
        db.add(other)
        await db.flush()
        stamp = datetime(2026, 12, 1, tzinfo=UTC)

        def row(group, message_id, body, *, thread=topic, name="Участник", media=None):
            return TelegramGroupMessage(group_id=group.id, message_id=message_id, thread_id=thread, sender_name=name,
                                        body=body, sent_at=stamp, reply_state="none", media_kind=media)

        deep = 99 + count - 1100
        db.add_all([row(room, index, "Ёлка у входа, встреча" if index == deep else f"Обычное {index}")
                    for index in range(100, 100 + count)])
        db.add_all([
            row(room, 5, "Купили ЁЛКУ, встреча в субботу", name="Анна Петрова (@anna_p)"),
            row(room, 6, "", name="Борис", media="photo"),
            row(room, 7, "Встреча ёлка в другой теме", thread=11),
            row(other, 8, "Встреча ёлка в другой группе"),
            row(room, 100 + count + 5, "Встреча ёлка в будущем"),
            row(room, 100 + count, "@aelys_test_bot найди", name="Вопрос"),
        ])
        await db.commit()
        return room.id, 100 + count


async def history_tool(sessions, group_id, message_id):
    from app.integrations.telegram_group import _registry

    db = sessions()
    message = SimpleNamespace(group_id=group_id, thread_id=10, message_id=message_id)
    handler = _registry(db, message, "Asia/Almaty").descriptor("read_group_history").handler
    return db, handler


async def test_read_group_history_deep_normalized_search_and_strict_isolation(setup):
    _, sessions, fake, integration_id = await bound(setup)
    fake.updates = [msg(1, "/aelys_enable@aelys_test_bot", sender=OWNER)]
    await service.poll_once(integration_id, timeout=0)
    group_id, current = await seed_history(sessions, 2500)
    db, read = await history_tool(sessions, group_id, current)
    async with db:
        page = await read({"query": "ВСТРЕЧА ёлк"})
        # The 1,100-rows-back match is inside one deep scan; the oldest one needs the cursor.
        assert [entry["id"] for entry in page["messages"]] == [99 + 2500 - 1100]
        assert page["scanned"] == 2000 and page["next_before_message_id"] == current - 2000
        assert page["messages"][0]["at"].endswith("+05:00") and page["filters"] == ["query"]
        rest = await read({"query": "елк встреча", "before_message_id": page["next_before_message_id"]})
        assert [entry["id"] for entry in rest["messages"]] == [5]
        assert rest["next_before_message_id"] is None
        assert {entry["id"] for entry in (await read({"query": "СУББОТУ anna_p", "before_message_id": 100}))["messages"]} == {5}
        assert [entry["id"] for entry in (await read({"sender": "@ANNA_P", "before_message_id": 100}))["messages"]] == [5]
        assert [entry["id"] for entry in (await read({"sender": "анна петрова", "before_message_id": 100}))["messages"]] == [5]
        photo = await read({"has_photo": True})
        assert [(entry["id"], entry["media"]) for entry in photo["messages"]] == [(6, "photo")]
        assert photo["next_before_message_id"] is None
        plain = await read({"limit": 3})
        assert [entry["id"] for entry in plain["messages"]] == [current - 1, current - 2, current - 3]
        assert plain["scanned"] == 3 and plain["next_before_message_id"] == current - 3
        leaked = str([await read({"query": "другой"}), await read({"query": "будущем"}),
                      await read({"query": "найди"})])
        assert "другой теме" not in leaked and "другой группе" not in leaked and "будущем" not in leaked
        assert "@aelys_test_bot найди" not in leaked


@pytest.mark.parametrize("exhausted", [False, True])
async def test_group_web_search_is_query_only_capped_filtered_and_traced_for_owner(setup, monkeypatch, exhausted):
    steps = [
        reply(calls=[call("web_search", "s1", query="курс тенге сегодня")], cost="0.5" if exhausted else 0),
        reply(calls=[call("web_search", "s2", query="курс тенге прогноз"), call("web_search", "s3", query="третий")]),
        reply("Курс по https://news.example/a, не https://evil.example/x"),
    ]
    model = Scripted(*steps, search_cost="0.5" if exhausted else 0)
    monkeypatch.setattr(setup[2], "send_message", send_group_reply)
    client, sessions, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, "Анна живёт на улице Абая 5", topic=10),
        msg(12, "@aelys_test_bot какой курс?", sender=777, topic=10),
    ])
    for messages, request, kwargs in model.nested:
        assert kwargs == {"tools": (), "web_search": True} and len(messages) == 2
        assert messages[1].untrusted and "Абая" not in str(messages)
    async with sessions() as db:
        from app.core.models import AIRun

        run = await db.scalar(select(AIRun))
    if exhausted:
        assert len(model.nested) == 1 and run.status == "failed" and run.cost_estimate == Decimal(1)
        assert fake.sent[-1][1] == "Не удалось получить ответ. Попробуй ещё раз.\n\nКак я ответил"
        return
    assert len(model.nested) == 2
    wire = fake.sent[-1][1]
    assert "https://news.example/a" in wire and "evil.example" not in wire and "Источники" not in wire
    url = fake.sent[-1][2]["entities"][-1]["url"]
    card = await delivered_card(client, url, token=TOKEN, user_id=OWNER)
    searches = [step for step in card["steps"] if step["kind"] == "web_search"]
    assert [(step["query"], step["status"]) for step in searches] == [
        ("курс тенге сегодня", "completed"), ("курс тенге прогноз", "completed"), ("третий", "failed"),
    ]
    assert searches[0]["sources"] == [{"url": "https://news.example/a", "title": "Новости"}]
    await delivered_card(client, url, token=TOKEN, user_id=777, status=401)


async def test_inspect_group_photo_is_scoped_limited_tool_free_and_accounted(setup, monkeypatch, photos):
    steps = [
        reply(calls=[call("inspect_group_photo", "i1", message_id=11, question="Какого цвета кот?"),
                     call("inspect_group_photo", "i2", message_id=12),
                     call("inspect_group_photo", "i3", message_id=99)], cost="0.01"),
        reply(calls=[call("inspect_group_photo", "i4", message_id=11)], cost="0.01"),
        reply("Рыжий кот.", cost="0.01"),
    ]
    model = Scripted(*steps, images=True, vision_cost="0.1")
    client, sessions, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, photo=True, topic=10), msg(12, photo=True, topic=11),
        msg(20, "@aelys_test_bot что на фото 11?", sender=777, topic=10),
    ])
    assert photos == ["photo_11"] and len(model.nested) == 1
    nested, request, kwargs = model.nested[0]
    assert kwargs == {"tools": (), "web_search": False} and request.required_capabilities == {Capability.IMAGES}
    assert nested[1].media and "Какого цвета кот?" in nested[1].content and "Участник" not in str(nested)
    outputs = [json.loads(m.content) for m in model.main[1][0] if m.role == "tool"]
    assert outputs[0] == {"message_id": 11, "description": "На фото кот.", "untrusted": True}
    assert outputs[1]["error"] == "PHOTO_NOT_FOUND" and outputs[2]["error"] == "PHOTO_NOT_FOUND"
    assert json.loads(model.main[2][0][-1].content)["error"] == "PHOTO_LIMIT"
    async with sessions() as db:
        from app.core.models import AIRun

        run = await db.scalar(select(AIRun))
    assert run.cost_estimate == Decimal("0.13") and run.token_counts == {"input": 22, "output": 9}
    card = await delivered_card(client, fake.sent[-1][2]["entities"][-1]["url"], token=TOKEN, user_id=OWNER)
    assert [(step["kind"], step["status"]) for step in card["steps"]] == [
        ("inspect_group_photo", "completed"), ("inspect_group_photo", "failed"),
        ("inspect_group_photo", "failed"), ("inspect_group_photo", "failed"),
    ]
    assert "photo_11" not in str(card) and "кот" not in str(card["steps"]) and all(s["query"] is None for s in card["steps"])


@pytest.mark.parametrize("case", ["caption", "long", "out-of-scope", "edited-source", "rejected", "network"])
async def test_send_group_photo_delivers_atomically_or_degrades(setup, monkeypatch, photos, case):
    from app.integrations import telegram_group
    from app.integrations.telegram_group import group_iteration
    from app.integrations.telegram_transport import TelegramError

    target = 12 if case == "out-of-scope" else 11
    answer = "Вот фото. " + "x" * 1100 if case == "long" else "Вот фото."
    model = Scripted(reply(calls=[call("send_group_photo", "p1", message_id=target),
                                  call("send_group_photo", "p2", message_id=target),
                                  call("send_group_photo", "p3", message_id=12 if case == "out-of-scope" else 20)]),
                     reply(answer))
    fake = setup[2]
    monkeypatch.setattr(fake, "photo_error", {"rejected": TelegramError(400), "network": TelegramError("timeout")}.get(case),
                        raising=False)
    answer_turn = telegram_group._answer

    async def edit_source_after_generation(*args):
        result = await answer_turn(*args)
        if case == "edited-source":
            fake.updates = [msg(11, "подпись", photo=True, topic=10, edit=True, update_id=50)]
            await service.poll_once(args[1].id, timeout=0)
        return result

    monkeypatch.setattr(telegram_group, "_answer", edit_source_after_generation)
    client, sessions, fake, integration_id = await start(setup, monkeypatch, model, [
        msg(11, photo=True, topic=10), msg(12, photo=True, topic=11),
        msg(20, photo=True, topic=10), msg(21, "@aelys_test_bot покажи фото", sender=777, topic=10),
    ])
    outputs = [json.loads(m.content) for m in model.main[1][0] if m.role == "tool"]
    if case == "out-of-scope":
        assert outputs == [{"error": "PHOTO_NOT_FOUND"}] * 3
    else:
        assert outputs[0] == outputs[1] == {"selected": True, "message_id": 11}
        assert outputs[2] == {"error": "PHOTO_ALREADY_SELECTED"}
    saved = await rows(sessions)
    bot_rows = sorted((row for row in saved.values() if row.reply_to_id == 21), key=lambda row: row.message_id)
    if case == "network":
        assert saved[21].reply_state == "unknown" and fake.sent == [] and len(fake.photos) == 1 and bot_rows == []
        await group_iteration(integration_id)
        assert fake.sent == [] and len(fake.photos) == 1
        return
    assert saved[21].reply_state == "sent"
    run_id = saved[21].run_id
    if case == "caption":
        (chat_id, file_id, options), = fake.photos
        assert (chat_id, file_id, options["caption"], options["reply_to_message_id"], options["message_thread_id"]) == (
            -100123, "photo_11", "Вот фото.\n\nКак я ответил", 21, 10)
        assert fake.sent == [] and [(row.media_kind, row.run_id, row.body) for row in bot_rows] == [
            ("photo", run_id, "Вот фото.")]
        url = options["caption_entities"][-1]["url"]
    elif case == "long":
        (_, file_id, options), = fake.photos
        assert file_id == "photo_11" and "caption" not in options and len(fake.sent) == 1
        assert [(row.media_kind, row.run_id, row.body) for row in bot_rows] == [
            (None, run_id, answer), ("photo", None, "")]
        url = fake.sent[-1][2]["entities"][-1]["url"]
    else:
        assert len(fake.photos) == (1 if case == "rejected" else 0) and len(fake.sent) == 1
        assert [(row.media_kind, row.run_id) for row in bot_rows] == [(None, run_id)]
        url = fake.sent[-1][2]["entities"][-1]["url"]
    card = await delivered_card(client, url, token=TOKEN, user_id=OWNER)
    assert card["answer"] == answer and card["question"] == "@aelys_test_bot покажи фото"
    assert "photo_11" not in str(card) and all(step["query"] is None for step in card["steps"])


@pytest.mark.parametrize("change", ["photo", "caption"])
async def test_editing_trigger_photo_or_caption_invalidates_delivery_and_trace(setup, monkeypatch, photos, change):
    from app.integrations import telegram_group

    answer_turn = telegram_group._answer
    fake = setup[2]

    async def edit_after_generation(*args):
        result = await answer_turn(*args)
        caption = "@aelys_test_bot что это?" if change == "photo" else "@aelys_test_bot а это?"
        edited = msg(11, caption, photo=True, sender=777, edit=True, update_id=50)
        if change == "photo":
            edited["edited_message"]["photo"][1]["file_id"] = "photo_new"
        fake.updates = [edited]
        await service.poll_once(args[1].id, timeout=0)
        return result

    monkeypatch.setattr(telegram_group, "_answer", edit_after_generation)
    model = Scripted(reply(calls=[call("send_group_photo", "p1", message_id=11)]), reply("Кот."))
    _, sessions, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, "@aelys_test_bot что это?", photo=True, sender=777),
    ])
    saved = (await rows(sessions))[11]
    assert (saved.reply_state, saved.run_id, saved.content_revision) == ("unknown", None, 2)
    assert json.loads(saved.media_metadata)["file_id"] == ("photo_new" if change == "photo" else "photo_11")
    assert fake.sent == [] and fake.photos == []


async def test_group_history_trace_keeps_filter_names_but_not_search_values(setup, monkeypatch):
    model = Scripted(
        reply(calls=[call("read_group_history", "h1", query="секретный пароль", sender="Анна", has_photo=False)]),
        reply("Не нашёл."),
    )
    monkeypatch.setattr(setup[2], "send_message", send_group_reply)
    client, _, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, "секретный пароль 1234", username="anna_p"),
        msg(12, "@aelys_test_bot найди", sender=777),
    ])
    card = await delivered_card(client, fake.sent[-1][2]["entities"][-1]["url"], token=TOKEN, user_id=OWNER)
    (step,) = card["steps"]
    assert step["kind"] == "read_group_history" and step["status"] == "completed"
    # The enable command is archived too, so two rows were scanned.
    assert step["label"] == "Чтение истории группы · сообщений: 1 · просмотрено: 2"
    assert step["query"] == "по словам, по отправителю"
    assert "секрет" not in str(card) and "Анна" not in str(card) and "1234" not in str(card)


async def test_default_tool_recorder_keeps_search_details_out_of_storage(monkeypatch):
    from app.integrations import telegram_trace_steps

    seq = 0

    async def next_seq(_db, _run_id):
        nonlocal seq
        seq += 1
        return seq

    async def flush():
        return None

    monkeypatch.setattr(telegram_trace_steps, "next_run_event_sequence", next_seq)
    for details in (False, True):
        added = []
        record = telegram_trace_steps.tool_step_recorder(
            SimpleNamespace(add=added.append, flush=flush), "run", search_details=details,
        )
        sources = [{"url": "https://news.example/a", "title": "Новости"}]
        await record("ai.tool.requested", {"tool": "web_search", "call_id": "s", "query": "погода Алматы"})
        await record("ai.tool.result", {"tool": "web_search", "call_id": "s", "result": {"status": "ok", "sources": sources}})
        await record("ai.tool.requested", {"tool": "send_group_photo", "call_id": "p"})
        await record("ai.tool.result", {"tool": "send_group_photo", "call_id": "p",
                                        "result": {"selected": True, "message_id": 11}})
        payloads = [event.payload for event in added]
        if details:
            assert payloads[0]["query"] == "погода Алматы" and payloads[1]["result"] == {"sources": sources}
        else:
            assert payloads[:2] == [{"tool": "web_search", "call_id": "1"},
                                    {"tool": "web_search", "call_id": "1", "result": {}}]
        assert payloads[2:] == [{"tool": "send_group_photo", "call_id": "2"},
                                {"tool": "send_group_photo", "call_id": "2", "result": {}}]


async def test_group_disable_scrubs_search_trace_events_and_keeps_run_usage(setup, monkeypatch):
    from app.core.models import AIRun, AIRunEvent

    model = Scripted(
        reply(calls=[call("web_search", "s1", query="курсы валют")]),
        reply("По данным https://news.example/a курс стабилен."),
    )
    monkeypatch.setattr(setup[2], "send_message", send_group_reply)
    _, sessions, fake, integration_id = await start(setup, monkeypatch, model, [
        msg(11, "@aelys_test_bot проверь курсы валют", sender=777),
    ])
    async with sessions() as db:
        assert len((await db.scalars(select(AIRunEvent))).all()) >= 2
        assert len((await db.scalars(select(AIRun))).all()) == 1
    fake.updates = [group(20, "/aelys_disable@aelys_test_bot")]
    await service.poll_once(integration_id, timeout=0)
    async with sessions() as db:
        assert (await db.scalars(select(AIRunEvent))).all() == []
        # Accounting rows remain intact for monthly spend tracking.
        assert len((await db.scalars(select(AIRun))).all()) == 1


async def test_group_photo_inspection_and_turn_stay_within_combined_budget(setup, monkeypatch, photos):
    from app.ai.errors import BudgetExceeded
    from app.core.models import AIProvider, AIRun

    class BudgetedScripted(Scripted):
        async def complete(self, run_id, request, messages, **kwargs):
            if "web_search" in kwargs and not kwargs["web_search"] and self.vision_cost > request.request_budget:
                self.nested.append((messages, request, kwargs))
                raise BudgetExceeded("photo budget exceeded")
            return await super().complete(run_id, request, messages, **kwargs)

    model = BudgetedScripted(
        reply(calls=[call("inspect_group_photo", "i1", message_id=11, question="1")], cost=Decimal("0.05")),
        reply(calls=[call("inspect_group_photo", "i2", message_id=12, question="2")], cost=Decimal("0.05")),
        reply("Итог.", cost=Decimal("0.05")),
        images=True,
        vision_cost=Decimal("0.15"),
    )
    _client, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    async with sessions() as db:
        p = (await db.scalars(select(AIProvider))).one()
        p.model_policy_json = {**(p.model_policy_json or {}), "monthly_budget": "0.40"}
        await db.commit()
    monkeypatch.setattr(fake, "send_message", send_group_reply)
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    fake.updates = [
        group(10, "/aelys_enable@aelys_test_bot"),
        msg(11, "чек 1", photo=True, sender=888),
        msg(12, "чек 2", photo=True, sender=888),
        msg(13, "@aelys_test_bot проверь оба фото", sender=777),
    ]
    await service.poll_once(integration_id, timeout=0)
    from app.integrations.telegram_group import group_iteration

    for _ in range(3):
        await group_iteration(integration_id)
    async with sessions() as db:
        run = (await db.scalars(select(AIRun))).one()
    # Turn budget is capped at 0.20 and photo reserve at 0.20; the 2nd inspection sees only 0.05 remaining and is rejected.
    assert run.cost_estimate == Decimal("0.30")
    assert run.cost_estimate <= Decimal("0.40")
    assert all(req.request_budget <= Decimal("0.20") for _, req, _ in model.main)
    assert [req.request_budget for _, req, _ in model.nested] == [Decimal("0.20"), Decimal("0.05")]


async def test_editing_inspected_evidence_photo_suppresses_stale_reply(setup, monkeypatch, photos):
    from app.integrations import telegram_group

    answer_turn = telegram_group._answer
    fake = setup[2]

    async def edit_source_after_generation(*args):
        result = await answer_turn(*args)
        edited = msg(11, "другое фото", photo=True, sender=888, edit=True, update_id=60)
        edited["edited_message"]["photo"][1]["file_id"] = "photo_replaced"
        fake.updates = [edited]
        await service.poll_once(args[1].id, timeout=0)
        return result

    monkeypatch.setattr(telegram_group, "_answer", edit_source_after_generation)
    model = Scripted(
        reply(calls=[call("inspect_group_photo", "i1", message_id=11)]),
        reply("Там был кот."),
        images=True,
    )
    _, sessions, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, "исходное фото", photo=True, sender=888),
        msg(12, "@aelys_test_bot что на фото 11?", sender=777),
    ])
    saved = await rows(sessions)
    assert saved[12].reply_state == "unknown"
    assert fake.sent == [] and fake.photos == []


async def test_bot_archived_photo_copy_has_no_reusable_metadata(setup, monkeypatch, photos):
    model = Scripted(reply(calls=[call("send_group_photo", "p1", message_id=11)]), reply("Вот фото."))
    _, sessions, _fake, _ = await start(setup, monkeypatch, model, [
        msg(11, "схема", photo=True, sender=888),
        msg(12, "@aelys_test_bot скинь схему", sender=777),
    ])
    saved = await rows(sessions)
    bot_rows = [row for row in saved.values() if row.reply_to_id == 12]
    assert len(bot_rows) == 1
    assert bot_rows[0].media_kind == "photo" and bot_rows[0].media_metadata is None


async def test_group_history_rejects_blank_query_and_caps_turn_scan(setup, monkeypatch):
    from app.integrations import telegram_group

    monkeypatch.setattr(telegram_group, "_MAX_TURN_SCAN_ROWS", 10)
    model = Scripted(
        reply(calls=[
            call("read_group_history", "h1", query="   !!!  "),
            call("read_group_history", "h2", query="alpha"),
            call("read_group_history", "h3", query="alpha", before_message_id=20),
        ]),
        reply("Проверил."),
    )
    monkeypatch.setattr(setup[2], "send_message", send_group_reply)
    await start(setup, monkeypatch, model, [
        *(msg(index, f"обычное {index}", sender=888) for index in range(11, 35)),
        msg(35, "@aelys_test_bot найди alpha", sender=777),
    ])
    tool_results = [json.loads(m.content) for m in model.main[-1][0] if m.role == "tool"]
    assert "error" in tool_results[0]
    assert tool_results[1]["scanned"] == 10
    # Cumulative turn scan cap is exhausted, so the second scan scans 0 rows.
    assert tool_results[2]["scanned"] == 0 and tool_results[2]["messages"] == []


async def test_auto_mode_falls_back_to_image_only_model_for_attached_photo(setup, monkeypatch, photos):
    from app.integrations.telegram_group import group_iteration
    from app.integrations.telegram_models import TelegramIntegration

    class SplitModels(Scripted):
        def __init__(self, *replies):
            super().__init__(*replies, images=False)
            self.models = (
                SimpleNamespace(model="tools-only", enabled=True, privacy_classes={"personal"},
                                capabilities=frozenset({Capability.TOOL_CALLING})),
                SimpleNamespace(model="vision-only", enabled=True, privacy_classes={"personal"},
                                capabilities=frozenset({Capability.IMAGES})),
            )

    model = SplitModels(reply("На фото виден график."))
    _client, sessions, fake, integration_id = await bound(setup)
    await provider(sessions, integration_id)
    async with sessions() as db:
        integration = await db.get(TelegramIntegration, integration_id)
        integration.model = "auto"
        await db.commit()
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    fake.updates = [
        msg(1, "/aelys_enable@aelys_test_bot", sender=OWNER),
        msg(11, "@aelys_test_bot что на фото?", photo=True, sender=777),
    ]
    await service.poll_once(integration_id, timeout=0)
    while await group_iteration(integration_id):
        pass
    assert len(model.main) == 1
    messages, request, options = model.main[0]
    assert request.required_capabilities == frozenset({Capability.IMAGES})
    assert options["tools"] == ()
    assert len(messages[-2].media) == 1
    assert photos == ["photo_11"]
    assert fake.sent[-1][1] == "На фото виден график.\n\nКак я ответил"


# --- Confirmation buttons, live progress and web photos ---

PROMPT = 502  # the enable notice is message 501


@pytest.fixture
def live(setup, monkeypatch, photos):
    """A client with every method the live group flow uses; events keep their order."""
    from app.integrations import telegram_group

    fake, events = setup[2], []

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        events.append(("edit", chat_id, message_id, text, kwargs))
        if self.edit_error:
            raise self.edit_error
        return {"message_id": message_id}

    async def delete_message(self, chat_id, message_id):
        events.append(("delete", chat_id, message_id))
        return True

    async def send_chat_action(self, chat_id, action="typing", **kwargs):
        events.append(("action", chat_id, action, kwargs))

    async def answer_callback_query(self, query_id, text=None):
        events.append(("toast", query_id, text))
        return True

    async def send_photo_bytes(self, chat_id, data, mime_type, **kwargs):
        self.photos.append((chat_id, (data, mime_type), kwargs))
        if self.photo_error:
            raise self.photo_error
        return {"message_id": 900 + len(self.photos)}

    for method in (edit_message_text, delete_message, send_chat_action, answer_callback_query, send_photo_bytes):
        monkeypatch.setattr(fake, method.__name__, method, raising=False)
    monkeypatch.setattr(fake, "edit_error", None, raising=False)
    monkeypatch.setattr(telegram_group, "schedule_group_turn", lambda _integration_id: None)
    monkeypatch.setattr(telegram_group, "_STREAM_EDIT_INTERVAL", 0)
    return events


def edits(events):
    return [(event[2], event[3]) for event in events if event[0] == "edit"]


@pytest.mark.parametrize(("text", "expected"), [
    ("понял", True), ("я понял, все окей", True), ("Спасибо!", True), ("👍", True), ("++", True),
    ("got it", True), ("Рахмет", True), ("я", False), ("все?", False), ("понял, а когда?", False),
    ("я все", False), ("понял, завтра в 10", False), ("", False), ("ок " * 30, False),
])
def test_ambiguous_reply_classifier(text, expected):
    from app.integrations.telegram_group import _is_ambiguous_reply

    assert _is_ambiguous_reply(text, mentioned=False, has_photo=False) is expected
    assert _is_ambiguous_reply(text, mentioned=True, has_photo=False) is False
    assert _is_ambiguous_reply(text, mentioned=False, has_photo=True) is False


@pytest.mark.parametrize("body", ["понял", "я понял, все окей", "спасибо", "👍"])
async def test_ambiguous_reply_to_bot_asks_before_any_model_call(setup, monkeypatch, live, body):
    model = Scripted()
    _, sessions, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, body, sender=777, reply_to=500, reply_from=BOT, topic=10),
    ])
    assert model.main == [] and fake.photos == []
    (chat_id, wire, options), = fake.sent
    assert (chat_id, wire, options["reply_to_message_id"], options["message_thread_id"]) == (
        -100123, "Это сообщение ко мне?", 11, 10)
    buttons = options["reply_markup"]["inline_keyboard"][0]
    assert [button["text"] for button in buttons] == ["Это ко мне — ответить", "Пропустить"]
    assert [button["callback_data"][:6] for button in buttons] == ["grp:a:", "grp:s:"]
    assert all(len(button["callback_data"].encode()) <= 64 for button in buttons)
    saved = await rows(sessions)
    assert (saved[11].reply_state, saved[11].prompt_message_id, saved[11].sender_telegram_id) == ("confirm", PROMPT, 777)
    assert PROMPT not in saved  # the prompt never enters group history


@pytest.mark.parametrize("update", [
    msg(11, "@aelys_test_bot ок", sender=777),
    msg(11, "понял, а когда?", sender=777, reply_to=500, reply_from=BOT),
    msg(11, "понял", sender=777, reply_to=500, reply_from=BOT, photo=True),
])
async def test_addressed_question_or_photo_reply_still_answers_directly(setup, monkeypatch, live, update):
    model = Scripted(reply("Ответ"))
    _, sessions, fake, _ = await start(setup, monkeypatch, model, [update])
    assert len(model.main) == 1 and (await rows(sessions))[11].reply_state == "sent"
    assert "Это сообщение ко мне?" not in str(fake.sent)


def press(update_id, data, sender, *, prompt=PROMPT, query="q"):
    return {"update_id": update_id, "callback_query": {
        "id": f"{query}{update_id}", "from": {"id": sender, "is_bot": False}, "data": data,
        "message": {"message_id": prompt, "chat": {"id": -100123, "type": "supergroup"}},
    }}


@pytest.mark.parametrize("presser", ["author", "owner", "skip"])
async def test_confirmation_buttons_accept_only_the_author_or_owner(setup, monkeypatch, live, presser):
    from app.integrations.telegram_group import group_iteration

    model = Scripted(reply("Ответ"))
    client, sessions, fake, integration_id = await start(setup, monkeypatch, model, [
        msg(11, "спасибо", sender=777, reply_to=500, reply_from=BOT),
    ])
    answer, skip = (button["callback_data"] for button in fake.sent[0][2]["reply_markup"]["inline_keyboard"][0])
    fake.updates = [press(60, answer, 999), press(61, skip, 999)]
    await service.poll_once(integration_id, timeout=0)
    assert [event[2] for event in live if event[0] == "toast"] == [
        "Нажать может только автор сообщения или владелец."] * 2
    assert (await rows(sessions))[11].reply_state == "confirm" and model.main == []

    live.clear()
    fake.updates = [press(62, skip if presser == "skip" else answer, OWNER if presser == "owner" else 777)]
    await service.poll_once(integration_id, timeout=0)
    if presser == "skip":
        assert live == [("toast", "q62", "Пропущено"),
                        ("edit", -100123, PROMPT, "Пропущено.", {"reply_markup": {"inline_keyboard": []}})]
        assert not await group_iteration(integration_id)
        assert (await rows(sessions))[11].reply_state == "skipped" and model.main == []
        return
    assert live == [("toast", "q62", "Отвечаю…"),
                    ("edit", -100123, PROMPT, "🤔 Готовлю ответ…", {"reply_markup": {"inline_keyboard": []}})]
    assert (await rows(sessions))[11].reply_state == "queued"
    fake.updates = [press(63, answer, 777)]  # a second press after queuing is a no-op
    await service.poll_once(integration_id, timeout=0)
    assert live[-1] == ("toast", "q63", "Уже обработано.")
    while await group_iteration(integration_id):
        pass
    assert len(model.main) == 1 and len(fake.sent) == 1  # the reply reuses the prompt message
    saved = await rows(sessions)
    assert saved[11].reply_state == "sent"
    (message_id, wire), = edits(live)[-1:]
    assert (message_id, wire) == (PROMPT, "Ответ\n\nКак я ответил")
    assert (saved[PROMPT].body, saved[PROMPT].run_id) == ("Ответ", saved[11].run_id)
    url = [event for event in live if event[0] == "edit"][-1][4]["entities"][-1]["url"]
    card = await delivered_card(client, url, token=TOKEN, user_id=OWNER)
    assert (card["question"], card["answer"]) == ("спасибо", "Ответ")


class Streaming(Scripted):
    def __init__(self, *deltas):
        super().__init__()
        self.deltas = deltas

    async def complete(self, _run_id, request, messages, **kwargs):
        self.main.append((messages, request, kwargs))
        if len(self.main) == 1:
            return reply(calls=[call("read_group_history", "h1", query="встреча")])
        for delta in self.deltas:
            await kwargs["on_text"](delta)
        return reply("".join(self.deltas))


async def test_group_turn_streams_progress_into_one_placeholder(setup, monkeypatch, live):
    long = " Встречаемся вечером у фонтана на площади, приходите вовремя."
    model = Streaming("Коротко.", long, " Конец.")
    client, sessions, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, "@aelys_test_bot где встреча?", sender=777, topic=10),
    ])
    final = "Коротко." + long + " Конец."
    assert ("action", -100123, "typing", {"message_thread_id": 10}) in live
    (_, placeholder, options), = fake.sent
    assert (placeholder, options["reply_to_message_id"], options["message_thread_id"]) == ("🤔 Готовлю ответ…", 11, 10)
    assert edits(live) == [
        (PROMPT, "🔍 Ищу в истории группы…"),
        (PROMPT, ("Коротко." + long).strip() + " ▍"),  # the first short delta was below the minimum
        (PROMPT, final + "\n\nКак я ответил"),
    ]
    saved = await rows(sessions)
    bot_rows = [row for row in saved.values() if row.reply_to_id == 11]
    assert [(row.message_id, row.body, row.run_id) for row in bot_rows] == [(PROMPT, final, saved[11].run_id)]
    card = await delivered_card(client, live[-1][4]["entities"][-1]["url"], token=TOKEN, user_id=OWNER)
    assert card["answer"] == final and [step["kind"] for step in card["steps"]] == ["read_group_history"]


async def test_group_stream_never_previews_a_secret_and_survives_edit_failures(setup, monkeypatch, live):
    from app.integrations.telegram_group import group_iteration
    from app.integrations.telegram_transport import TelegramError

    model = Streaming("Ключ из истории чата такой: ", "sk-livesecret123456 и ещё немного текста для превью", " конец")
    _, sessions, fake, integration_id = await start(setup, monkeypatch, model, [
        msg(11, "@aelys_test_bot ключ?", sender=777),
    ])
    assert edits(live)[0] == (PROMPT, "🔍 Ищу в истории группы…")
    assert len(edits(live)) == 2 and "sk-live" not in edits(live)[0][1]
    # Neither the live preview nor the final delivered answer may expose the secret.
    assert "sk-live" not in edits(live)[1][1]

    # A rejected edit stops further previews and the final answer falls back to a fresh message.
    live.clear()
    fake.sent[:] = [None] * 3  # new message ids start after the archived ones
    monkeypatch.setattr(fake, "edit_error", TelegramError(400))
    model = Streaming("Повтор " * 10)
    monkeypatch.setattr(ai_api, "_service", lambda *args, **kwargs: model)
    fake.updates = [msg(12, "@aelys_test_bot ещё", sender=777)]
    await service.poll_once(integration_id, timeout=0)
    while await group_iteration(integration_id):
        pass
    placeholder_id = 504
    assert [wire for _, wire, _ in fake.sent[3:]] == ["🤔 Готовлю ответ…", ("Повтор " * 10).strip() + "\n\nКак я ответил"]
    assert [message_id for message_id, _ in edits(live)] == [placeholder_id, placeholder_id]
    saved = await rows(sessions)
    assert saved[12].reply_state == "sent"
    assert [(row.message_id, row.run_id) for row in saved.values() if row.reply_to_id == 12] == [
        (505, saved[12].run_id)]


@pytest.mark.parametrize("case", ["caption", "long", "download-error", "rejected"])
async def test_web_photo_is_searched_selected_once_and_delivered_at_the_end(setup, monkeypatch, live, case):
    from app.integrations import telegram_group
    from app.integrations.telegram_transport import TelegramError
    from app.integrations.telegram_web_photo import WebPhotoCandidate, WebPhotoError

    searches, downloads = [], []

    async def search(query, *, limit=4, timeout_seconds=12.0, serper_api_key=None, client=None):
        searches.append((query, limit))
        return [WebPhotoCandidate(1, f"Фото {index}", f"https://ru.wikipedia.org/wiki/{index}",
                                  f"https://upload.wikimedia.org/{index}.jpg", 800, 600) for index in (1, 2)]

    async def download(candidate, **kwargs):
        downloads.append(candidate.image_url)
        if case == "download-error":
            raise WebPhotoError("WEB_PHOTO_TOO_LARGE")
        return b"\xff\xd8\xffweb", "image/jpeg"

    monkeypatch.setattr(telegram_group, "search_web_photos", search)
    monkeypatch.setattr(telegram_group, "download_web_photo", download)
    monkeypatch.setattr(setup[2], "photo_error", TelegramError(400) if case == "rejected" else None)
    answer = "Вот Байтерек. " + "x" * 1100 if case == "long" else "Вот Байтерек."
    model = Scripted(reply(calls=[
        call("find_web_photo", "w1", query="Байтерек Астана"),
        call("send_web_photo", "w2", candidate_id=99),
        call("send_web_photo", "w3", candidate_id=2),
        call("send_group_photo", "w4", message_id=11),
        call("send_web_photo", "w5", candidate_id=2),
    ]), reply(answer))
    client, sessions, fake, _ = await start(setup, monkeypatch, model, [
        msg(11, photo=True), msg(12, "@aelys_test_bot покажи Байтерек", sender=777),
    ])
    outputs = [json.loads(m.content) for m in model.main[1][0] if m.role == "tool"]
    assert searches == [("Байтерек Астана", 4)]
    assert [entry["candidate_id"] for entry in outputs[0]["candidates"]] == [1, 2] and outputs[0]["untrusted"]
    assert outputs[1:] == [{"error": "PHOTO_NOT_FOUND"}, {"selected": True, "candidate_id": 2},
                           {"error": "PHOTO_ALREADY_SELECTED"}, {"selected": True, "candidate_id": 2}]
    assert downloads == ["https://upload.wikimedia.org/2.jpg"]
    saved = await rows(sessions)
    run_id = saved[12].run_id
    assert saved[12].reply_state == "sent" and run_id
    bot_rows = sorted((row.message_id, row.media_kind, row.run_id, row.media_metadata)
                       for row in saved.values() if row.reply_to_id == 12)
    if case == "caption":
        (chat_id, (data, mime_type), options), = fake.photos
        assert (chat_id, data, mime_type, options["caption"], options["reply_to_message_id"]) == (
            -100123, b"\xff\xd8\xffweb", "image/jpeg", "Вот Байтерек.\n\nКак я ответил", 12)
        assert live[-1] == ("delete", -100123, PROMPT) and edits(live) == [(PROMPT, "📸 Подбираю фото…")]
        assert bot_rows == [(901, "photo", run_id, None)]
        url = options["caption_entities"][-1]["url"]
    else:
        assert len(fake.photos) == (0 if case == "download-error" else 1)
        if case == "long":
            assert "caption" not in fake.photos[0][2]
        assert edits(live)[-1][0] == PROMPT and edits(live)[-1][1].startswith(answer[:20])
        expected = [(PROMPT, None, run_id, None)] + ([(901, "photo", None, None)] if case == "long" else [])
        assert bot_rows == expected and not any(event[0] == "delete" for event in live)
        url = [event for event in live if event[0] == "edit"][-1][4]["entities"][-1]["url"]
    card = await delivered_card(client, url, token=TOKEN, user_id=OWNER)
    assert card["answer"] == answer
    assert [(step["kind"], step["status"]) for step in card["steps"]] == [
        ("find_web_photo", "completed"), ("send_web_photo", "failed"), ("send_web_photo", "completed"),
        ("send_group_photo", "failed"), ("send_web_photo", "completed"),
    ]
    assert "wikimedia" not in str(card["steps"]) and all(step["query"] is None for step in card["steps"])


@pytest.mark.parametrize("case", ["none", "saved", "corrupt"])
async def test_web_photo_search_uses_the_saved_serper_key_without_exposing_it(setup, monkeypatch, live, case):
    from app.ai.crypto import encrypt_secret
    from app.integrations import telegram_group
    from app.integrations.telegram_web_photo import WebPhotoCandidate

    keys, secret = [], "serper-secret-key-123"
    stored = {"none": None, "saved": encrypt_secret(secret), "corrupt": "Y29ycnVwdA=="}[case]

    async def search(query, *, limit=4, timeout_seconds=12.0, serper_api_key=None, client=None):
        keys.append(serper_api_key)
        return [WebPhotoCandidate(1, "Фото", "https://ru.wikipedia.org/wiki/1", "https://upload.wikimedia.org/1.jpg",
                                  800, 600)]

    monkeypatch.setattr(telegram_group, "search_web_photos", search)
    model = Scripted(reply(calls=[call("find_web_photo", "w1", query="Байтерек")]), reply("Нашёл фото."))
    client, sessions, _, _ = await start(setup, monkeypatch, model, [
        msg(12, "@aelys_test_bot покажи Байтерек", sender=777),
    ], encrypted_serper_key=stored)
    assert keys == [secret if case == "saved" else None]  # a corrupt key falls back to free search
    outputs = [json.loads(m.content) for m in model.main[1][0] if m.role == "tool"]
    assert [entry["candidate_id"] for entry in outputs[0]["candidates"]] == [1]
    assert (await rows(sessions))[12].reply_state == "sent"
    url = [event for event in live if event[0] == "edit"][-1][4]["entities"][-1]["url"]
    card = await delivered_card(client, url, token=TOKEN, user_id=OWNER)
    assert card["answer"] == "Нашёл фото."
    exposed = str([(m.content, request) for messages, request, _ in model.main for m in messages]) + str(card) + str(live)
    assert secret not in exposed


async def test_web_photo_search_is_capped_per_turn(setup, monkeypatch, live):
    from app.integrations import telegram_group
    from app.integrations.telegram_web_photo import WebPhotoError

    async def search(query, *, limit=4, timeout_seconds=12.0, serper_api_key=None, client=None):
        raise WebPhotoError("WEB_PHOTO_NOT_FOUND")

    monkeypatch.setattr(telegram_group, "search_web_photos", search)
    model = Scripted(reply(calls=[call("find_web_photo", f"w{index}", query="кот") for index in range(3)]),
                     reply("Не нашёл."))
    _, sessions, _, _ = await start(setup, monkeypatch, model, [msg(12, "@aelys_test_bot фото кота", sender=777)])
    outputs = [json.loads(m.content) for m in model.main[1][0] if m.role == "tool"]
    assert outputs == [{"error": "WEB_PHOTO_NOT_FOUND"}] * 2 + [{"error": "WEB_PHOTO_LIMIT"}]
    assert (await rows(sessions))[12].reply_state == "sent"


async def test_group_stream_masks_unapproved_urls_in_preview(setup, monkeypatch, live):
    model = Streaming(
        "Посмотри подробности на https://unverified.example/secret-link и ещё достаточно текста для превью ",
        "и окончание ответа без ссылок.",
    )
    await start(setup, monkeypatch, model, [msg(11, "@aelys_test_bot ссылка?", sender=777)])
    preview_edits = [text for _, text in edits(live) if text.endswith("▍")]
    assert preview_edits and all("unverified.example" not in text for text in preview_edits)
    assert any("[ссылка…]" in text for text in preview_edits)


async def test_group_ambiguous_classifier_handles_fullwidth_question_and_spasibo_bolshoe():
    from app.integrations.telegram_group import _is_ambiguous_reply

    assert _is_ambiguous_reply("спасибо большое!", mentioned=False, has_photo=False) is True
    assert _is_ambiguous_reply("понял？", mentioned=False, has_photo=False) is False


async def test_group_callback_rejects_missing_origin_message(setup, monkeypatch, live):
    from app.integrations.telegram_models import TelegramGroup

    model = Scripted(reply("Не должно вызываться"))
    _, sessions, fake, integration_id = await start(setup, monkeypatch, model, [
        msg(11, "понял", sender=777, reply_to=500, reply_from=BOT),
    ])
    async with sessions() as db:
        group_id = (await db.scalars(select(TelegramGroup.id))).one()
    fake.updates = [{
        "update_id": 200,
        "callback_query": {
            "id": "cb-missing-msg",
            "from": {"id": 777, "is_bot": False},
            "data": f"grp:a:{group_id.replace('-', '')}:11",
        },
    }]
    await service.poll_once(integration_id, timeout=0)
    assert (await rows(sessions))[11].reply_state == "confirm"
    assert model.main == []
