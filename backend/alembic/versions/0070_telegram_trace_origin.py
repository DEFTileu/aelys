"""Bind a Business draft and a successful scheduled delivery to their AI runs."""

import sqlalchemy as sa
from alembic import op

revision = "0070_telegram_trace_origin"
down_revision = "0069_alarm_cancellation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = sa.inspect(op.get_bind())
    table = "telegram_business_messages"
    if "draft_run_id" not in {col["name"] for col in schema.get_columns(table)}:
        op.add_column(table, sa.Column("draft_run_id", sa.String(36)))
    index = "ix_telegram_business_messages_draft_run_id"
    if index not in {idx["name"] for idx in schema.get_indexes(table)}:
        op.create_index(index, table, ["draft_run_id"])
    group_index = "ix_telegram_group_messages_run_id"
    if group_index not in {idx["name"] for idx in schema.get_indexes("telegram_group_messages")}:
        op.create_index(group_index, "telegram_group_messages", ["run_id"])
    if "delivered" not in {col["name"] for col in schema.get_columns("telegram_agent_replies")}:
        op.add_column("telegram_agent_replies", sa.Column("delivered", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_index("ix_telegram_group_messages_run_id", table_name="telegram_group_messages")
    op.drop_column("telegram_agent_replies", "delivered")
    op.drop_index("ix_telegram_business_messages_draft_run_id", table_name="telegram_business_messages")
    op.drop_column("telegram_business_messages", "draft_run_id")
