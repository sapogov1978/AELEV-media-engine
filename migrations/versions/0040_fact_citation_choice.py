"""Хранит выбор ссылок проверки фактов в редакторском согласовании."""

import sqlalchemy as sa
from alembic import op

revision = "0040_fact_citation_choice"
down_revision = "0039_editorial_bot_input"
branch_labels = None
depends_on = None

_TABLE = "editorial_reviews"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("include_fact_citations", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_reviews IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM editorial_reviews WHERE NOT include_fact_citations) THEN
                RAISE EXCEPTION 'Откат удалит решение об исключении ссылок из публикации';
            END IF;
        END
        $$;
        """
    )
    op.drop_column(_TABLE, "include_fact_citations")
