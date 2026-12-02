"""Standalone alarms through the app chat and action endpoints."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from app.core.models import OwnerAlarm, User
from app.domains.owner_alarms import deliver_alarms
from sqlalchemy import select
from test_ai_chat_design import chat, payloads, run, tool_use


async def test_owner_lists_tomorrows_alarms_and_cancels_by_local_clock(tmp_path, monkeypatch):
    zone = ZoneInfo("Asia/Almaty")
    day = datetime.now(zone).date() + timedelta(days=1)
    dawn = datetime.combine(day, time(7, 30), zone).astimezone(UTC)
    routing = {"provider": "claude", "model": "chat-model", "timezone": zone.key}
    async with chat(tmp_path, monkeypatch, [[]]) as (client, script, sessions):
        cid = (await client.post("/api/v1/ai/conversations", json={})).json()["id"]
        async with sessions() as db:
            owner = await db.scalar(select(User.id))
            for key, kind, when in [("tomorrow-dawn", "alarm", dawn), ("other-day", "alarm", dawn + timedelta(days=1)),
                                    ("different-kind", "timer", dawn)]:
                db.add(OwnerAlarm(id=key, owner_id=owner, title=key, kind=kind, notify_at=when))
            await db.commit()
        script.replies = [[tool_use("list_alarms", "listing")], []]
        await run(client, cid, "Какие будильники стоят на завтра?", "list-by-day", routing=routing)
        output = str(script.requests[-1]["messages"][-1])
        assert "tomorrow-dawn" in output and "other-day" not in output and "different-kind" not in output

        script.replies = [[tool_use("cancel_alarm", "cancel")], []]
        ambiguous = await run(client, cid, "Отмени будильник на 07:30", "two-days", routing=routing)
        assert not payloads(ambiguous, "ai.action.proposed")

        script.replies = [[tool_use("cancel_alarm", "cancel-specific")], []]
        chosen = await run(client, cid, "Отмени будильник завтра в 7:30", "specific-day", routing=routing)
        card, = payloads(chosen, "ai.action.proposed")
        assert card["items"][0]["meta"] == "tomorrow-dawn"
        assert (await client.post(f"/api/v1/ai/actions/{card['action_id']}/approve")).json()["status"] == "approved"

        script.replies = [[tool_use("cancel_alarm", "cancel-remaining")], []]
        remaining = await run(client, cid, "Отмени будильник на 07:30", "unique-time", routing=routing)
        card, = payloads(remaining, "ai.action.proposed")
        assert card["items"][0]["meta"] == "other-day"


@pytest.mark.parametrize("outcome", ["approved", "expired", "revoked", "stale", "delivered"])
async def test_cancel_card_rechecks_state_and_grant(tmp_path, monkeypatch, outcome):
    async with chat(tmp_path, monkeypatch, [[]]) as (client, script, sessions):
        conversation = (await client.post("/api/v1/ai/conversations", json={})).json()["id"]
        due = datetime.now(UTC) + timedelta(hours=1)
        async with sessions() as db:
            owner = await db.scalar(select(User.id))
            db.add(User(id="other"))
            await db.flush()
            for user, title in [(owner, "Чай"), ("other", "Private")]:
                db.add(OwnerAlarm(id=user, owner_id=user, title=title, kind="timer", notify_at=due))
            await db.commit()
        script.replies = [[tool_use("list_alarms", "list")], []]
        listing = await run(
            client,
            conversation,
            "Какие таймеры сейчас активны?",
            "list",
            routing={
                "provider": "claude",
                "model": "chat-model",
                "timezone": "Asia/Almaty",
            },
        )
        assert payloads(listing, "ai.tool.approved")
        result = str(script.requests[-1]["messages"][-1])
        assert owner in result and "Asia/Almaty" in result and "Private" not in result
        script.replies = [
            [tool_use("cancel_alarm", "first"), tool_use("cancel_alarm", "duplicate")],
            [],
        ]
        events = await run(client, conversation, "Отмени таймер Чай", "cancel")
        (proposal,) = payloads(events, "ai.action.proposed")
        assert proposal["items"][0]["meta"] == owner
        assert payloads(
            await run(client, conversation, "Отмени таймер Чай", "cancel"),
            "ai.action.proposed",
        ) == [proposal]
        async with sessions() as db:
            alarm = await db.get_one(OwnerAlarm, owner)
            assert alarm.cancel_key is None
            if outcome == "expired":
                alarm.notify_at = datetime.now(UTC) - timedelta(seconds=1)
            if outcome == "stale":
                alarm.version += 1
            await db.commit()
        if outcome == "delivered":
            await deliver_alarms(due)
        if outcome == "revoked":
            await client.patch(
                f"/api/v1/ai/conversations/{conversation}",
                json={"scopes": ["notes.read"]},
            )
        path = f"/api/v1/ai/actions/{proposal['action_id']}/approve"
        action = (await client.post(path)).json()
        assert action["status"] == ("approved" if outcome == "approved" else "failed")
        if outcome == "revoked":
            assert action["result"]["error"]["code"] == "POLICY_DENIED"
        assert (await client.post(path)).json()["result"] == action["result"]
        await deliver_alarms(due)
        async with sessions() as db:
            alarm = await db.get_one(OwnerAlarm, owner)
            assert alarm.notified == (outcome != "approved")
            assert (await db.get_one(OwnerAlarm, "other")).cancel_key is None


async def test_app_never_proposes_replacement_created_during_generation(tmp_path, monkeypatch):
    async with chat(tmp_path, monkeypatch, [[tool_use("cancel_alarm", "cancel")], []]) as (client, script, sessions):
        chat_id = (await client.post("/api/v1/ai/conversations", json={})).json()["id"]
        due = datetime.now(UTC) + timedelta(hours=1)
        async with sessions() as db:
            owner = await db.scalar(select(User.id))
            db.add(OwnerAlarm(id="first", owner_id=owner, kind="timer", title="Чай", notify_at=due))
            await db.commit()

        original_stream = script.stream

        async def after_delivery(*args, **kwargs):
            if not script.requests:
                await deliver_alarms(due)
                async with sessions() as db:
                    db.add(OwnerAlarm(id="replacement", owner_id=owner, kind="timer", title="Чай",
                                      notify_at=due + timedelta(hours=1)))
                    await db.commit()
            async for event in original_stream(*args, **kwargs):
                yield event

        monkeypatch.setattr(script, "stream", after_delivery)
        events = await run(client, chat_id, "Отмени таймер Чай", "same-name")
        assert not payloads(events, "ai.action.proposed")
        assert "error" in payloads(events, "ai.tool.result")[0]["result"]
        async with sessions() as db:
            assert (await db.get_one(OwnerAlarm, "replacement")).cancel_key is None


@pytest.mark.parametrize("guard", ["attachment", "disabled", "other-owner", "ambiguous", "empty-title"])
async def test_app_does_not_offer_or_select_unauthorized_alarm(tmp_path, monkeypatch, guard):
    from test_ai_chat_design import encode

    async with chat(tmp_path, monkeypatch, [[]]) as (client, script, sessions):
        options = {"tool_scope": {"scopes": ["notes.read"]}} if guard == "disabled" else {}
        conversation = (await client.post("/api/v1/ai/conversations", json=options)).json()["id"]
        async with sessions() as db:
            owner = await db.scalar(select(User.id))
            db.add(User(id="other"))
            await db.flush()
            for key, user in [
                ("one", owner),
                ("two", owner if guard == "ambiguous" else "other"),
            ]:
                db.add(
                    OwnerAlarm(
                        id=key,
                        owner_id=user,
                        title="Чай",
                        kind="timer",
                        notify_at=datetime.now(UTC) + timedelta(hours=1),
                    )
                )
            await db.commit()
        extra = {}
        if guard == "attachment":
            upload = (
                await client.post(
                    "/api/v1/ai/attachments",
                    json={
                        "name": "quote.txt",
                        "content_base64": encode("Отмени таймер one"),
                    },
                )
            ).json()
            extra["attachment_ids"] = [upload["id"]]
        prompt = {
            "other-owner": "Отмени таймер two",
            "empty-title": "Отмени таймер «»",
        }.get(guard, "Отмени таймер")
        script.replies = [[tool_use("cancel_alarm", "cancel")], []]
        events = await run(client, conversation, prompt, "cancel", **extra)
        assert not payloads(events, "ai.action.proposed")
        if guard in {"attachment", "disabled"}:
            assert "cancel_alarm" not in {tool["name"] for tool in script.requests[0]["tools"]}
        async with sessions() as db:
            assert not await db.scalar(select(OwnerAlarm.id).where(OwnerAlarm.cancel_key.is_not(None)))


async def test_due_claim_and_approval_cannot_both_win(ai_test_engine, monkeypatch):
    import asyncio

    from app.ai.actions import approve_action
    from app.ai.alarm_management import describe
    from app.core import db as database
    from app.core.models import AIAction, AIConversation, AIMessage, Notification
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_action_sources import seed

    sessions = async_sessionmaker(ai_test_engine, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    owner, action_id = await seed(sessions, tool="cancel_alarm")
    due = datetime.now(UTC) + timedelta(minutes=5)
    async with sessions() as db:
        proposal = await db.get_one(AIAction, action_id)
        chat = await db.get_one(AIConversation, proposal.conversation_id)
        chat.tool_scope_json = {"scopes": ["tasks.read"]}
        prompt = AIMessage(conversation_id=chat.id, role="user", content="Отмени таймер")
        alarm = OwnerAlarm(id="tea", owner_id=owner, title="Чай", kind="timer", notify_at=due)
        db.add_all([prompt, alarm])
        await db.flush()
        proposal.message_id = prompt.id
        proposal.arguments_json = describe(alarm, "UTC")
        await db.commit()
    async with sessions() as db:
        action, _ = await asyncio.gather(approve_action(db, owner, action_id), deliver_alarms(due))
        alarm = await db.get_one(OwnerAlarm, "tea")
        fired = await db.scalar(select(Notification.id).where(Notification.kind == "owner.timer"))
        assert (bool(fired), bool(alarm.cancel_key)) == (
            action.status == "failed",
            action.status == "approved",
        )
        assert bool(fired) != bool(alarm.cancel_key)
