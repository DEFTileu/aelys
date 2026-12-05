"""Owner-scoped accounting projection for the Telegram Mini App."""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Literal

from app.ai.chat_history_tools import _live_project
from app.ai.egress import SensitiveDataBlocked, ensure_safe_payload
from app.core.models import AIConversation, AIRun
from app.domains.recurrence import utc
from pydantic import BaseModel, field_serializer
from sqlalchemy import Select, select

from .telegram_command_errors import safe_code

CHANNELS = {
    "Telegram assistant": "Telegram",
    "Telegram guest": "Telegram Guest",
    "Telegram group": "Telegram Group",
    "TelegramBusiness": "Telegram Business",
    "TelegramBusinessCommand": "Telegram Business",
    "Telegram task suggestion": "Telegram",
}


class RunSummary(BaseModel):
    run_id: str
    conversation_id: str
    channel: str
    status: str
    created_at: datetime
    provider: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    budget_amount: Decimal | None
    budget_kind: Literal["reserved_estimate", "budget_accounting"] | None
    error_code: str | None = None
    provider_called: bool | None = None

    @field_serializer("budget_amount", when_used="json-unless-none")
    def decimal_string(self, value: Decimal) -> str:
        return format(value, "f")


class RunPage(BaseModel):
    items: list[RunSummary]
    next_cursor: str | None


def journal_query(owner_id: str) -> Select[AIRun, AIConversation]:
    return select(AIRun, AIConversation).join(AIConversation, AIConversation.id == AIRun.conversation_id).where(
        AIRun.owner_id == owner_id, AIRun.deleted_at.is_(None),
        AIConversation.owner_id == owner_id, _live_project(owner_id),
    )


def safe_label(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/+:-]{0,149}", value):
        return "unknown"
    try:
        ensure_safe_payload(value)
    except SensitiveDataBlocked:
        return "unknown"
    return value


def summarize(run: AIRun, chat: AIConversation, started_model: object, error_code: object = None,
              provider_called: object = None) -> RunSummary:
    counts = run.token_counts if isinstance(run.token_counts, dict) else {}

    def count(key: str) -> int | None:
        value = counts.get(key)
        return value if type(value) is int and value >= 0 else None

    incoming, outgoing = count("input"), count("output")
    # A zero column default on a legacy row is no evidence that usage was recorded.
    amount = run.cost_estimate if run.cost_estimate or incoming is not None or outgoing is not None else None
    budget_kind: Literal["reserved_estimate", "budget_accounting"] | None = None
    if amount is not None:
        budget_kind = "reserved_estimate" if counts.get("billing") == "reserved_estimate" else "budget_accounting"
    channel = CHANNELS.get(chat.title, "AI")
    if (chat.tool_scope_json or {}).get("origin") == "automation":
        channel = "Automation"
    model = started_model if isinstance(started_model, str) and started_model else run.model
    if not isinstance(provider_called, bool):
        # Recorded usage proves a provider response even for runs older than this field.
        provider_called = True if incoming is not None or outgoing is not None else None
    return RunSummary(run_id=run.id, conversation_id=chat.id, channel=channel, status=safe_label(run.status),
                      created_at=utc(run.created_at), provider=safe_label(run.provider), model=safe_label(model),
                      input_tokens=incoming, output_tokens=outgoing, budget_amount=amount, budget_kind=budget_kind,
                      error_code=safe_code(error_code, "AI_ERROR") if isinstance(error_code, str) else None,
                      provider_called=provider_called)
