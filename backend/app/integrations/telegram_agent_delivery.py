"""Private owner enrollment and at-most-once delivery of an automation answer."""
from datetime import datetime
from typing import Literal

from app.ai.crypto import decrypt_secret
from app.ai.errors import ToolValidationError
from app.core import db as database
from app.core.models import (
    AIConversation,
    AIMessage,
    AIRun,
    AutomationExecution,
    AutomationRule,
    now,
    uid,
)
from app.domains.recurrence import utc
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .telegram_answer_format import answer_trace_url, presented_answer_message
from .telegram_models import (
    TelegramAgentEnrollment,
    TelegramAgentReply,
    TelegramIntegration,
)
from .telegram_personal import authorize
from .telegram_reminders import _insert, quiet_delivery_at
from .telegram_transport import TelegramError


class TelegramBindingRequired(ToolValidationError):
    code = "TELEGRAM_BINDING_REQUIRED"


async def configure_rule_delivery(
    db: AsyncSession, rule: AutomationRule, delivery: Literal["app", "telegram"],
) -> None:
    """Enroll in the caller's rule transaction. Never expose routing in action args."""
    await db.flush()
    if delivery == "app":
        await db.execute(delete(TelegramAgentEnrollment).where(TelegramAgentEnrollment.rule_id == rule.id))
        return
    if delivery != "telegram":
        raise ToolValidationError("Unknown agent reply delivery")
    item = await db.scalar(select(TelegramIntegration).where(
        TelegramIntegration.owner_id == rule.owner_id, TelegramIntegration.enabled.is_(True),
        TelegramIntegration.deleted_at.is_(None), TelegramIntegration.encrypted_token.is_not(None),
        TelegramIntegration.owner_telegram_id > 0, TelegramIntegration.bot_id > 0,
    ).with_for_update().execution_options(populate_existing=True))
    if not item or not item.encrypted_token:
        raise TelegramBindingRequired("Bind your Telegram private chat before enabling reply delivery")
    binding = {"integration_id": item.id, "bot_id": item.bot_id, "recipient_id": item.owner_telegram_id,
               "generation": uid(), "enrolled_at": now()}
    await db.execute(_insert(db, TelegramAgentEnrollment).values(rule_id=rule.id, **binding)
                     .on_conflict_do_update(index_elements=["rule_id"], set_=binding))


def _consented(rule: AutomationRule) -> bool:
    match rule.actions_json:
        case [{"kind": "run_personal_agent", "args": {"delivery": "telegram"}}]:
            return rule.enabled and rule.deleted_at is None and rule.policy_ref == "personal_agent"
    return False


async def enqueue_agent_reply(
    db: AsyncSession, rule: AutomationRule, execution: AutomationExecution, answer_message: AIMessage,
) -> None:
    """Write the exact assistant message pointer in the completion transaction."""
    if not _consented(rule) or execution.rule_id != rule.id or execution.owner_id != rule.owner_id:
        return
    await db.flush()
    binding = await db.get(TelegramAgentEnrollment, rule.id, populate_existing=True)
    if binding and utc(binding.enrolled_at) <= utc(execution.started_at) and answer_message.role == "assistant":
        await db.execute(_insert(db, TelegramAgentReply).values(
            execution_id=execution.id, message_id=answer_message.id, integration_id=binding.integration_id,
            generation=binding.generation, rule_version=rule.version,
        ).on_conflict_do_nothing(index_elements=["execution_id"]))


async def bound_reply(
    db: AsyncSession, integration_id: str, execution_id: str,
) -> tuple[TelegramIntegration, str, int] | None:
    statement = (select(AutomationRule, TelegramIntegration, AIMessage.content,
        TelegramAgentEnrollment.recipient_id, AIRun.tool_scope_json, AIConversation.tool_scope_json).select_from(TelegramAgentReply)
        .join(AutomationExecution, AutomationExecution.id == TelegramAgentReply.execution_id)
        .join(AutomationRule, AutomationRule.id == AutomationExecution.rule_id)
        .join(TelegramAgentEnrollment, TelegramAgentEnrollment.rule_id == AutomationRule.id)
        .join(TelegramIntegration, TelegramIntegration.id == TelegramAgentEnrollment.integration_id)
        .join(AIRun, AIRun.id == AutomationExecution.id)
        .join(AIConversation, AIConversation.id == AIRun.conversation_id)
        .join(AIMessage, AIMessage.id == TelegramAgentReply.message_id)
        .where(TelegramAgentReply.execution_id == execution_id,
            TelegramAgentReply.integration_id == integration_id, AIConversation.project_id.is_(None),
            TelegramAgentEnrollment.generation == TelegramAgentReply.generation,
            AutomationRule.version == TelegramAgentReply.rule_version,
            TelegramIntegration.id == integration_id, TelegramIntegration.enabled.is_(True),
            TelegramIntegration.deleted_at.is_(None), TelegramIntegration.encrypted_token.is_not(None),
            TelegramIntegration.owner_telegram_id == TelegramAgentEnrollment.recipient_id,
            TelegramIntegration.bot_id == TelegramAgentEnrollment.bot_id,
            AutomationRule.owner_id == TelegramIntegration.owner_id,
            AutomationExecution.owner_id == AutomationRule.owner_id,
            AutomationExecution.run_status == "completed", AutomationExecution.error_code.is_(None),
            AIRun.owner_id == AutomationRule.owner_id, AIRun.deleted_at.is_(None),
            AIRun.idempotency_key == f"automation:{execution_id}", AIRun.status == "completed",
            AIConversation.owner_id == AutomationRule.owner_id, AIConversation.deleted_at.is_(None),
            AIMessage.conversation_id == AIConversation.id, AIMessage.role == "assistant",
        ).execution_options(populate_existing=True))
    row = (await db.execute(statement)).one_or_none()
    if row is None:
        return None
    rule, item, text, recipient, grant_at_run, current_grant = row
    if not set(grant_at_run.get("scopes", [])) <= set(current_grant.get("scopes", [])):
        return None
    return (item, text, recipient) if _consented(rule) else None


async def deliver_agent_replies(integration_id: str, *, at: datetime | None = None) -> None:
    from . import telegram_service as service

    async with database.SessionLocal() as db:
        item = await db.get(TelegramIntegration, integration_id)
        if item is None:
            return
        due = or_(TelegramAgentReply.retry_at.is_(None), TelegramAgentReply.retry_at <= utc(at or now()))
        pending = select(TelegramAgentReply.execution_id).where(
            TelegramAgentReply.integration_id == integration_id, TelegramAgentReply.claimed.is_(False), due,
        ).order_by(TelegramAgentReply.execution_id).limit(20)
        for execution_id in (await db.scalars(pending)).all():
            instant = utc(at or now())
            await db.refresh(item)
            if quiet_delivery_at(item, instant) > instant:
                return
            claim = await db.scalar(update(TelegramAgentReply).where(
                TelegramAgentReply.execution_id == execution_id, TelegramAgentReply.claimed.is_(False), due,
            ).values(claimed=True).returning(TelegramAgentReply.execution_id))
            # Telegram has no idempotency key. A crash after this commit leaves the reply in the app.
            await db.commit()
            if claim is None:
                continue
            row = await bound_reply(db, integration_id, execution_id)
            if row is None:
                continue
            item, text, recipient = row
            if not item.encrypted_token or not text.strip():
                continue
            instant = utc(at or now())
            if quiet_delivery_at(item, instant) > instant:
                # Quiet hours started between claim and recheck. No request was attempted.
                await db.execute(update(TelegramAgentReply).where(
                    TelegramAgentReply.execution_id == execution_id,
                ).values(claimed=False))
                await db.commit()
                return
            try:
                authorize(item, "telegram.notify_owner", external=True)
                async with service.TelegramClient(decrypt_secret(item.encrypted_token)) as client:
                    wire, entities = presented_answer_message(text, answer_trace_url(item.bot_username, execution_id))
                    receipt = await client.send_message(recipient, wire, entities=entities)
                if type(receipt.get("message_id")) is int and receipt["message_id"] > 0:
                    await db.execute(update(TelegramAgentReply).where(
                        TelegramAgentReply.execution_id == execution_id,
                    ).values(delivered=True))
                    await db.commit()
            except TelegramError as error:
                if retry := error.retry_send_at(utc(at or now())):
                    await db.execute(update(TelegramAgentReply).where(
                        TelegramAgentReply.execution_id == execution_id, TelegramAgentReply.claimed.is_(True),
                    ).values(claimed=False, retry_at=retry))
                    await db.commit()
            except Exception:  # noqa: BLE001 - the claim is terminal, and transport details are private
                service.logger.info("Telegram agent reply delivery unavailable")
