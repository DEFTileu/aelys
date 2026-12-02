"""Bind private jobs to the Telegram identity verified at ingestion."""
import sqlalchemy as sa
from alembic import op

revision = "0062_telegram_job_recipient"
down_revision = "0061_chat_recall"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The original recipient of existing jobs cannot be reconstructed after rebinding.
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("telegram_personal_jobs")}
    for column in ("recipient_telegram_id", "recipient_bot_id"):
        if column not in columns:
            op.add_column("telegram_personal_jobs", sa.Column(column, sa.BigInteger(), nullable=True))
    # {} was the old private-chat creation default. An explicitly edited list
    # (even []) is authoritative. Do not infer Telegram origin from chat titles.
    conversations = sa.table("ai_conversations", sa.column("id"), sa.column("owner_id"),
                             sa.column("tool_scope_json", sa.JSON()))
    jobs = sa.table("telegram_personal_jobs", sa.column("conversation_id"), sa.column("owner_id"))
    integrations = sa.table("telegram_integrations", sa.column("personal_conversation_id"), sa.column("owner_id"))
    private_chat = sa.or_(
        sa.exists().where(jobs.c.conversation_id == conversations.c.id, jobs.c.owner_id == conversations.c.owner_id),
        sa.exists().where(integrations.c.personal_conversation_id == conversations.c.id,
                          integrations.c.owner_id == conversations.c.owner_id),
    )
    op.execute(conversations.update().where(private_chat, sa.cast(conversations.c.tool_scope_json, sa.String) == "{}")
               .values(tool_scope_json={"scopes": ["calendar.read", "chat_history.read", "notes.read", "tasks.read", "web.search"]}))


def downgrade() -> None:
    with op.batch_alter_table("telegram_personal_jobs") as batch:
        batch.drop_column("recipient_bot_id")
        batch.drop_column("recipient_telegram_id")
