"""Добавляет оценку и слоты внешней очереди."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0055_ranked_external_release"
down_revision = "0054_editorial_languages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publication_external_plan",
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), primary_key=True),
        sa.Column(
            "original_review_id", sa.Uuid(), sa.ForeignKey("editorial_reviews.id"), nullable=False
        ),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("score", sa.Integer()),
        sa.Column("ranking", JSONB(none_as_null=True)),
        sa.Column("slot_at", sa.DateTime(timezone=True)),
        sa.Column("slot_until", sa.DateTime(timezone=True)),
        sa.Column("urgent", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("requeued_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "(score IS NOT NULL AND score BETWEEN 0 AND 30 AND ranking IS NOT NULL) "
            "OR (score IS NULL AND ranking IS NULL)",
            name="ck_external_plan_rank",
        ),
        sa.CheckConstraint(
            "(slot_at IS NULL) = (slot_until IS NULL) AND "
            "(slot_at IS NULL OR slot_at < slot_until) AND (NOT urgent OR slot_at IS NOT NULL)",
            name="ck_external_plan_slot",
        ),
    )
    op.create_index("ix_external_plan_slot", "publication_external_plan", ["slot_at"])


def downgrade() -> None:
    op.drop_table("publication_external_plan")
