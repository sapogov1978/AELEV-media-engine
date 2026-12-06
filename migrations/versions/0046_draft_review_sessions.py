"""Добавляет сеансы просмотра черновиков."""

import sqlalchemy as sa
from alembic import op

revision = "0046_draft_review_sessions"
down_revision = "0045_platform_token_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "editorial_draft_review_sessions",
        sa.Column("draft_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["draft_id"], ["editorial_drafts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"]),
        sa.PrimaryKeyConstraint("draft_id"),
    )


def downgrade() -> None:
    op.drop_table("editorial_draft_review_sessions")
