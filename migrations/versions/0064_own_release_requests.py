"""Запрос выпуска собственного поста до готовности переводов."""

import sqlalchemy as sa
from alembic import op

revision = "0064_own_release_requests"
down_revision = "0063_publication_variants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publication_own_requests",
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), primary_key=True),
        sa.Column("editor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column(
            "original_review_id", sa.Uuid(), sa.ForeignKey("editorial_reviews.id"), nullable=False
        ),
        sa.Column("signature", sa.String(64), nullable=False),
        sa.Column("preview_token", sa.String(64), nullable=False),
        sa.Column("include_fact_citations", sa.Boolean(), nullable=False),
        sa.Column("publish_now", sa.Boolean(), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True)),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approval_id", sa.Uuid(), sa.ForeignKey("publication_approvals.id")),
    )
    op.create_index(
        "ix_own_requests_pending",
        "publication_own_requests",
        ["checked_at", "draft_id"],
        postgresql_where=sa.text("approval_id IS NULL"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE publication_own_requests IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM publication_own_requests WHERE approval_id IS NULL) THEN
                RAISE EXCEPTION 'Сначала завершите подготовку собственных постов к выпуску';
            END IF;
        END $$;
    """)
    op.drop_table("publication_own_requests")
