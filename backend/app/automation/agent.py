"""An owner-approved, bounded personal-agent turn for each automation receipt."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any, Literal, get_args
from uuid import UUID

from app.ai import api as ai_api
from app.ai.budget import ProviderBudget
from app.ai.calendar_tools import register_free_time
from app.ai.chat_history_tools import register_chat_history
from app.ai.chat_support import history_source_refs, owner_timezone
from app.ai.crypto import decrypt_secret
from app.ai.defaults import feature_provider
from app.ai.egress import ensure_safe_request
from app.ai.errors import (
    AIError,
    BudgetExceeded,
    ModelUnavailable,
    PolicyDenied,
    ToolValidationError,
)
from app.ai.execution import apply_untrusted_boundary
from app.ai.models import (
    Capability,
    ChatMessage,
    PermissionContext,
    ProviderRequest,
    RoutingRequest,
    TaskKind,
    ToolCall,
)
from app.ai.owner_agent import owner_system_prompt
from app.ai.owner_trigger_tools import ReadScope
from app.ai.personal_tools import personal_tool_registry
from app.ai.policy import ServerPolicyEngine
from app.ai.tools import ToolRegistry
from app.ai.turn import run_tool_turn
from app.core.models import (
    AIConversation,
    AIMessage,
    AIRun,
    AutomationExecution,
    AutomationRule,
    now,
    uid,
)
from app.integrations.telegram_models import TelegramIntegration
from app.integrations.telegram_trace_steps import tool_step_recorder
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

PROVIDER_TIMEOUT = 45
READ_SCOPES: frozenset[str] = frozenset(get_args(ReadScope))
TELEGRAM_EVENTS = frozenset({"telegram.message", "telegram.mention"})
SUPPORTED_EVENTS = TELEGRAM_EVENTS | {"schedule.once", "schedule.daily", "task.created", "task.completed", "note.created"}


class PricingRequired(AIError):
    code = "MODEL_PRICING_REQUIRED"


class PersonalAgentArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    instruction: StrictStr = Field(min_length=1, max_length=2000)
    include_title: StrictBool = False
    include_event_text: StrictBool = False
    read_scopes: list[ReadScope] = Field(default_factory=list, max_length=4)
    delivery: Literal["app", "telegram"] = "app"


class PersonalAgentAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["run_personal_agent"]
    args: PersonalAgentArgs


class PersonalAgentPermission:
    name: str = "run_personal_agent"
    required_scope: str = "agent.generate"
    external_effect: bool = True


def authorize(
    action: PersonalAgentAction, context: PermissionContext, trigger_kind: str
) -> None:
    if trigger_kind not in SUPPORTED_EVENTS:
        raise ToolValidationError("Unsupported personal agent event")
    if action.args.include_event_text and trigger_kind not in TELEGRAM_EVENTS:
        raise ToolValidationError("Only Telegram message events have text")
    if not set(action.args.read_scopes) <= context.scopes:
        raise PolicyDenied("Requested data sources are outside the rule policy")
    ServerPolicyEngine().authorize(
        PersonalAgentPermission(),
        ToolCall(action.kind, action.args.model_dump()),
        context,
    )


async def run_agent(
    db: AsyncSession,
    rule: AutomationRule,
    execution: AutomationExecution,
    action: PersonalAgentAction,
    context: PermissionContext,
    payload: dict[str, Any],
) -> None:
    authorize(action, context, rule.trigger_kind)
    version = rule.version
    from_telegram = rule.trigger_kind in TELEGRAM_EVENTS
    scopes = frozenset(action.args.read_scopes)

    async def check_rule() -> None:
        await db.refresh(rule)
        if not rule.enabled or rule.deleted_at or rule.version != version:
            raise PolicyDenied("Automation rule changed")
        if from_telegram:
            from app.integrations.telegram_trigger_events import (
                telegram_event_source_is_current,
            )

            if not await telegram_event_source_is_current(db, rule, payload):
                raise PolicyDenied("Telegram subscription or source changed")

    await check_rule()

    chosen = await feature_provider(db, rule.owner_id, "automation")
    if chosen is None:
        raise ModelUnavailable("Automation provider required")
    provider, secret, model = chosen
    remaining = await ai_api._remaining_monthly_budget(db, rule.owner_id, provider)
    if remaining <= 0:
        raise BudgetExceeded("Automation budget exhausted")
    service = ai_api._service(provider, decrypt_secret(secret.encrypted_value))
    instruction = f"Event: {rule.trigger_kind}\n{action.args.instruction}"
    conversation = AIConversation(id=uid(), owner_id=rule.owner_id, title=rule.name,
                                  tool_scope_json={"origin": "automation", "scopes": sorted(scopes)})
    message = AIMessage(id=uid(), conversation_id=conversation.id, role="user", content=instruction)
    integration_zone = await db.scalar(select(TelegramIntegration.timezone).where(
        TelegramIntegration.owner_id == rule.owner_id, TelegramIntegration.deleted_at.is_(None)))
    timezone = owner_timezone(rule.conditions_json.get("timezone"), integration_zone)
    registry = ToolRegistry(ServerPolicyEngine())
    if scopes:
        registry = personal_tool_registry(db, rule.owner_id, execution.id, timezone=timezone)
        if "calendar.read" in scopes:
            register_free_time(registry, db, rule.owner_id)
        if "chat_history.read" in scopes:
            register_chat_history(registry, db, rule.owner_id, conversation.id, message.id)
    tool_names = tuple(schema["name"] for schema in registry.schemas(scopes))
    messages: tuple[ChatMessage, ...] = (ChatMessage("system", owner_system_prompt(timezone, trigger="automation", tool_names=tool_names)),)
    evidence = {}
    if from_telegram and action.args.include_event_text:
        from app.integrations.telegram_trigger_events import telegram_event_text

        if body := telegram_event_text(rule, payload):
            evidence["telegram_message"] = body
    if not from_telegram and action.args.include_title and isinstance(payload.get("title"), str):
        evidence["title"] = payload["title"][:300]
    if evidence:
        messages += (ChatMessage("user", json.dumps(evidence, ensure_ascii=False), untrusted=True),)
    messages += (ChatMessage("user", instruction),)
    byte_bound = sum(len(message.content.encode()) for message in apply_untrusted_boundary(messages)) + 128
    request = RoutingRequest(
        TaskKind.TOOL_ACTION if scopes else TaskKind.UNKNOWN,
        required_capabilities=frozenset({Capability.TOOL_CALLING}) if scopes else frozenset(),
        context_tokens=byte_bound,
        manual_model=model,
        request_budget=min(Decimal(100), remaining),
    )
    decision = service.select(request)
    spec = next(spec for spec in service.models if spec.model == decision.model)
    prices: dict[str, object] = next((entry for entry in (provider.model_policy_json or {}).get("models", [])
                   if entry.get("name") == decision.model), {})
    if not {"input_cost_per_1k", "output_cost_per_1k"} <= prices.keys() or any(
        not price.is_finite() or price < 0 for price in (spec.input_cost_per_1k, spec.output_cost_per_1k)
    ):
        raise PricingRequired("Set the model's input and output prices for unattended runs")
    ensure_safe_request(ProviderRequest(decision.model, messages))
    db.add(conversation)
    await db.flush()
    db.add(message)
    await db.flush()
    run = AIRun(
        id=execution.id,
        owner_id=rule.owner_id,
        conversation_id=conversation.id,
        prompt_message_id=message.id,
        provider_id=provider.id,
        provider=provider.kind,
        model=decision.model,
        status="unknown",
        started_at=now(),
        cost_estimate=Decimal(0),
        tool_scope_json={"scopes": sorted(scopes)},
        idempotency_key=f"automation:{execution.id}",
    )
    db.add(run)
    # Admission commits the unknown receipt and its reservation together.
    execution.run_status, execution.error_code = "unknown", "PROVIDER_OUTCOME_UNKNOWN"
    service.budget = ProviderBudget(db, provider, run)

    async def account(_cost: Decimal, input_tokens: int, output_tokens: int) -> None:
        run.token_counts = {"input": input_tokens, "output": output_tokens}
        await db.commit()

    async def check_grants() -> None:
        await check_rule()
        await db.refresh(conversation)
        if conversation.deleted_at or conversation.project_id or not scopes <= set((conversation.tool_scope_json or {}).get("scopes", [])):
            raise PolicyDenied("Conversation sources changed")

    try:
        async with asyncio.timeout(PROVIDER_TIMEOUT):
            result = await run_tool_turn(
                service,
                UUID(run.id),
                request,
                messages,
                registry,
                PermissionContext(actor=context.actor, scopes=scopes, policy_id=context.policy_id),
                parse_call=ai_api._tool_call,
                on_usage=account,
                on_event=tool_step_recorder(db, run.id) if action.args.delivery == "telegram" else None,
                check_grants=check_grants,
                max_steps=4 if scopes else 1,
            )
        if result.followup_pending or not result.text.strip():
            raise ToolValidationError("Agent did not return a text reply")
        run.status, run.completed_at, run.model = "completed", now(), result.model
        # Start the completion transaction before the SQLite savepoint.
        await db.flush()
        await check_grants()
        answer = AIMessage(conversation_id=conversation.id, role="assistant", content=result.text.strip(),
                           source_refs_json=history_source_refs((), result.source_scopes,
                                                                isolated=bool(evidence) or result.recalled_history))
        async with db.begin_nested():
            db.add(answer)
            if action.args.delivery == "telegram":
                from app.integrations.telegram_agent_delivery import enqueue_agent_reply

                await enqueue_agent_reply(db, rule, execution, answer)
    except Exception:
        run.status, run.completed_at = "failed", now()
        raise
