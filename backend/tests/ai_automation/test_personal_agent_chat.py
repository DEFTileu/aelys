"""Run the personal agent through the same API and SSE transport as the app."""
from __future__ import annotations

import json

import pytest
from app.core.models import AIAction, AIMessage, AIRun, AIRunEvent
from sqlalchemy import func, select
from test_ai_chat_design import chat, payloads, run, tool_use


async def conversation(client, scopes, **options):
    response = await client.post("/api/v1/ai/conversations", json={"tool_scope": {"scopes": scopes}, **options})
    assert response.status_code == 200
    return response.json()["id"]


async def test_recall_both_speakers_and_revoke_without_echoing_excerpts(tmp_path, monkeypatch):
    async with chat(tmp_path, monkeypatch, [[{"type": "text", "text": "Предлагаю мост Альтаир."}]]) as (client, script, factory):
        past = await conversation(client, ["tasks.read"])
        await run(client, past, "Предложи название проекта.", "name")
        current = await conversation(client, ["chat_history.read"])
        script.replies = [[tool_use("search_chat_history", "find-name", query="Альтаир")],
                          [{"type": "text", "text": "Раньше я предложил Альтаир."}]]
        events = await run(client, current, "Какое имя ты предложил раньше?", "recall")
        assert payloads(events, "ai.run.completed"), events
        data = str(script.requests[-1]["messages"][-1])
        assert "мост Альтаир" in data and "assistant" in data and past in data
        [result] = payloads(events, "ai.tool.result")
        assert result["result"] == {"matches": 1}
        async with factory() as db:
            receipt = await db.scalar(select(AIRun).where(AIRun.idempotency_key == "recall"))
            stored = (await db.scalars(select(AIRunEvent).where(AIRunEvent.run_id == receipt.id,
                                        AIRunEvent.event_type.like("ai.tool.%")))).all()
            assert "мост Альтаир" not in str([e.payload for e in stored])
            answer = await db.scalar(select(AIMessage).where(AIMessage.conversation_id == current, AIMessage.role == "assistant"))
            assert {"kind": "chat_history"} in answer.source_refs_json
            assert receipt.recallable_reply_id is None
        assert (await client.patch(f"/api/v1/ai/conversations/{current}", json={"scopes": ["tasks.read"]})).is_success
        script.replies = [[{"type": "text", "text": "Ответ"}]]
        assert payloads(await run(client, current, "Привет", "after-revoke"), "ai.run.completed")
        assert "Альтаир" not in str(script.requests[-1]["messages"])
        assert "search_chat_history" not in {spec["name"] for spec in script.requests[-1]["tools"]}


@pytest.mark.parametrize("next_tool", ["create_task", "web_search"])
async def test_recalled_text_cannot_start_write_or_external_search(tmp_path, monkeypatch, next_tool):
    async with chat(tmp_path, monkeypatch, [[{"type": "text", "text": "Понятно."}]]) as (client, script, factory):
        past = await conversation(client, ["tasks.read"])
        await run(client, past, "Мой макет называется Полярис.", "source")
        current = await conversation(client, ["chat_history.read", "web.search"])
        args = {"query": "Мой макет называется Полярис"} if next_tool == "web_search" else {"title": "Мой макет называется Полярис"}
        script.replies = [[tool_use("search_chat_history", "lookup", query="Полярис")], [tool_use(next_tool, "next", **args)]]
        events = await run(client, current, "Напомни название макета", "use-source")
        assert payloads(events, "ai.run.failed")[0]["code"] == "POLICY_DENIED"
        assert "Мой макет" not in json.dumps(events, ensure_ascii=False)
        async with factory() as db:
            assert await db.scalar(select(func.count()).select_from(AIAction)) == 0


async def test_knowledge_with_legacy_scopes_offers_no_tools_and_excludes_owner_history(tmp_path, monkeypatch):
    async with chat(tmp_path, monkeypatch, []) as (client, script, _):
        note = (await client.post("/api/v1/notes", json={"title": "Release", "markdown_body": "Срок 14 июня.",
                                                         "knowledge_enabled": True})).json()
        isolated = await conversation(client, ["chat_history.read", "tasks.read"], knowledge={"note_ids": [note["id"]]})
        events = await run(client, isolated, "Запомни срок из документа", "scoped")
        assert payloads(events, "ai.run.completed")
        request = script.requests[-1]
        assert not request.get("tools") and "14 июня" in str(request["messages"])
        assert "[N1]" in request["system"] and "approval cards" not in request["system"]
        assert (await client.get(f"/api/v1/ai/conversations/{isolated}/actions")).json() == []
        invalid = await client.post("/api/v1/ai/runs", json={"conversation_id": isolated, "message": "Объедини файлы",
                                    "idempotency_key": "wrong-source", "attachment_ids": ["a-different-input"]})
        assert invalid.status_code == 422


@pytest.mark.parametrize(("scope", "tool"), [("notes.read", "read_note"), ("knowledge.read", "search_knowledge")])
async def test_revoked_sources_remove_direct_and_derived_answers(tmp_path, monkeypatch, scope, tool):
    async with chat(tmp_path, monkeypatch, []) as (client, script, factory):
        note = (await client.post("/api/v1/notes", json={"title": "Макет", "markdown_body": "Версия: Сирень17",
                                                         "knowledge_enabled": True})).json()
        cid = await conversation(client, [scope])
        args = {"note_id": note["id"]} if tool == "read_note" else {"query": "Макет"}
        script.replies = [[tool_use(tool, "source", **args)], [{"type": "text", "text": "Метка Сирень17."}]]
        if tool == "search_knowledge":
            script.replies.insert(0, [tool_use("load_tools", "load", names=[tool])])
        assert payloads(await run(client, cid, "Какая там метка?", "source"), "ai.run.completed")
        script.replies = [[{"type": "text", "text": "Я прочитал Сирень17."}]]
        assert payloads(await run(client, cid, "Повтори", "followup"), "ai.run.completed")
        assert "Метка Сирень17" in str(script.requests[-1]["messages"])
        async with factory() as db:
            answers = (await db.scalars(select(AIMessage).where(AIMessage.role == "assistant"))).all()
            assert all({"kind": "source_scopes", "scopes": [scope]} in a.source_refs_json for a in answers)
        assert (await client.patch(f"/api/v1/ai/conversations/{cid}", json={"scopes": []})).is_success
        assert payloads(await run(client, cid, "Что дальше?", "revoked"), "ai.run.completed")
        assert "Сирень17" not in str(script.requests[-1]["messages"])
        async with factory() as db:
            receipt = await db.scalar(select(AIRun).where(AIRun.idempotency_key == "revoked"))
            assert receipt.recallable_reply_id


async def test_legacy_unverified_history_recovers_to_searchable_replies(tmp_path, monkeypatch):
    async with chat(tmp_path, monkeypatch, []) as (client, script, factory):
        cid = await conversation(client, ["tasks.read"])
        async with factory() as db:
            db.add_all([AIMessage(conversation_id=cid, role="user", content="Старая тема"),
                        AIMessage(conversation_id=cid, role="assistant", content="Непроверенный ответ")])
            await db.commit()
        script.replies = [[{"type": "text", "text": "Посмотрели ранее."}]]
        await run(client, cid, "Что было раньше?", "legacy-followup")
        script.replies = [[{"type": "text", "text": "Новый цвет Индиго."}]]
        await run(client, cid, "Предложи цвет.", "clean-answer")
        assert "Непроверенный ответ" not in str(script.requests[-1]["messages"])
        current = await conversation(client, ["chat_history.read"])
        script.replies = [[tool_use("search_chat_history", "find-clean", query="Индиго")], [{"type": "text", "text": "Индиго"}]]
        assert payloads(await run(client, current, "Какой цвет ты советовал?", "lookup-clean"), "ai.tool.result")[0]["result"] == {"matches": 1}


async def test_revocation_during_model_generation_prevents_external_search(tmp_path, monkeypatch):
    async with chat(tmp_path, monkeypatch, [[tool_use("web_search", "outbound", query="Срок фестиваля")]]) as (client, script, _):
        cid = await conversation(client, ["web.search"])
        original_stream = script.stream
        async def revoke(*args, **kwargs):
            assert (await client.patch(f"/api/v1/ai/conversations/{cid}", json={"scopes": []})).is_success
            async for chunk in original_stream(*args, **kwargs):
                yield chunk
        script.stream = revoke
        events = await run(client, cid, "Когда фестиваль?", "during-generation")
        assert len(script.requests) == 1 and not payloads(events, "ai.tool.requested")
        assert payloads(events, "ai.run.failed")[0]["code"] == "POLICY_DENIED"


async def test_removed_recall_source_cannot_reach_next_completion(tmp_path, monkeypatch):
    from app.ai import api as ai_api
    from app.core.models import AIConversation, now

    async with chat(tmp_path, monkeypatch, [[{"type": "text", "text": "Ответ записан."}]]) as (client, script, _):
        past = await conversation(client, ["tasks.read"])
        await run(client, past, "Название — Циркон.", "source")
        current = await conversation(client, ["chat_history.read"])
        persist = ai_api._persist_event
        async def remove_source(db, run_id, wire):
            result = await persist(db, run_id, wire)
            if wire.startswith("event: ai.tool.result"):
                row = await db.get(AIConversation, past)
                row.deleted_at = now()
            return result
        monkeypatch.setattr(ai_api, "_persist_event", remove_source)
        script.replies = [[tool_use("search_chat_history", "find", query="Циркон")], [{"type": "text", "text": "Результат"}]]
        sent = len(script.requests)
        events = await run(client, current, "Найди название", "after-delete")
        assert len(script.requests) == sent + 1
        assert payloads(events, "ai.run.failed")[0]["code"] == "POLICY_DENIED"


@pytest.fixture
async def agent_client(ai_test_engine, monkeypatch):
    from app.core import db as database
    from app.main import app
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(ai_test_engine, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, factory


async def test_two_dispatchers_share_one_agent_charge(agent_client, monkeypatch):
    import asyncio

    from app.ai.models import ProviderResponse, Usage
    from app.ai.providers import ClaudeAdapter
    from app.core.models import AutomationExecution
    from test_automation_api import _owner
    from test_automation_personal_agent import setup_provider, setup_rule

    client, factory = agent_client
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def complete(self, request):
        calls.append(request)
        entered.set()
        await release.wait()
        return ProviderResponse("Ответ.", Usage(8, 2))

    monkeypatch.setattr(ClaudeAdapter, "complete", complete)
    headers = await _owner(client)
    await setup_provider(client, headers)
    await setup_rule(client, headers, "task.created")
    event = {"event_id": "same-event", "event_kind": "task.created"}
    async def dispatch():
        response = await client.post("/api/v1/automations/dispatch", headers=headers, json=event)
        assert response.is_success

    first = asyncio.create_task(dispatch())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait_for(dispatch(), 5)
    finally:
        release.set()
        await first
    assert len(calls) == 1
    async with factory() as db:
        assert (await db.scalars(select(AutomationExecution.run_status))).all() == ["completed"]
        assert (await db.scalars(select(AIRun.token_counts))).all() == [{"input": 8, "output": 2}]


@pytest.mark.parametrize("first", ["automation", "chat"])
async def test_chat_and_automation_share_inflight_provider_budget(agent_client, monkeypatch, first):
    import asyncio

    from app.ai.models import ProviderResponse, Usage
    from app.ai.providers import ClaudeAdapter
    from app.automation.hooks import wait_for_automations
    from app.core.models import AutomationExecution
    from test_automation_api import _owner
    from test_automation_personal_agent import setup_provider, setup_rule

    client, factory = agent_client
    headers = await _owner(client)
    await setup_provider(client, headers, budget="0.50")
    await setup_rule(client, headers, "note.created")
    convo = (await client.post("/api/v1/ai/conversations", headers=headers, json={"tool_scope": {"scopes": []}})).json()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def provider_wait(channel):
        calls.append(channel)
        entered.set()
        await asyncio.wait_for(release.wait(), 10)

    async def complete(self, request):
        await provider_wait("automation")
        return ProviderResponse("Ok", Usage(1, 1))

    async def stream(self, request):
        await provider_wait("chat")
        self.last_usage = Usage(1, 1)
        yield "Ok"

    monkeypatch.setattr(ClaudeAdapter, "complete", complete)
    monkeypatch.setattr(ClaudeAdapter, "stream", stream)

    async def automation():
        response = await client.post("/api/v1/notes", headers=headers, json={"title": "test note"})
        assert response.is_success
        await wait_for_automations()
        async with factory() as db:
            return (await db.scalar(select(AutomationExecution))).error_code

    async def chat(key):
        response = await client.post("/api/v1/ai/runs", headers=headers, json={
            "conversation_id": convo["id"], "message": "hello", "idempotency_key": key,
            "routing": {"provider": "claude", "model": "fixture"},
        })
        assert response.is_success
        return (await client.get(f"/api/v1/ai/runs/{response.json()['id']}/events", headers=headers)).text

    pending = asyncio.create_task(automation() if first == "automation" else chat("first"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        denied = await (chat("concurrent") if first == "automation" else automation())
        assert "BUDGET_EXCEEDED" in denied
        assert calls == [first]
    finally:
        release.set()
        await pending
    assert "ai.run.completed" in await chat("after-settlement")
    assert calls == [first, "chat"]


async def test_history_page_inherits_source_grants_from_exact_reply(tmp_path, monkeypatch):
    from datetime import timedelta

    from app.ai.chat_support import filter_history_messages

    async with chat(tmp_path, monkeypatch, [[{"type": "text", "text": "One"}]]) as (client, _, factory):
        cid = await conversation(client, ["notes.read"])
        await run(client, cid, "First?", "first")
        await run(client, cid, "Second?", "second")
        async with factory() as db:
            first = await db.scalar(select(AIRun).where(AIRun.idempotency_key == "first"))
            second = await db.scalar(select(AIRun).where(AIRun.idempotency_key == "second"))
            question = await db.get(AIMessage, first.prompt_message_id)
            later = await db.get(AIMessage, second.prompt_message_id)
            reply = await db.get(AIMessage, first.recallable_reply_id)
            # Interleaved turns. The source-bearing reply follows the second question.
            reply.created_at = later.created_at + timedelta(seconds=1)
            reply.source_refs_json = [{"kind": "source_scopes", "scopes": ["notes.read"]}]
            await db.flush()
            scoped = {}
            assert await filter_history_messages(db, first.owner_id, [question], source_scopes_out=scoped) == []
            assert await filter_history_messages(db, first.owner_id, [question], scopes=frozenset({"notes.read"}),
                                                 source_scopes_out=scoped) == [question]
            assert scoped == {question.id: frozenset({"notes.read"})}
            assert await filter_history_messages(db, first.owner_id, [later]) == [later]
