"""Добавляет время возврата внешнего поста в очередь."""

import sqlalchemy as sa
from alembic import op

revision = "0047_expired_post_requeue"
down_revision = "0046_draft_review_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("publication_schedules", sa.Column("requeued_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("publication_schedules", "requeued_at")
