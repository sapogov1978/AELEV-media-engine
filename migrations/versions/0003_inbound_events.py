"""Дедупликация входящих вебхуков и тиков планировщика."""

import sqlalchemy as sa
from alembic import op

revision = "0003_inbound_events"
down_revision = "0002_access_and_secrets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inbound_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("external_id", sa.String(36), nullable=False),
        sa.Column("event_name", sa.String(64), nullable=False),
        sa.Column("body_sha256", sa.String(64), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "provider IN ('github', 'telegram', 'tick')", name="ck_inbound_events_provider"
        ),
        sa.UniqueConstraint("provider", "external_id", name="uq_inbound_events_provider_id"),
    )


def downgrade() -> None:
    op.drop_table("inbound_events")
