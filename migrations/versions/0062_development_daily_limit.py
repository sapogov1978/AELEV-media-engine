"""Суточный лимит новостей разработки."""

import sqlalchemy as sa
from alembic import op

revision = "0062_development_daily_limit"
down_revision = "0061_development_platforms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "publication_delivery_control",
        sa.Column("development_daily_limit", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_check_constraint(
        "ck_publication_development_daily_limit",
        "publication_delivery_control",
        "development_daily_limit >= 0",
    )

    op.create_table(
        "publication_day_slots",
        sa.Column(
            "platform_id", sa.Uuid(), sa.ForeignKey("publication_platforms.id"), primary_key=True
        ),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), primary_key=True),
        sa.Column("slot_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("slot_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
    )
    # Уже назначенное время выпуска сохраняем при обновлении приложения.
    op.execute("""
        INSERT INTO publication_day_slots (platform_id, day, draft_id, slot_at, slot_until)
        SELECT p.id, timezone(c.editorial_timezone, e.slot_at)::date,
               e.draft_id, e.slot_at, e.slot_until
        FROM publication_external_plan e
        JOIN publication_selections s ON s.draft_id = e.draft_id
        JOIN publication_platforms p ON p.id = ANY(s.platform_ids)
        CROSS JOIN publication_delivery_control c
        WHERE e.slot_until > now() AND NOT e.urgent
    """)
    # После обновления начатый выпуск завершает отправку остальных языковых версий.
    op.execute("""
        INSERT INTO publication_day_slots
            (platform_id, day, draft_id, slot_at, slot_until, started_at)
        SELECT d.platform_id, timezone(c.editorial_timezone, min(a.at))::date,
               a.draft_id, min(a.at), min(a.at) + interval '30 minutes', min(a.at)
        FROM (
            SELECT draft_id, destination_id, reserved_at AS at FROM publication_automatic_attempts
            UNION ALL
            SELECT draft_id, destination_id, started_at FROM publication_manual_attempts
            WHERE started_at IS NOT NULL
        ) a JOIN publication_external_releases r ON r.draft_id = a.draft_id
        JOIN publication_destinations d ON d.id = a.destination_id
        CROSS JOIN publication_delivery_control c
        GROUP BY d.platform_id, a.draft_id, c.editorial_timezone
        ON CONFLICT (platform_id, day, draft_id) DO UPDATE SET started_at = EXCLUDED.started_at
    """)


def downgrade() -> None:
    op.drop_table("publication_day_slots")
    op.drop_column("publication_delivery_control", "development_daily_limit")
