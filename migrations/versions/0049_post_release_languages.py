"""Разрешает выбор языков выпуска для всех типов постов."""

from alembic import op

revision = "0049_post_release_languages"
down_revision = "0048_provider_publication_time"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_editorial_drafts_external_language"
_MATERIAL_ONLY = "kind = 'external' OR (material_language IS NULL AND article_url IS NULL)"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "editorial_drafts", type_="check")
    op.create_check_constraint(_CONSTRAINT, "editorial_drafts", _MATERIAL_ONLY)


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM editorial_drafts
                       WHERE kind <> 'external' AND release_languages IS NOT NULL) THEN
                RAISE EXCEPTION 'Откат потеряет выбранные языки собственных постов или новостей';
            END IF;
        END $$;
        """
    )
    op.drop_constraint(_CONSTRAINT, "editorial_drafts", type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        "editorial_drafts",
        "kind = 'external' OR (material_language IS NULL AND article_url IS NULL "
        "AND release_languages IS NULL)",
    )
