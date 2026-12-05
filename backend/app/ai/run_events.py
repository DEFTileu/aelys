"""Allocate the per-run event sequence that every event writer shares."""

from app.core.models import AIRun, AIRunEvent
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def next_run_event_sequence(db: AsyncSession, run_id: str) -> int:
    # The run row lock serializes concurrent writers until the caller commits.
    await db.execute(select(AIRun.id).where(AIRun.id == run_id).with_for_update())
    latest = await db.scalar(select(func.coalesce(func.max(AIRunEvent.sequence), 0)).where(AIRunEvent.run_id == run_id))
    return int(latest or 0) + 1
