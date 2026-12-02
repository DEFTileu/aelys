"""Join the personal-agent and production schema histories."""

revision = "0068_merge_personal_agent"
down_revision = ("0067_telegram_groups", "0064_agent_delivery")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
