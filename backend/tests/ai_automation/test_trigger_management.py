"""Owner grants, disclosure and version checks at the normal chat routes."""

import json

import pytest
from app.ai.trigger_management import LIST, PAUSE
from app.core.models import AutomationRule
from test_ai_chat_design import chat, payloads, run, tool_use
from test_personal_agent_chat import conversation

LIST_TEXT = "Какие у меня настроены автозапуски?"
PAUSE_TEXT = "Поставь на паузу ежедневную сводку"
NAME = "Ежедневная сводка"
PRIVATE = "synthetic-private-instruction"


async def daily(client, name=NAME):
    response = await client.post(
        "/api/v1/automations",
        json={
            "name": name,
            "trigger_kind": "schedule.daily",
            "conditions": {"time": "08:00", "timezone": "Asia/Almaty"},
            "actions": [{"kind": "run_personal_agent", "args": {"instruction": PRIVATE}}],
            "policy_ref": "personal_agent",
        },
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


@pytest.mark.parametrize("stale", [True, False])
async def test_app_target_is_server_resolved_and_versioned(tmp_path, monkeypatch, stale):
    replies = [
        [tool_use(PAUSE, "forged", version=2)],
        [tool_use(PAUSE, "ok")],
        [tool_use(PAUSE, "again")],
        [{"type": "text", "text": "Pending."}],
    ]
    async with chat(tmp_path, monkeypatch, replies) as (client, script, factory):
        cid = await conversation(client, [])
        rule = await daily(client)
        events = await run(client, cid, PAUSE_TEXT, "pause")
        assert LIST not in [t["name"] for t in script.requests[0]["tools"]]
        [card] = payloads(events, "ai.action.proposed")
        assert card["summary"] == NAME and rule["id"] in str(card["items"])
        assert "error" in payloads(events, "ai.tool.result")[0]["result"]
        async with factory() as db:
            assert (await db.get_one(AutomationRule, rule["id"])).enabled
        if stale:
            edited = await client.patch(f"/api/v1/automations/{rule['id']}", json={"name": "Renamed"})
            assert edited.json()["version"] == rule["version"] + 1
        url = f"/api/v1/ai/actions/{card['action_id']}/approve"
        outcome = (await client.post(url)).json()
        assert outcome["status"] == ("failed" if stale else "approved")
        assert outcome["result"] == (await client.post(url)).json()["result"]
        async with factory() as db:
            saved = await db.get_one(AutomationRule, rule["id"])
            assert saved.enabled == stale and saved.version == rule["version"] + 1


@pytest.mark.parametrize("question", [LIST_TEXT, "Какие у меня есть правила?"])
async def test_app_inventory_redacted_and_isolated(tmp_path, monkeypatch, question):
    replies = [
        [tool_use(LIST, "list")],
        [{"type": "text", "text": "private inventory answer"}],
        [{"type": "text", "text": "Hi"}],
    ]
    async with chat(tmp_path, monkeypatch, replies) as (client, script, _):
        cid = await conversation(client, [])
        rule = await daily(client)
        await daily(client, PRIVATE)
        events = await run(client, cid, question, "list")
        [result] = payloads(events, "ai.tool.result")
        assert {i["name"] for i in result["result"]["items"]} == {NAME, "schedule.daily"}
        assert next(i for i in result["result"]["items"] if i["name"] == NAME) == {
            "id": rule["id"],
            "version": rule["version"],
            "name": NAME,
            "trigger_kind": "schedule.daily",
            "schedule": {"time": "08:00", "timezone": "Asia/Almaty"},
            "enabled": True,
        }
        assert PRIVATE not in json.dumps(script.requests, ensure_ascii=False)
        await run(client, cid, "Hello", "other")
        assert "private inventory answer" not in str(script.requests[-1]["messages"])
        assert not {PAUSE, LIST}.intersection(t["name"] for t in script.requests[-1]["tools"])


async def test_inventory_pages_and_ambiguous_pause_stay_owner_bound(tmp_path, monkeypatch):
    from app.core.models import User, now

    answer = [{"type": "text", "text": "Done"}]
    replies = [
        [tool_use(LIST, "first")],
        [tool_use(LIST, "second", after_id="visible-19")],
        answer,
        [tool_use(PAUSE, "ambiguous")],
        answer,
    ]
    async with chat(tmp_path, monkeypatch, replies) as (client, _, factory):
        cid = await conversation(client, [])
        async with factory() as db:
            from sqlalchemy import select

            owner = await db.scalar(select(User.id))
            foreign = User()
            db.add(foreign)
            await db.flush()

            def rule(id, **overrides):
                values = {
                    "owner_id": owner,
                    "name": NAME,
                    "policy_ref": "personal_agent",
                    "trigger_kind": "task.created",
                    "actions_json": [{"kind": "run_personal_agent", "args": {"instruction": PRIVATE}}],
                }
                return AutomationRule(id=id, **(values | overrides))

            db.add_all([rule(f"visible-{i:02d}") for i in range(21)])
            db.add_all(
                [
                    rule("foreign", owner_id=foreign.id),
                    rule("deleted", deleted_at=now()),
                    rule("other-policy", policy_ref="local"),
                    rule("other-action", actions_json=[{"kind": "create_task"}]),
                ]
            )
            await db.commit()
        listed = payloads(await run(client, cid, LIST_TEXT, "paged"), "ai.tool.result")
        first, second = [entry["result"] for entry in listed]
        assert first["next_after_id"] == "visible-19" and second["next_after_id"] is None
        assert [r["id"] for r in first["items"] + second["items"]] == [f"visible-{i:02d}" for i in range(21)]
        events = await run(client, cid, PAUSE_TEXT, "ambiguous")
        assert not payloads(events, "ai.action.proposed")
        assert "No unique matching trigger" in payloads(events, "ai.tool.result")[0]["result"]["error"]


async def test_list_and_pause_use_the_same_owner_and_action_filters(ai_test_engine):
    from app.ai.models import PermissionContext, ToolCall
    from app.ai.policy import ServerPolicyEngine
    from app.ai.tools import ToolRegistry
    from app.ai.trigger_management import management_request, register_management
    from app.core.models import User
    from sqlalchemy.ext.asyncio import async_sessionmaker

    sessions = async_sessionmaker(ai_test_engine, expire_on_commit=False)
    async with sessions() as db:
        owner, other = User(), User()
        db.add_all([owner, other])
        await db.flush()
        one_action = [{"kind": "run_personal_agent", "args": {"instruction": PRIVATE}}]
        for key, user, actions in [
            ("mine", owner, one_action),
            ("foreign", other, one_action),
            ("multiple-actions", owner, one_action + [{"kind": "create_notification"}]),
        ]:
            db.add(AutomationRule(id=key, owner_id=user.id, name=NAME, policy_ref="personal_agent",
                                  trigger_kind="task.created", actions_json=actions))
        await db.commit()

        async def invoke(text, tool):
            request = management_request(text)
            assert request is not None
            registry = ToolRegistry(ServerPolicyEngine())
            await register_management(registry, db, owner.id, request)
            return await registry.invoke(ToolCall(tool, {}), PermissionContext(owner.id, frozenset({request.scope})))

        inventory = await invoke("Покажи мои правила агента", LIST)
        assert [entry["id"] for entry in inventory["items"]] == ["mine"]
        paused = await invoke("Поставь на паузу правило “Ежедневная сводка”", PAUSE)
        assert paused == {"id": "mine", "version": 2, "enabled": False}
        await db.commit()
    async with sessions() as db:
        assert not (await db.get_one(AutomationRule, "mine")).enabled
        assert (await db.get_one(AutomationRule, "foreign")).enabled
        assert (await db.get_one(AutomationRule, "multiple-actions")).enabled
