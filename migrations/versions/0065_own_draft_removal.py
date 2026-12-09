"""Удаление собственных черновиков."""

import sqlalchemy as sa
from alembic import op

revision = "0065_own_draft_removal"
down_revision = "0064_own_release_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "editorial_drafts", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM editorial_drafts WHERE deleted_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Откат сделает удалённые черновики доступными';
            END IF;
        END $$;
    """)
    op.drop_column("editorial_drafts", "deleted_at")
