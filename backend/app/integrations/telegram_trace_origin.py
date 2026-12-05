"""Resolve owner-only cards from the exact origin of a delivered Telegram answer."""

from dataclasses import dataclass
from datetime import datetime

from app.core.models import AIConversation, AIMessage, AIRun
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from .telegram_agent_delivery import bound_reply
from .telegram_context import valid_refs
from .telegram_models import (
    TelegramAgentReply,
    TelegramBusinessCommand,
    TelegramBusinessConnection,
    TelegramBusinessMessage,
    TelegramGroup,
    TelegramGroupMessage,
    TelegramIntegration,
)


@dataclass(frozen=True)
class DeliveredAnswer:
    question: str
    answer: str
    asked_at: datetime | None
    quote: str | None = None
    search_urls: tuple[str, ...] | None = None


async def delivered_origin(db: AsyncSession, item: TelegramIntegration, run: AIRun,
                           chat: AIConversation) -> DeliveredAnswer | None:
    if chat.project_id is not None:
        return None
    if chat.deleted_at is None:
        receipt = await db.get(TelegramAgentReply, run.id)
        if not receipt or not receipt.delivered or receipt.integration_id != item.id:
            return None
        bound = await bound_reply(db, item.id, run.id)
        if not bound:
            return None
        _, answer_text, _ = bound
        prompt = await db.scalar(select(AIMessage.content).where(
            AIMessage.id == run.prompt_message_id, AIMessage.role == "user", AIMessage.conversation_id == chat.id,
        ))
        return DeliveredAnswer(prompt, answer_text, run.started_at) if prompt else None

    if chat.title == "Telegram group":
        question = TelegramGroupMessage
        answer = aliased(TelegramGroupMessage)
        row = (await db.execute(select(question, answer).join(
            TelegramGroup, TelegramGroup.id == question.group_id,
        ).join(answer, (answer.group_id == question.group_id) & (answer.reply_to_id == question.message_id)
               & (answer.thread_id == question.thread_id)).where(
            TelegramGroup.integration_id == item.id, TelegramGroup.conversation_id == run.conversation_id,
            question.run_id == run.id, question.reply_state == "sent", answer.run_id == run.id,
            answer.reply_state == "none",
        ))).one_or_none()
        return DeliveredAnswer(row[0].body, row[1].body, row[0].sent_at) if row else None

    source = TelegramBusinessMessage
    connection = TelegramBusinessConnection
    scope = select(source).join(connection, connection.id == source.business_connection_id).where(
        source.integration_id == item.id, source.owner_id == item.owner_id, source.deleted_at.is_(None),
        connection.integration_id == item.id, connection.owner_id == item.owner_id,
        connection.telegram_user_id == item.owner_telegram_id, connection.enabled.is_(True),
    )
    if chat.title == "TelegramBusinessCommand":
        command = TelegramBusinessCommand
        pair = (await db.execute(scope.add_columns(command, connection).join(command, command.source_message_id == source.id)
            .where(command.run_id == run.id, command.owner_id == item.owner_id, command.integration_id == item.id,
                   command.business_connection_id == source.business_connection_id, command.chat_id == source.chat_id,
                   command.telegram_message_id == source.telegram_message_id, source.direction == "outbound",
                   source.sender_id == item.owner_telegram_id, source.version == command.source_version + 1,
                   command.state == "sent", command.kind.in_(("ask", "search")), command.deleted_at.is_(None)))).one_or_none()
        if pair:
            message, job, binding = pair
            if binding.rights.get("can_reply") is True and job.answer and await valid_refs(db, item, job, job.knowledge_refs):
                urls = None
                if job.kind == "search":
                    count = run.tool_scope_json.get("search_source_count")
                    urls = tuple(job.answer.rsplit("\n\n", count)[1:]) if type(count) is int and 0 < count <= 2 else ()
                return DeliveredAnswer(job.query, job.answer, message.sent_at, job.quote, urls)
    elif chat.title == "TelegramBusiness":
        sent = (await db.execute(scope.add_columns(connection).where(
            source.draft_run_id == run.id, source.draft_status == "sent", source.reply_message_id.is_not(None),
            source.direction == "inbound", source.sender_id == source.chat_id,
        ))).one_or_none()
        if sent and sent[1].rights.get("can_reply") is True:
            message = sent[0]
            answer_text = message.draft_text or (
                f"Стикер {message.draft_sticker_emoji or ''}".strip() if message.draft_sticker else ""
            )
            if answer_text:
                return DeliveredAnswer(message.text, answer_text, message.sent_at)
    return None
