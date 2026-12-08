"""Очередь новостей разработки для каждой площадки."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0061_development_platforms"
down_revision = "0060_telegram_form_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publication_development_platform_releases",
        sa.Column(
            "platform_id", sa.Uuid(), sa.ForeignKey("publication_platforms.id"), primary_key=True
        ),
        sa.Column(
            "draft_id", sa.Uuid(), sa.ForeignKey("publication_schedules.draft_id"), primary_key=True
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_development_platform_day",
        "publication_development_platform_releases",
        ["platform_id", "started_at"],
    )
    op.add_column("publication_automatic_intents", sa.Column("development_target", JSONB()))
    op.execute("""
        INSERT INTO publication_development_platform_releases (platform_id, draft_id, started_at)
        SELECT d.platform_id, a.draft_id, min(a.started_at)
        FROM (
            SELECT draft_id, destination_id, reserved_at AS started_at
            FROM publication_automatic_attempts
            UNION ALL
            SELECT draft_id, destination_id, started_at
            FROM publication_manual_attempts WHERE started_at IS NOT NULL
        ) a
        JOIN publication_development_releases r ON r.draft_id = a.draft_id
        JOIN publication_destinations d ON d.id = a.destination_id
        GROUP BY d.platform_id, a.draft_id
    """)


def downgrade() -> None:
    op.drop_column("publication_automatic_intents", "development_target")
    op.drop_table("publication_development_platform_releases")
