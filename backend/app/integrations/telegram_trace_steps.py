"""Record run lifecycle and tool names without retaining their inputs or outputs."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal

from app.ai.chat_history import HISTORY_TOOL
from app.ai.egress import SensitiveDataBlocked, blocked_details
from app.ai.run_events import next_run_event_sequence
from app.ai.untrusted import UntrustedData
from app.core.models import AIRunEvent
from sqlalchemy.ext.asyncio import AsyncSession

from .telegram_command_errors import safe_code
from .telegram_run_journal import safe_label

TOOL_LABELS = {
    "read_group_history": "Чтение истории группы",
    "inspect_group_photo": "Просмотр фото группы",
    "send_group_photo": "Фото для ответа",
    "find_web_photo": "Поиск фото в интернете",
    "send_web_photo": "Фото из интернета",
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


GROUP_HISTORY_FILTERS = ("query", "sender", "has_photo", "before_message_id")


def _search_sources(result: Mapping[str, Any]) -> list[dict[str, str]]:
    sources = result.get("sources")
    if not isinstance(sources, list):
        return []
    return [{"url": entry["url"][:2048], "title": entry["title"][:300] if isinstance(entry.get("title"), str) else ""}
            for entry in sources if isinstance(entry, Mapping) and isinstance(entry.get("url"), str)][:10]


async def _append(db: AsyncSession, run_id: str, kind: str, payload: dict[str, Any]) -> None:
    sequence = await next_run_event_sequence(db, run_id)
    db.add(AIRunEvent(run_id=run_id, sequence=sequence, event_id=f"{run_id}:{sequence}",
                      event_type=kind, payload=payload))
    await db.flush()


async def record_run_started(db: AsyncSession, run_id: str, *, provider: str, model: str,
                             history_message_count: int) -> None:
    await _append(db, run_id, "ai.run.started", {
        "provider": safe_label(provider), "model": safe_label(model),
        "history_message_count": max(0, history_message_count),
    })


async def record_run_failed(db: AsyncSession, run_id: str, code: str, *, provider_called: bool | None,
                            error: BaseException | None = None) -> None:
    payload: dict[str, Any] = {"code": safe_code(code, "AI_ERROR")}
    if isinstance(error, SensitiveDataBlocked):
        payload.update(blocked_details(error, provider_called=bool(provider_called)))
    elif provider_called is not None:
        payload["provider_called"] = provider_called
    await _append(db, run_id, "ai.run.failed", payload)


async def record_run_completed(db: AsyncSession, run_id: str,
                               outcome: Literal["reply", "no_reply", "handoff", "completed"], *,
                               provider_called: bool) -> None:
    await _append(db, run_id, "ai.run.completed", {"outcome": outcome, "provider_called": provider_called})


def tool_step_recorder(
    db: AsyncSession, run_id: str, *, search_details: bool = False,
) -> Callable[[str, Mapping[str, Any]], Awaitable[None]]:
    """Owner-only search details are opt-in; history filters keep names, never values."""
    calls: dict[str, int] = {}

    async def record(kind: str, payload: Mapping[str, Any]) -> None:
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
            failed = isinstance(result, Mapping) and "error" in result
            data["result"] = {"error": True} if failed else {}
            if search_details and isinstance(result, Mapping) and not failed:
                if tool == "web_search":
                    data["result"]["sources"] = _search_sources(result)
                elif tool == "read_group_history":
                    messages, scanned, filters = result.get("messages"), result.get("scanned"), result.get("filters")
                    data["result"]["count"] = len(messages) if isinstance(messages, list) else 0
                    if type(scanned) is int and scanned >= 0:
                        data["result"]["scanned"] = scanned
                    if isinstance(filters, list):
                        data["result"]["filters"] = [name for name in GROUP_HISTORY_FILTERS if name in filters]
        elif search_details and tool == "web_search" and isinstance(payload.get("query"), str):
            data["query"] = UntrustedData("telegram", payload["query"][:300]).redacted().text
        await _append(db, run_id, kind, data)

    return record
