"""Разделяет решения по оригиналу и комплекту языковых версий."""

import sqlalchemy as sa
from alembic import op

revision = "0010_translation_approval"
down_revision = "0009_editorial_translation"
branch_labels = None
depends_on = None

_TABLE = "editorial_reviews"
_CHECK = "ck_editorial_reviews_stage"
_VERSION_CHECK = "ck_editorial_reviews_draft_version"
_INDEX = "ix_editorial_reviews_stage_created"


def upgrade() -> None:
    op.add_column(
        _TABLE, sa.Column("stage", sa.String(9), nullable=False, server_default="localized")
    )
    op.create_check_constraint(_CHECK, _TABLE, "stage IN ('original', 'localized')")
    op.drop_constraint(_VERSION_CHECK, _TABLE, type_="check")
    op.alter_column(_TABLE, "draft_version", existing_type=sa.Integer(), nullable=True)
    op.create_check_constraint(
        _VERSION_CHECK,
        _TABLE,
        "(stage = 'original' AND draft_version IS NULL) OR "
        "(stage = 'localized' AND draft_version IS NOT NULL AND draft_version > 0)",
    )
    op.create_index(_INDEX, _TABLE, ["draft_id", "stage", "created_at", "id"])


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_reviews IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM editorial_reviews WHERE stage = 'original') THEN
                RAISE EXCEPTION 'Нельзя откатить раздельные решения по оригиналу и локализациям';
            END IF;
        END
        $$;
        """
    )
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_constraint(_VERSION_CHECK, _TABLE, type_="check")
    op.alter_column(_TABLE, "draft_version", existing_type=sa.Integer(), nullable=False)
    op.create_check_constraint(_VERSION_CHECK, _TABLE, "draft_version > 0")
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "stage")
