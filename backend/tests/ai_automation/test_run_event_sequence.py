"""The Web stream and the Telegram trace recorder share one per-run event sequence."""

import asyncio

from app.ai import api as ai_api
from app.core.models import AIConversation, AIRun, AIRunEvent, User
from app.integrations.telegram_trace_steps import record_run_failed
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker


async def test_web_and_telegram_writers_share_one_locked_run_sequence(ai_test_engine):
    sessions = async_sessionmaker(ai_test_engine, expire_on_commit=False)
    async with sessions.begin() as db:
        user = User()
        db.add(user)
        await db.flush()
        chat = AIConversation(owner_id=user.id, title="Telegram assistant")
        db.add(chat)
        await db.flush()
        run = AIRun(owner_id=user.id, conversation_id=chat.id, provider="claude", model="m", status="running")
        db.add(run)
    async with sessions() as web:
        await ai_api._persist_event(web, run.id, "event: ai.run.started\ndata: {}\n\n")
        if ai_test_engine.dialect.name == "postgresql":
            # The second writer waits on the run row lock, then numbers after the first writer's commit.
            async with sessions() as telegram:
                pending = asyncio.create_task(record_run_failed(telegram, run.id, "AI_ERROR", provider_called=True))
                await asyncio.sleep(0.3)
                assert not pending.done()
                await web.commit()
                await pending
                await telegram.commit()
        else:
            await web.commit()
            async with sessions.begin() as telegram:
                await record_run_failed(telegram, run.id, "AI_ERROR", provider_called=True)
    async with sessions() as db:
        rows = (await db.execute(select(AIRunEvent.sequence, AIRunEvent.event_type).where(
            AIRunEvent.run_id == run.id).order_by(AIRunEvent.sequence))).all()
    assert [tuple(row) for row in rows] == [(1, "ai.run.started"), (2, "ai.run.failed")]
