"""Хранит заголовок отдельно в каждой языковой ревизии черновика."""

import sqlalchemy as sa
from alembic import op

revision = "0015_editorial_titles"
down_revision = "0014_fact_check_evidence"
branch_labels = None
depends_on = None

_TABLE = "editorial_draft_revisions"
_CHECK = "ck_editorial_draft_revisions_title"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("title", sa.String(300), nullable=True))
    op.create_check_constraint(_CHECK, _TABLE, "title IS NULL OR length(title) BETWEEN 1 AND 300")


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_draft_revisions IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM editorial_draft_revisions WHERE title IS NOT NULL) THEN
                RAISE EXCEPTION 'Нельзя убрать заголовки: есть редакционные тексты с заголовками';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "title")
