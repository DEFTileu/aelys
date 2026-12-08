"""Store Telegram group media, message revisions, and confirmation references."""

import sqlalchemy as sa
from alembic import op

revision = "0071_telegram_group_media"
down_revision = "0070_telegram_trace_origin"
branch_labels = None
depends_on = None

TABLE = "telegram_group_messages"
INTEGRATIONS = "telegram_integrations"
SERPER_KEY = "encrypted_serper_api_key"


def upgrade() -> None:
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    for column in (
        sa.Column("media_kind", sa.String(16), nullable=True),
        sa.Column("media_metadata", sa.Text(), nullable=True),
        sa.Column("content_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("sender_telegram_id", sa.BigInteger(), nullable=True),
        sa.Column("prompt_message_id", sa.BigInteger(), nullable=True),
    ):
        if column.name not in existing:
            op.add_column(TABLE, column)
    if not any(column["name"] == SERPER_KEY for column in sa.inspect(op.get_bind()).get_columns(INTEGRATIONS)):
        op.add_column(INTEGRATIONS, sa.Column(SERPER_KEY, sa.Text(), nullable=True))


def downgrade() -> None:
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    present = existing.intersection((
        "media_kind", "media_metadata", "content_revision", "sender_telegram_id", "prompt_message_id",
    ))
    if present:
        with op.batch_alter_table(TABLE) as batch:
            for column in sorted(present):
                batch.drop_column(column)
    if any(column["name"] == SERPER_KEY for column in sa.inspect(op.get_bind()).get_columns(INTEGRATIONS)):
        if op.get_bind().dialect.name == "sqlite":
            with op.batch_alter_table(INTEGRATIONS) as batch:
                batch.drop_column(SERPER_KEY)
        else:
            op.drop_column(INTEGRATIONS, SERPER_KEY)
