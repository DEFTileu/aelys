"""Bind an immediate time-only reply to the server's own alarm clarification."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.models import AIMessage, AIRun
from app.domains.recurrence import utc
from app.integrations.telegram_models import TelegramPersonalJob
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .owner_time import WallTime

_REQUEST = re.compile(
    r"(?:(?:пожалуйста|please),? )?(?:(?:(?:поставь|заведи|установи) (?:мне )?)?будильник(?: на)? завтра|разбуди меня завтра|"
    r"(?:set (?:an? )?)?alarm(?: for)? tomorrow|wake me up tomorrow)[.!]?", re.IGNORECASE,
)
_TIME = re.compile(
    r"(?:(?P<prefix>в|на|at) )?(?P<hour>[01]?[0-9]|2[0-3])(?::(?P<minute>[0-5][0-9]))?"
    r"(?: ?(?P<period>am|pm|утра|вечера))?[.!]?", re.IGNORECASE,
)
TTL = timedelta(minutes=30)


@dataclass(frozen=True)
class AlarmClarification:
    day: str
    timezone: str
    at: datetime
    channel: str
    english: bool
    local_time: str | None = None

    @property
    def question(self) -> str:
        if self.english:
            return "What time should I set the alarm for tomorrow?"
        return "На какое время поставить будильник завтра?"

    def record(self, run: AIRun, answer: AIMessage) -> None:
        if self.local_time is None:
            run.tool_scope_json = {**run.tool_scope_json, "alarm_clarification": {
                "answer_id": answer.id, "at": utc(self.at).isoformat(),
                "day": self.day, "timezone": self.timezone, "channel": self.channel,
            }}

    def receipt(self, output: Mapping[str, object]) -> str:
        if "error" in output:
            return "Could not set the alarm." if self.english else "Не удалось поставить будильник."
        when = f"{self.day} {self.local_time} ({self.timezone})"
        if output.get("proposed"):
            return f"Approve the alarm for {when}." if self.english else f"Подтвердите будильник на {when}."
        return f"Alarm set for {when}." if self.english else f"Будильник установлен на {when}."

    @property
    def schedule(self) -> WallTime:
        return WallTime(day=self.day, local_time=self.local_time)


async def alarm_clarification(
    db: AsyncSession, run: AIRun, message: AIMessage, at: datetime, timezone: str,
    job: TelegramPersonalJob | None = None,
) -> AlarmClarification | None:
    channel = "telegram" if job else "app"
    text = " ".join(message.content.split())
    if _REQUEST.fullmatch(text):
        day = utc(at).astimezone(ZoneInfo(timezone)).date() + timedelta(days=1)
        return AlarmClarification(day.isoformat(), timezone, at, channel, "tomorrow" in text.lower())
    clock = _TIME.fullmatch(text)
    if not clock or not (clock["prefix"] or clock["minute"] or clock["period"]):
        return None
    hour = int(clock["hour"])
    if clock["period"]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if clock["period"].lower() in {"pm", "вечера"} else 0)
    previous = (await db.scalars(select(AIMessage).where(
        AIMessage.conversation_id == run.conversation_id, AIMessage.created_at <= message.created_at,
        AIMessage.id != message.id,
    ).order_by(AIMessage.created_at.desc(), AIMessage.id.desc()).limit(2))).all()
    if len(previous) != 2:
        return None
    answer, prompt = previous
    if answer.created_at == message.created_at or answer.created_at == prompt.created_at:
        return None
    if answer.role != "assistant" or prompt.role != "user" or not _REQUEST.fullmatch(" ".join(prompt.content.split())):
        return None
    prior = await db.scalar(select(AIRun).where(
        AIRun.owner_id == run.owner_id, AIRun.conversation_id == run.conversation_id,
        AIRun.prompt_message_id == prompt.id, AIRun.status == "completed", AIRun.deleted_at.is_(None),
    ))
    if not prior:
        return None
    if job:
        # An intervening Telegram job can fail before creating a chat message.
        previous_job = await db.scalar(select(TelegramPersonalJob).where(
            TelegramPersonalJob.owner_id == run.owner_id,
            TelegramPersonalJob.integration_id == job.integration_id,
            TelegramPersonalJob.conversation_id == run.conversation_id,
            TelegramPersonalJob.telegram_update_id < job.telegram_update_id,
        ).order_by(TelegramPersonalJob.telegram_update_id.desc()).limit(1))
        if (not previous_job or previous_job.run_id != prior.id or previous_job.state != "done"
                or previous_job.recipient_telegram_id != job.recipient_telegram_id
                or previous_job.recipient_bot_id != job.recipient_bot_id):
            return None
    metadata = dict(prior.tool_scope_json or {})
    marker = metadata.pop("alarm_clarification", None)
    if not marker or marker["answer_id"] != answer.id or marker["channel"] != channel:
        return None
    if not timedelta(0) <= utc(at) - datetime.fromisoformat(marker["at"]) <= TTL:
        return None
    # The adjacent messages establish intent. The versioned claim also handles
    # concurrent replies that saw the same committed conversation snapshot.
    claimed = await db.scalar(update(AIRun).where(
        AIRun.id == prior.id, AIRun.version == prior.version,
    ).values(version=AIRun.version + 1, tool_scope_json=metadata).returning(AIRun.id))
    if not claimed:
        return None
    return AlarmClarification(marker["day"], marker["timezone"], at, channel, "tomorrow" in prompt.content.lower(),
                              f"{hour:02}:{clock['minute'] or '00'}")
