"""Сохранить этап автоматической подготовки внешнего поста."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0080_external_preparation"
down_revision = "0079_story_review"
branch_labels = None
depends_on = None
_TABLE = "editorial_selections"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("progress", postgresql.JSONB()))
    op.add_column(_TABLE, sa.Column("preparation_job_id", sa.Uuid(), sa.ForeignKey("jobs.id")))
    op.add_column(_TABLE, sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id")))


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_selections IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM editorial_selections WHERE progress IS NOT NULL "
            "OR preparation_job_id IS NOT NULL OR draft_id IS NOT NULL)"
        )
    ):
        raise RuntimeError("Откат удалит историю подготовки внешних постов")
    op.drop_column(_TABLE, "draft_id")
    op.drop_column(_TABLE, "preparation_job_id")
    op.drop_column(_TABLE, "progress")
