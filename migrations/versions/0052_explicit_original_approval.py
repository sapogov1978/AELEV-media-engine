"""Различает решения редактора и прежние автоматические подтверждения."""

import sqlalchemy as sa
from alembic import op

revision = "0052_explicit_original_approval"
down_revision = "0051_author_approved_own_posts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "editorial_reviews",
        sa.Column("confirmed_explicitly", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute(
        """
        UPDATE editorial_reviews AS review
        SET confirmed_explicitly = true
        FROM editorial_drafts AS draft
        WHERE review.draft_id = draft.id
          AND NOT (
              draft.author_approved AND review.stage = 'original' AND review.decision = 'accepted'
          )
        """
    )


def downgrade() -> None:
    op.drop_column("editorial_reviews", "confirmed_explicitly")
