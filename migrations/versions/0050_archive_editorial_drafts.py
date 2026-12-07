"""Добавляет дату архивирования черновика."""

import sqlalchemy as sa
from alembic import op

revision = "0050_archive_editorial_drafts"
down_revision = "0049_post_release_languages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("editorial_drafts", sa.Column("archived_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM editorial_drafts WHERE archived_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Откат уберёт отметки об архивировании постов';
            END IF;
        END $$;
        """
    )
    op.drop_column("editorial_drafts", "archived_at")
