"""Добавляет площадки, языковые назначения и согласования публикаций."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "0017_publication_targets"
down_revision = "0014_fact_check_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publication_platforms",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(300), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.UniqueConstraint("name", name="uq_publication_platform_name"),
        sa.CheckConstraint("version > 0", name="ck_publication_platform_version"),
    )
    op.create_table(
        "publication_destinations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "platform_id", sa.Uuid(), sa.ForeignKey("publication_platforms.id"), nullable=False
        ),
        sa.Column("language", sa.String(8), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("platform_id", "language", name="uq_publication_destination_language"),
        sa.CheckConstraint(
            "language IN ('ru', 'sr-Latn', 'en')", name="ck_publication_destination_language"
        ),
    )
    op.create_table(
        "publication_selections",
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("platform_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.CheckConstraint("version > 0", name="ck_publication_selection_version"),
    )
    op.create_table(
        "publication_approvals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), nullable=False),
        sa.Column("draft_version", sa.Integer(), nullable=False),
        sa.Column("selection_version", sa.Integer(), nullable=False),
        sa.Column("editor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("review_id", sa.Uuid(), sa.ForeignKey("editorial_reviews.id"), nullable=False),
        sa.Column("preview_token", sa.String(64), nullable=False),
        sa.Column("targets", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("draft_id", "preview_token", name="uq_publication_approval_preview"),
        sa.CheckConstraint(
            "draft_version > 0 AND selection_version > 0", name="ck_publication_approval_versions"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(targets) = 'array' AND targets <> '[]'::jsonb",
            name="ck_publication_approval_targets",
        ),
    )
    op.create_index(
        "ix_publication_approval_draft_time", "publication_approvals", ["draft_id", "created_at"]
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE publication_approvals, publication_selections, "
        "publication_destinations, publication_platforms IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_approvals)
                OR EXISTS (SELECT 1 FROM publication_selections)
                OR EXISTS (SELECT 1 FROM publication_destinations)
                OR EXISTS (SELECT 1 FROM publication_platforms)
            THEN
                RAISE EXCEPTION 'Downgrade would discard publication configuration or approvals';
            END IF;
        END;
        $$;
    """)
    op.drop_table("publication_approvals")
    op.drop_table("publication_selections")
    op.drop_table("publication_destinations")
    op.drop_table("publication_platforms")
