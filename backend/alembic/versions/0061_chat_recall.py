"""Bind explicitly certified chat replies and index recent history lookups."""
import sqlalchemy as sa
from alembic import op

revision = "0061_chat_recall"
down_revision = "0060_companion_weather"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ai_runs", "ix_ai_runs_recallable_reply_id", ["recallable_reply_id"]),
    ("ai_runs", "ix_ai_runs_prompt_message", ["prompt_message_id"]),
    ("ai_runs", "ix_ai_runs_owner_completed", ["owner_id", "completed_at", "id"]),
    ("ai_messages", "ix_ai_messages_chat_role_time", ["conversation_id", "role", "created_at"]),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "recallable_reply_id" not in {c["name"] for c in inspector.get_columns("ai_runs")}:
        with op.batch_alter_table("ai_runs") as batch:
            batch.add_column(sa.Column("recallable_reply_id", sa.String(36), nullable=True))
            batch.create_foreign_key("fk_ai_runs_recallable_reply", "ai_messages", ["recallable_reply_id"], ["id"])
    for table, index, columns in _INDEXES:
        if index not in {i["name"] for i in inspector.get_indexes(table)}:
            op.create_index(index, table, columns)


def downgrade() -> None:
    for table, index, _ in _INDEXES:
        op.drop_index(index, table_name=table)
    with op.batch_alter_table("ai_runs") as batch:
        batch.drop_constraint("fk_ai_runs_recallable_reply", type_="foreignkey")
        batch.drop_column("recallable_reply_id")
