"""Versioned alarm delivery and idempotent cancellation."""

import sqlalchemy as sa
from alembic import op

revision = "0069_alarm_cancellation"
down_revision = "0068_merge_personal_agent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fresh installations start with current ORM metadata in the initial migration.
    schema = sa.inspect(op.get_bind())
    columns = {column["name"] for column in schema.get_columns("owner_alarms")}
    if "version" not in columns:
        op.add_column("owner_alarms", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    if "cancel_key" not in columns:
        op.add_column("owner_alarms", sa.Column("cancel_key", sa.String(36)))
    if "ix_owner_alarms_cancel_key" not in {index["name"] for index in schema.get_indexes("owner_alarms")}:
        op.create_index("ix_owner_alarms_cancel_key", "owner_alarms", ["cancel_key"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_owner_alarms_cancel_key", table_name="owner_alarms")
    op.drop_column("owner_alarms", "cancel_key")
    op.drop_column("owner_alarms", "version")
