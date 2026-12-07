"""Хранит подтверждение оригинала при сохранении собственного поста."""

import sqlalchemy as sa
from alembic import op

revision = "0051_author_approved_own_posts"
down_revision = "0050_archive_editorial_drafts"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_editorial_drafts_author_approved"


def upgrade() -> None:
    op.add_column(
        "editorial_drafts",
        sa.Column("author_approved", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_check_constraint(
        _CONSTRAINT, "editorial_drafts", "kind = 'own' OR NOT author_approved"
    )


def downgrade() -> None:
    op.execute(
        """DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM editorial_drafts WHERE author_approved) THEN
                RAISE EXCEPTION 'Откат уберёт режим согласования собственных постов';
            END IF;
        END $$;"""
    )
    op.drop_constraint(_CONSTRAINT, "editorial_drafts", type_="check")
    op.drop_column("editorial_drafts", "author_approved")
