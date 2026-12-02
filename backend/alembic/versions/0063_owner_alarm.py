"""Standalone owner alarms and independently claimed notification channels."""

import sqlalchemy as sa
from alembic import op

revision = "0063_owner_alarm"
down_revision = "0062_telegram_job_recipient"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = sa.inspect(op.get_bind())
    if "message_sent_at" not in {column["name"] for column in schema.get_columns("telegram_personal_jobs")}:
        op.add_column("telegram_personal_jobs", sa.Column("message_sent_at", sa.DateTime(timezone=True), nullable=True))
    if schema.has_table("owner_alarms"):
        return  # Legacy initial revision creates current metadata on a fresh DB.
    op.create_table(
        "owner_alarms",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("notify_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("notified", sa.Boolean(), nullable=False),
        sa.Column("telegram_at", sa.DateTime(timezone=True), index=True),
        sa.Column("integration_id", sa.String(36)),
        sa.Column("recipient_id", sa.BigInteger()),
        sa.Column("bot_id", sa.BigInteger()),
    )
    op.create_index("ix_owner_alarms_pending_due", "owner_alarms", ["notified", "notify_at"])


def downgrade() -> None:
    op.drop_table("owner_alarms")
    with op.batch_alter_table("telegram_personal_jobs") as batch:
        batch.drop_column("message_sent_at")
