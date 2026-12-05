"""Хранит подтверждённые публикации и снимки метрик."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0038_analytics"
down_revision = "0037_editorial_bot_delivery"
branch_labels = None
depends_on = None

_PUBLICATIONS = "analytics_publications"
_SNAPSHOTS = "analytics_metric_snapshots"


def upgrade() -> None:
    op.create_table(
        _PUBLICATIONS,
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey("publication_automatic_attempts.id"),
            primary_key=True,
        ),
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), nullable=False),
        sa.Column(
            "approval_id", sa.Uuid(), sa.ForeignKey("publication_approvals.id"), nullable=False
        ),
        sa.Column(
            "platform_id", sa.Uuid(), sa.ForeignKey("publication_platforms.id"), nullable=False
        ),
        sa.Column("platform_name", sa.String(300), nullable=False),
        sa.Column("language", sa.String(8), nullable=False),
        sa.Column("title", sa.String(300)),
        sa.Column("topic", sa.String(160)),
        sa.Column("tags", postgresql.ARRAY(sa.String(65)), nullable=False),
        sa.Column("source_url", sa.String(2048)),
        sa.Column("adapter_key", sa.String(64), nullable=False),
        sa.Column("provider_reference", sa.String(512), nullable=False),
        sa.Column("provider_post_id", sa.String(128)),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "language IN ('ru', 'sr-Latn', 'en')", name="ck_analytics_publication_language"
        ),
    )
    op.create_index(
        "ix_analytics_publication_confirmed", _PUBLICATIONS, ["confirmed_at", "attempt_id"]
    )
    op.create_table(
        _SNAPSHOTS,
        sa.Column(
            "attempt_id", sa.Uuid(), sa.ForeignKey(f"{_PUBLICATIONS}.attempt_id"), primary_key=True
        ),
        sa.Column("collection_id", sa.Uuid(), primary_key=True),
        sa.Column("collected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("metrics", postgresql.JSONB(), nullable=False),
        sa.Column("click_url", sa.String(2048)),
        sa.CheckConstraint("schema_version > 0", name="ck_analytics_snapshot_version"),
        sa.CheckConstraint("measured_at <= collected_at", name="ck_analytics_snapshot_time"),
        sa.CheckConstraint(
            "jsonb_typeof(metrics) = 'object'", name="ck_analytics_snapshot_metrics"
        ),
    )
    op.create_index(
        "ix_analytics_snapshot_time", _SNAPSHOTS, ["attempt_id", "measured_at", "collection_id"]
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE analytics_publications, analytics_metric_snapshots IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM analytics_publications) THEN
                RAISE EXCEPTION 'Откат удалит сохранённую историю публикаций и снимки метрик';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(_SNAPSHOTS)
    op.drop_table(_PUBLICATIONS)
