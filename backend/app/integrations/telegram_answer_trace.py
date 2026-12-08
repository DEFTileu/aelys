"""Read-only, owner-authenticated inspector for every owned AI run.

Only a certified origin reveals question and answer text. Any other run still
shows metadata, steps, usage and allowlisted error diagnostics.
"""
from __future__ import annotations

import hmac
import json
import re
import time
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl
from uuid import UUID

from app.ai.chat_history import HISTORY_TOOL, MAX_HISTORY_MESSAGES, history_event_query
from app.ai.chat_history_tools import recallable_message_ids
from app.ai.crypto import decrypt_secret
from app.ai.egress import (
    SENSITIVE_CATEGORIES,
    SENSITIVE_SOURCES,
    classify_sensitive_payload,
)
from app.ai.memory import active_memory_versions
from app.ai.memory_models import OwnerMemoryFact
from app.ai.providers import _safe_source_url
from app.core.db import get_db
from app.core.models import AIConversation, AIMessage, AIRun, AIRunEvent, now
from app.domains.recurrence import utc
from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from .telegram_command_errors import describe, safe_code
from .telegram_models import TelegramGuestJob, TelegramIntegration, TelegramPersonalJob
from .telegram_personal import TELEGRAM_DEFAULT_SOURCES, authorize
from .telegram_run_journal import (
    RunPage,
    RunSummary,
    journal_query,
    safe_label,
    summarize,
)
from .telegram_trace_origin import DeliveredAnswer, delivered_origin
from .telegram_trace_steps import TOOL_LABELS

PAGE = "/telegram/answer-trace"
API_PREFIX = "/api/v1" + PAGE
STATIC_PATHS = frozenset({PAGE, f"{PAGE}/", f"{PAGE}/app.js", f"{PAGE}/style.css"})
STATIC_DIR = Path(__file__).with_name("answer_trace_static")
MAX_AGE = 3600
_MILLISECOND = timedelta(milliseconds=1)
MAX_STEPS = 100
MAX_STEP_SOURCES = 10
MAX_MEMORY_REFS = 200
MAX_QUESTION = 4000
MAX_ANSWER = 20000
EVENT_TYPES = ("ai.run.started", "ai.run.completed", "ai.run.failed", "ai.tool.requested", "ai.tool.result")
# A tuple compares by equality, so a malformed dict or list outcome never raises on lookup.
COMPLETED_OUTCOMES = ("reply", "no_reply", "handoff", "completed")
Outcome = Literal["reply", "no_reply", "handoff", "completed", "failed", "blocked", "cancelled", "running", "unknown"]
# Fixed labels only: raw group search words and sender names never reach the card.
GROUP_FILTER_LABELS = {"query": "по словам", "sender": "по отправителю", "has_photo": "только фото",
                       "before_message_id": "продолжение"}


class _TraceRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                raise _error(422, "VALIDATION_ERROR", "Invalid journal parameters") from None
            except HTTPException:
                raise
            except Exception:  # noqa: BLE001 - do not serialize errors containing persisted payloads
                return JSONResponse(
                    status_code=500,
                    content={"detail": {"code": "INTERNAL_ERROR", "message": "Answer trace unavailable"}},
                )

        return handle


router = APIRouter(route_class=_TraceRoute)
static_router = APIRouter(include_in_schema=False)


class TraceSource(BaseModel):
    url: str = Field(max_length=2048)
    title: str = Field(max_length=300)


class TraceStep(BaseModel):
    id: str
    kind: str
    label: str
    query: str | None = Field(max_length=2000)
    status: Literal["pending", "completed", "failed"]
    sources: list[TraceSource] = Field(default_factory=list, max_length=MAX_STEP_SOURCES)


class TraceMemoryFact(BaseModel):
    id: str
    text: str
    version: int


class TraceError(BaseModel):
    code: str
    message: str
    sensitive_categories: list[str] = Field(default_factory=list)
    sensitive_sources: list[str] = Field(default_factory=list)


class AnswerTraceOut(BaseModel):
    usage: RunSummary
    run_id: UUID
    duration_ms: int | None
    model: str
    steps: list[TraceStep] = Field(max_length=MAX_STEPS)
    sources: list[TraceSource] = Field(max_length=MAX_STEPS * MAX_STEP_SOURCES)
    history_message_count: int | None
    memory_facts: list[TraceMemoryFact] = Field(max_length=MAX_MEMORY_REFS)
    # The owner's own message and the saved reply; model reasoning and tool output stay private.
    question: str | None = Field(default=None, max_length=MAX_QUESTION)
    quote: str | None = Field(default=None, max_length=MAX_QUESTION)
    answer: str | None = Field(default=None, max_length=MAX_ANSWER)
    asked_at: datetime | None = None
    status: str
    channel: str
    provider: str
    provider_called: bool | None = None
    outcome: Outcome | None = None
    chat_title: str | None = Field(default=None, max_length=200)
    # A handoff note the model wrote for the owner; never a reply's private text.
    outcome_note: str | None = Field(default=None, max_length=2000)
    error: TraceError | None = None


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def _unauthorized() -> HTTPException:
    return _error(401, "UNAUTHORIZED", "Invalid Telegram Mini App authentication")


def _unique_fields(pairs: list[tuple[str, str]]) -> dict[str, str]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate fields")
    return fields


def _init_data(request: Request) -> tuple[int, bytes, str]:
    values = request.headers.getlist("authorization")
    if len(values) != 1:
        raise _unauthorized()
    scheme, _, data = values[0].partition(" ")
    if (scheme.lower() != "tma" or not 0 < len(data) <= 8192
            or not data.isascii() or any(not 33 <= ord(char) <= 126 for char in data)
            or re.search(r"%(?![0-9a-fA-F]{2})", data)):
        raise _unauthorized()

    try:
        fields = _unique_fields(parse_qsl(data, strict_parsing=True, keep_blank_values=True,
                                          errors="strict", max_num_fields=32))
        supplied = fields.pop("hash")
        auth_date = fields["auth_date"]
        if (not re.fullmatch(r"[0-9a-f]{64}", supplied) or not re.fullmatch(r"[0-9]{1,12}", auth_date)
                or not 0 <= int(time.time()) - int(auth_date) <= MAX_AGE
                or any(not re.fullmatch(r"[a-zA-Z0-9_]+", key) or "\r" in value or "\n" in value
                       for key, value in fields.items())):
            raise ValueError("Invalid signed fields")
        user = json.loads(fields["user"], object_pairs_hook=_unique_fields)
        user_id = user.get("id") if isinstance(user, dict) else None
        if type(user_id) is not int or not 0 < user_id <= 2**52:
            raise ValueError("Invalid Telegram user")
    except (KeyError, ValueError, RecursionError):
        raise _unauthorized() from None

    message = "\n".join(f"{key}={value}" for key, value in sorted(fields.items())).encode()
    return user_id, message, supplied


async def _authenticate(request: Request, db: AsyncSession) -> TelegramIntegration:
    user_id, message, supplied = _init_data(request)
    candidates = await db.scalars(select(TelegramIntegration).where(
        TelegramIntegration.owner_telegram_id == user_id,
        TelegramIntegration.enabled.is_(True),
        TelegramIntegration.deleted_at.is_(None),
        TelegramIntegration.encrypted_token.is_not(None),
    ))
    authenticated = []
    for candidate in candidates:
        encrypted_token = candidate.encrypted_token
        if not encrypted_token:
            continue
        try:
            token = decrypt_secret(encrypted_token)
        except (InvalidTag, ValueError):
            continue
        key = hmac.digest(b"WebAppData", token.encode(), "sha256")
        if hmac.compare_digest(hmac.digest(key, message, "sha256").hex(), supplied):
            authenticated.append(candidate)
    if len(authenticated) != 1:
        raise _unauthorized()
    return authenticated[0]


def _sources(value: object) -> list[TraceSource]:
    if not isinstance(value, list):
        return []
    sources: dict[str, TraceSource] = {}
    for entry in value:
        if not isinstance(entry, dict):
            continue
        url = _safe_source_url(entry.get("url"))
        if url is None or url in sources:
            continue
        title = entry.get("title")
        sources[url] = TraceSource(url=url, title=title[:300] if isinstance(title, str) else "")
        if len(sources) >= MAX_STEP_SOURCES:
            break
    return list(sources.values())


async def _memory_facts(
    db: AsyncSession, run: AIRun, reply_id: str | None,
) -> list[TraceMemoryFact]:
    # Older runs have only their exact prompt link. Never use a neighboring
    # assistant message in a conversation, which may belong to another run.
    message_id = reply_id or run.prompt_message_id
    if not message_id:
        return []
    raw_refs = await db.scalar(select(AIMessage.source_refs_json).where(
        AIMessage.id == message_id,
        AIMessage.conversation_id == run.conversation_id,
        AIMessage.role == ("assistant" if reply_id else "user"),
    ))
    if not isinstance(raw_refs, list):
        return []
    refs: set[tuple[str, int]] = set()
    for ref in raw_refs:
        if not isinstance(ref, dict) or ref.get("kind") != "owner_memory_fact":
            continue
        fact_id, version = ref.get("id"), ref.get("version")
        if isinstance(fact_id, str) and 0 < len(fact_id) <= 36 and type(version) is int and version > 0:
            refs.add((fact_id, version))
        if len(refs) >= MAX_MEMORY_REFS:
            break
    instant = now()
    versions = await active_memory_versions(db, run.owner_id, {fact_id for fact_id, _ in refs}, at=instant)
    active_refs = [(fact_id, version) for fact_id, version in refs if versions.get(fact_id) == version]
    if not active_refs:
        return []
    # Recheck the exact versions and activity at the text read, in case a
    # concurrent memory mutation committed after the provenance check.
    facts = await db.scalars(select(OwnerMemoryFact).where(
        OwnerMemoryFact.owner_id == run.owner_id,
        tuple_(OwnerMemoryFact.id, OwnerMemoryFact.version).in_(active_refs),
        OwnerMemoryFact.deleted_at.is_(None),
        or_(OwnerMemoryFact.expires_at.is_(None), OwnerMemoryFact.expires_at > now()),
    ).order_by(OwnerMemoryFact.id))
    return [TraceMemoryFact(id=fact.id, text=fact.text, version=fact.version) for fact in facts]


def _project_step(steps: dict[str, TraceStep], event: AIRunEvent) -> None:
    tool = event.payload.get("tool")
    call_id = event.payload.get("call_id")
    if not isinstance(tool, str) or tool not in TOOL_LABELS or not isinstance(call_id, str) or not 0 < len(call_id) <= 256:
        return
    step = steps.get(call_id)
    if event.event_type == "ai.tool.requested":
        if step is not None or len(steps) >= MAX_STEPS:
            return
        query = event.payload.get("query")
        if tool == HISTORY_TOOL:
            metadata = history_event_query({
                key: event.payload[key] for key in ("start_at", "end_at", "before_message_id") if key in event.payload
            })
            details = []
            if "start_at" in metadata:
                details.append(f'{metadata["start_at"]} — {metadata["end_at"]}')
            if "before_message_id" in metadata:
                details.append(f'До сообщения {metadata["before_message_id"]}')
            query = "\n".join(details) or None
        steps[call_id] = TraceStep(
            id=event.id, kind=tool, label=TOOL_LABELS[tool],
            query=query[:2000] if tool in {"web_search", HISTORY_TOOL} and isinstance(query, str) else None,
            status="pending",
        )
    elif step is not None and step.kind == tool and step.status == "pending":
        result = event.payload.get("result")
        if isinstance(result, dict):
            step.status = "failed" if "error" in result else "completed"
            if tool == "web_search" and step.status == "completed":
                step.sources = _sources(result.get("sources"))
            elif tool in {HISTORY_TOOL, "read_group_history"} and step.status == "completed":
                count = result.get("count")
                if type(count) is int and 0 <= count <= MAX_HISTORY_MESSAGES:
                    step.label = f"{step.label} · сообщений: {count}"
                scanned = result.get("scanned")
                if tool == "read_group_history" and type(scanned) is int and 0 <= scanned <= 10_000:
                    step.label = f"{step.label} · просмотрено: {scanned}"
                filters = result.get("filters")
                if tool == "read_group_history" and isinstance(filters, list):
                    step.query = ", ".join(label for key, label in GROUP_FILTER_LABELS.items() if key in filters) or None


def _trace_error(payload: dict[str, Any]) -> TraceError:
    code = safe_code(payload.get("code"), "AI_ERROR")

    def allowed(key: str, values: frozenset[str]) -> list[str]:
        raw = payload.get(key)
        return sorted({value for value in raw if isinstance(value, str) and value in values}) if isinstance(raw, list) else []

    return TraceError(code=code, message=describe(code),
                      sensitive_categories=allowed("sensitive_categories", SENSITIVE_CATEGORIES),
                      sensitive_sources=allowed("sensitive_sources", SENSITIVE_SOURCES))


def _withheld(text: str | None) -> str | None:
    """Without a delivered answer, show only text that the egress check would have let out."""
    return text if text and not classify_sensitive_payload(text) else None


def _duration(run: AIRun) -> int | None:
    return (
        max(0, (utc(run.completed_at) - utc(run.started_at)) // _MILLISECOND)
        if run.started_at is not None and run.completed_at is not None else None
    )


@router.get(f"{PAGE}/sessions", response_model=RunPage)
async def sessions(
    request: Request, db: Annotated[AsyncSession, Depends(get_db)],
    cursor: Annotated[str | None, Query(min_length=1, max_length=36)] = None, limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> RunPage:
    integration = await _authenticate(request, db)
    authorize(integration, "ai.personal.read")
    query = journal_query(integration.owner_id)
    if cursor:
        boundary = (await db.execute(query.where(AIRun.id == cursor))).one_or_none()
        if not boundary:
            raise _error(404, "NOT_FOUND", "Session cursor not found")
        query = query.where(tuple_(AIRun.created_at, AIRun.id) < (boundary[0].created_at, boundary[0].id))
    def latest(value: Any, *kinds: str) -> Any:
        return select(value).where(AIRunEvent.run_id == AIRun.id, AIRunEvent.event_type.in_(kinds)).order_by(
            AIRunEvent.sequence.desc()).limit(1).scalar_subquery()

    page = query.add_columns(
        latest(AIRunEvent.payload["model"].as_string(), "ai.run.started"),
        latest(AIRunEvent.payload["code"].as_string(), "ai.run.failed"),
        latest(AIRunEvent.payload["provider_called"].as_boolean(), "ai.run.failed", "ai.run.completed"),
    ).order_by(AIRun.created_at.desc(), AIRun.id.desc()).limit(limit + 1)
    rows = (await db.execute(page)).all()
    items = [summarize(*row) for row in rows[:limit]]
    return RunPage(items=items, next_cursor=items[-1].run_id if len(rows) > limit else None)


async def _app_origin(db: AsyncSession, run: AIRun, chat: AIConversation) -> DeliveredAnswer | None:
    # Both app and Telegram can certify recallable pairs. Only ordinary app prompts
    # have empty source refs. Never fall back to another message in the conversation.
    if chat.deleted_at or chat.project_id or not run.prompt_message_id or not run.recallable_reply_id:
        return None
    ids = {run.prompt_message_id, run.recallable_reply_id}
    if await recallable_message_ids(db, run.owner_id, chat.id, ids) != ids:
        return None
    prompt = await db.get(AIMessage, run.prompt_message_id)
    reply = await db.get(AIMessage, run.recallable_reply_id)
    if prompt and reply and prompt.source_refs_json == []:
        return DeliveredAnswer(prompt.content, reply.content, prompt.created_at)
    return None


@router.get(f"{PAGE}/{{run_id}}", response_model=AnswerTraceOut)
async def answer_trace(
    run_id: str, request: Request, db: Annotated[AsyncSession, Depends(get_db)],
) -> AnswerTraceOut:
    integration = await _authenticate(request, db)
    authorize(integration, "ai.personal.read")
    try:
        parsed_run_id = UUID(run_id)
    except ValueError:
        raise _error(404, "NOT_FOUND", "Answer trace not found") from None

    missing = _error(404, "NOT_FOUND", "Answer trace not found")
    pair = (await db.execute(journal_query(integration.owner_id).where(AIRun.id == str(parsed_run_id)))).one_or_none()
    if not pair:
        raise missing
    run, chat = pair
    delivered = None
    # A run bound to a Telegram job opens only through that job's live, current binding.
    asked = await db.scalar(select(TelegramPersonalJob).where(TelegramPersonalJob.run_id == run.id).limit(1))
    guest = None if asked else await db.scalar(select(TelegramGuestJob).where(TelegramGuestJob.run_id == run.id).limit(1))
    if asked:
        recipient = (asked.recipient_telegram_id, asked.recipient_bot_id)
        required = set(run.tool_scope_json.get("scopes", [])) & (TELEGRAM_DEFAULT_SOURCES | {"knowledge.read"})
        if (chat.deleted_at is not None or asked.conversation_id != chat.id or asked.owner_id != integration.owner_id
                or asked.integration_id != integration.id or asked.deleted_at is not None
                or recipient not in {(None, None), (integration.owner_telegram_id, integration.bot_id)}
                or not required <= set(chat.tool_scope_json.get("scopes", []))):
            raise missing
    elif guest:
        if (chat.deleted_at is not None or guest.conversation_id != chat.id or guest.owner_id != integration.owner_id
                or guest.integration_id != integration.id or guest.deleted_at is not None
                or guest.caller_telegram_id != integration.owner_telegram_id):
            raise missing
    else:
        # A live chat whose grants no longer cover the run hides the whole trace.
        if chat.deleted_at is None and not set(run.tool_scope_json.get("scopes", [])) <= set(
                chat.tool_scope_json.get("scopes", [])):
            raise missing
        delivered = await delivered_origin(db, integration, run, chat)
        if not delivered and chat.deleted_at is None:
            delivered = await _app_origin(db, run, chat)
        # Telegram ledgers and deleted chats have nothing to inspect without their live source.
        if not delivered and chat.deleted_at is not None:
            raise missing

    origin = asked or guest
    # A failed or running job never projects another assistant message as its answer.
    settled = run.status == "completed" and (origin is None or origin.state == "done")
    events = await db.stream_scalars(select(AIRunEvent).where(
        AIRunEvent.run_id == run.id, AIRunEvent.event_type.in_(EVENT_TYPES),
    ).order_by(AIRunEvent.sequence).execution_options(yield_per=100))
    model = run.model
    started_count = completed_count = None
    reply_id = completed_outcome = provider_called = None
    failure: TraceError | None = None
    steps: dict[str, TraceStep] = {}
    async for event in events:
        if not isinstance(event.payload, dict):
            continue
        if event.event_type in {"ai.run.failed", "ai.run.completed"} and isinstance(event.payload.get("provider_called"), bool):
            provider_called = event.payload["provider_called"]
        count = event.payload.get("history_message_count")
        valid_count = count if type(count) is int and count >= 0 else None
        if event.event_type == "ai.run.started":
            started_count = valid_count
            used_model = event.payload.get("model")
            if isinstance(used_model, str) and used_model:
                model = used_model[:150]
        elif event.event_type == "ai.run.completed":
            completed_count = valid_count
            message_id = event.payload.get("reply_message_id")
            if settled and isinstance(message_id, str) and 0 < len(message_id) <= 36:
                reply_id = message_id
            if event.payload.get("outcome") in COMPLETED_OUTCOMES:
                completed_outcome = event.payload["outcome"]
        elif event.event_type == "ai.run.failed":
            failure = _trace_error(event.payload)
        else:
            _project_step(steps, event)

    question: str | None = None
    quote: str | None = None
    answer: str | None = None
    asked_at: datetime | None = None
    note: str | None = None
    if delivered:
        question, quote, answer, asked_at = delivered.question, delivered.quote, delivered.answer, delivered.asked_at
        note = delivered.outcome_note
    elif origin:
        question = asked.text if asked else guest.prompt_text if guest else None
        quote = asked.quote if asked else guest.quote if guest else None
        asked_at = origin.started_at or run.started_at
        answer = await db.scalar(select(AIMessage.content).where(
            AIMessage.id == reply_id, AIMessage.conversation_id == run.conversation_id, AIMessage.role == "assistant",
        )) if reply_id else None
    if failure and "known_secret" in failure.sensitive_categories:
        # A provider credential matched; reading time cannot recognize it, least of all after a rotation.
        question = quote = note = None
    elif failure and failure.code == "SENSITIVE_DATA_BLOCKED":
        located = set(failure.sensitive_sources)
        # Without a located input, any of them may hold the match.
        if not located or located & {"incoming_message", "prompt"}:
            question = None
        if not located or "quoted_message" in located:
            quote = None
    if not answer or run.status != "completed" or failure is not None:
        question, quote = _withheld(question), _withheld(quote)
    note = _withheld(note)

    if delivered and delivered.search_urls is not None:
        steps["business-search"] = TraceStep(
            id=run.id, kind="web_search", label=TOOL_LABELS["web_search"], status="completed",
            query=question[:2000] if question else None, sources=_sources([{"url": url} for url in delivered.search_urls]),
        )
    sources: dict[str, TraceSource] = {}
    for step in steps.values():
        for source in step.sources:
            sources.setdefault(source.url, source)
    summary = summarize(run, chat, model, failure.code if failure else None, provider_called)
    status = safe_label(run.status)
    outcome: Outcome
    if status == "running":
        outcome = "running"
    elif status == "cancelled":
        outcome = "cancelled"
    elif failure:
        outcome = "blocked" if failure.code == "SENSITIVE_DATA_BLOCKED" else "failed"
    elif status == "failed":
        outcome = "failed"
    elif completed_outcome:
        outcome = completed_outcome
    elif status == "completed":
        outcome = "reply" if answer else "completed"
    else:
        outcome = "unknown"
    return AnswerTraceOut(
        usage=summary, status=status, channel=summary.channel, provider=summary.provider,
        provider_called=summary.provider_called, outcome=outcome, error=failure,
        chat_title=delivered.chat_title[:200] if delivered and delivered.chat_title else None,
        outcome_note=note[:2000] if note else None,
        question=question[:MAX_QUESTION] if question else None,
        quote=quote[:MAX_QUESTION] if quote else None,
        answer=answer[:MAX_ANSWER] if isinstance(answer, str) and answer else None,
        asked_at=utc(asked_at) if asked_at else None,
        run_id=parsed_run_id, duration_ms=_duration(run), model=safe_label(model),
        steps=list(steps.values()), sources=list(sources.values()),
        history_message_count=completed_count if completed_count is not None else started_count,
        memory_facts=await _memory_facts(db, run, reply_id) if origin else [],
    )


@static_router.get(PAGE, response_class=FileResponse)
@static_router.get(f"{PAGE}/", response_class=FileResponse)
async def answer_trace_page() -> FileResponse:
    return _static_file("index.html", "text/html")


@static_router.get(f"{PAGE}/app.js", response_class=FileResponse)
async def answer_trace_js() -> FileResponse:
    return _static_file("app.js", "text/javascript")


@static_router.get(f"{PAGE}/style.css", response_class=FileResponse)
async def answer_trace_css() -> FileResponse:
    return _static_file("style.css", "text/css")


def _static_file(filename: str, media_type: str) -> FileResponse:
    path = STATIC_DIR / filename
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type=media_type)
