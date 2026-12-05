"""Record tool names and outcomes without retaining their inputs or outputs."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.ai.chat_history import HISTORY_TOOL
from app.core.models import AIRunEvent
from sqlalchemy.ext.asyncio import AsyncSession

TOOL_LABELS = {
    "read_group_history": "Чтение истории группы",
    "get_weather": "Прогноз погоды",
    "get_exchange_rate": "Проверка курса валют",
    "list_tasks": "Чтение задач",
    "create_task": "Создание задачи",
    "update_task": "Обновление задачи",
    "complete_task": "Завершение задачи",
    "search_notes": "Поиск заметок",
    "read_note": "Чтение заметки",
    "create_note": "Создание заметки",
    "read_calendar": "Чтение календаря",
    "find_free_time": "Поиск свободного времени",
    "create_event": "Создание события",
    "create_reminder": "Создание напоминания",
    "search_knowledge": "Поиск по базе знаний",
    "remember": "Сохранение факта",
    "forget": "Удаление факта",
    "web_search": "Поиск в интернете",
    HISTORY_TOOL: "Чтение истории чата",
}


def tool_step_recorder(db: AsyncSession, run_id: str) -> Callable[[str, Mapping[str, Any]], Awaitable[None]]:
    calls: dict[str, int] = {}
    sequence = 0

    async def record(kind: str, payload: Mapping[str, Any]) -> None:
        nonlocal sequence
        if kind not in {"ai.tool.requested", "ai.tool.result"}:
            return
        tool, key = payload.get("tool"), payload.get("call_id")
        if not isinstance(tool, str) or tool not in TOOL_LABELS or not isinstance(key, str):
            return
        if kind == "ai.tool.requested" and len(calls) < 100:
            calls[key] = len(calls) + 1
        if key not in calls:
            return
        data: dict[str, Any] = {"tool": tool, "call_id": str(calls[key])}
        if kind == "ai.tool.result":
            result = payload.get("result")
            data["result"] = {"error": True} if isinstance(result, Mapping) and "error" in result else {}
        sequence += 1
        db.add(AIRunEvent(run_id=run_id, sequence=sequence, event_id=f"{run_id}:{sequence}",
                          event_type=kind, payload=data))

    return record
