"""Resolve owner-only cards from the exact Telegram origin of a run.

A delivered answer certifies its question and answer. A run that ended without
a delivered answer still resolves to its live source message, with no answer.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime

from app.core.models import AIConversation, AIMessage, AIRun
from app.domains.recurrence import utc
from sqlalchemy import Select, and_, or_, select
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
    answer: str | None
    asked_at: datetime | None
    quote: str | None = None
    search_urls: tuple[str, ...] | None = None
    chat_title: str | None = None
    # Only a handoff note written for the owner; never present on a reply.
    outcome_note: str | None = None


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
        # An edit clears the question's run, so an edited question resolves to nothing.
        row = (await db.execute(select(question, answer).join(
            TelegramGroup, TelegramGroup.id == question.group_id,
        ).outerjoin(answer, (answer.group_id == question.group_id) & (answer.reply_to_id == question.message_id)
                    & (answer.thread_id == question.thread_id) & (answer.run_id == run.id)
                    & (answer.reply_state == "none") & (question.reply_state == "sent")).where(
            TelegramGroup.integration_id == item.id, TelegramGroup.conversation_id == run.conversation_id,
            # The bot's own reply row shares the run but never awaits a reply itself.
            question.run_id == run.id, question.reply_state != "none",
        ))).one_or_none()
        if not row:
            return None
        # A failed run's fallback notice is never an answer to its question.
        asked = row[0].body or ("[фото]" if row[0].media_kind == "photo" else "")
        reply = row[1].body if row[1] and run.status == "completed" else None
        return DeliveredAnswer(asked, reply, row[0].sent_at)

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
                   command.telegram_message_id == source.telegram_message_id,
                   source.sender_id == item.owner_telegram_id, command.kind.in_(("ask", "search")),
                   command.deleted_at.is_(None),
                   # A published answer edits the source once; an unpublished command's source is unchanged.
                   or_(and_(command.state == "sent", source.direction == "outbound",
                            source.version == command.source_version + 1),
                       and_(command.state != "sent", source.direction == "owner",
                            source.version == command.source_version))))).one_or_none()
        if pair and pair[2].rights.get("can_reply") is True:
            message, job, _ = pair
            if job.state != "sent":
                return DeliveredAnswer(job.query, None, message.sent_at, job.quote, chat_title=message.chat_title or None)
            if job.answer and await valid_refs(db, item, job, job.knowledge_refs):
                urls = None
                if job.kind == "search":
                    count = run.tool_scope_json.get("search_source_count")
                    urls = tuple(job.answer.rsplit("\n\n", count)[1:]) if type(count) is int and 0 < count <= 2 else ()
                return DeliveredAnswer(job.query, job.answer, message.sent_at, job.quote, urls,
                                       chat_title=message.chat_title or None)
    elif chat.title == "TelegramBusiness":
        # Edits, deletions and owner-edited sends clear draft_run_id; an unlinked run falls back to its binding.
        inbound = scope.add_columns(connection).where(source.direction == "inbound", source.sender_id == source.chat_id)
        linked = (await db.execute(inbound.where(source.draft_run_id == run.id))).one_or_none()
        if not linked:
            return await _earlier_business_attempt(db, inbound, run)
        if linked[1].rights.get("can_reply") is not True:
            return None
        message = linked[0]
        title = message.chat_title or None
        if message.draft_status != "sent":
            note = message.owner_note if message.draft_status == "handoff" else None
            return DeliveredAnswer(message.text, None, message.sent_at, chat_title=title, outcome_note=note)
        if message.reply_message_id is not None:
            answer_text = message.draft_text or (
                f"Стикер {message.draft_sticker_emoji or ''}".strip() if message.draft_sticker else ""
            )
            if answer_text:
                return DeliveredAnswer(message.text, answer_text, message.sent_at, chat_title=title)
    return None


async def _earlier_business_attempt(db: AsyncSession, inbound: Select, run: AIRun) -> DeliveredAnswer | None:
    """A retry relinks the source. An earlier attempt still opens while the source has not been edited."""
    message_id, text_hash = run.tool_scope_json.get("business_message_id"), run.tool_scope_json.get("business_text_hash")
    if (not isinstance(message_id, str) or not isinstance(text_hash, str)
            or "business_edited_at" not in run.tool_scope_json):
        return None
    found = (await db.execute(inbound.where(TelegramBusinessMessage.id == message_id))).one_or_none()
    if not found or found[1].rights.get("can_reply") is not True:
        return None
    message = found[0]
    edited_at = utc(message.edited_at).isoformat() if message.edited_at else None
    # Any Telegram edit (including reverting text or replacing media) advances edited_at;
    # a later send never shows under an earlier generated draft.
    if (edited_at != run.tool_scope_json.get("business_edited_at")
            or hashlib.sha256((message.text or "").encode()).hexdigest() != text_hash
            or (run.status == "completed" and message.draft_status == "sent")):
        return None
    return DeliveredAnswer(message.text, None, message.sent_at, chat_title=message.chat_title or None)
