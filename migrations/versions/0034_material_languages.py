"""Хранит язык внешнего материала и языки выпуска."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0034_material_languages"
down_revision = "0033_publication_accounts"
branch_labels = None
depends_on = None

_TABLE = "editorial_drafts"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("article_url", sa.String(2048)))
    op.add_column(_TABLE, sa.Column("material_language", sa.String(2)))
    op.add_column(_TABLE, sa.Column("release_languages", ARRAY(sa.String(8))))
    op.create_check_constraint(
        "ck_editorial_drafts_material_language", _TABLE, "material_language IN ('en', 'ru', 'sr')"
    )
    op.create_check_constraint(
        "ck_editorial_drafts_external_language",
        _TABLE,
        "kind = 'external' OR (material_language IS NULL AND article_url IS NULL "
        "AND release_languages IS NULL)",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM editorial_drafts WHERE material_language IS NOT NULL
                    OR article_url IS NOT NULL OR release_languages IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Предыдущая схема не поддерживает языки внешних материалов';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint("ck_editorial_drafts_external_language", _TABLE, type_="check")
    op.drop_constraint("ck_editorial_drafts_material_language", _TABLE, type_="check")
    op.drop_column(_TABLE, "release_languages")
    op.drop_column(_TABLE, "material_language")
    op.drop_column(_TABLE, "article_url")
