"""Keep owner automation delivery enrollment and send claims server-private."""
import sqlalchemy as sa
from alembic import op

revision = "0064_agent_delivery"
down_revision = "0063_owner_alarm"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = sa.inspect(op.get_bind())
    if not schema.has_table("telegram_agent_enrollments"):
        op.create_table(
            "telegram_agent_enrollments",
            sa.Column("rule_id", sa.String(36), sa.ForeignKey("automation_rules.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("generation", sa.String(36), nullable=False),
            sa.Column("integration_id", sa.String(36), sa.ForeignKey("telegram_integrations.id", ondelete="CASCADE"), nullable=False),
            sa.Column("bot_id", sa.BigInteger, nullable=False),
            sa.Column("recipient_id", sa.BigInteger, nullable=False),
            sa.Column("enrolled_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_telegram_agent_enrollments_integration_id", "telegram_agent_enrollments", ["integration_id"])
    if not schema.has_table("telegram_agent_replies"):
        op.create_table(
            "telegram_agent_replies",
            sa.Column("execution_id", sa.String(36), sa.ForeignKey("automation_executions.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("message_id", sa.String(36), sa.ForeignKey("ai_messages.id", ondelete="CASCADE"), nullable=False),
            sa.Column("integration_id", sa.String(36), sa.ForeignKey("telegram_integrations.id", ondelete="CASCADE"), nullable=False),
            sa.Column("generation", sa.String(36), nullable=False),
            sa.Column("rule_version", sa.Integer, nullable=False),
            sa.Column("claimed", sa.Boolean, nullable=False),
            sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_telegram_agent_replies_pending", "telegram_agent_replies", ["integration_id", "claimed", "execution_id"])


def downgrade() -> None:
    op.drop_table("telegram_agent_replies")
    op.drop_table("telegram_agent_enrollments")
