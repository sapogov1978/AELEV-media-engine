"""Сохраняет происхождение подготовленных переводов."""

import sqlalchemy as sa
from alembic import op

revision = "0009_editorial_translation"
down_revision = "0008_editorial_review"
branch_labels = None
depends_on = None

_TABLE = "editorial_draft_revisions"
_CHECK = "ck_editorial_draft_revisions_translation"
_UNIQUE = "uq_editorial_draft_revisions_translation"
_FOREIGN_KEY = "fk_editorial_draft_revisions_translation_job"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("translation_job_id", sa.Uuid(), nullable=True))
    op.add_column(_TABLE, sa.Column("translation_provider", sa.String(80), nullable=True))
    op.create_foreign_key(_FOREIGN_KEY, _TABLE, "jobs", ["translation_job_id"], ["id"])
    op.create_unique_constraint(_UNIQUE, _TABLE, ["translation_job_id"])
    op.create_check_constraint(
        _CHECK,
        _TABLE,
        "(translation_job_id IS NULL AND translation_provider IS NULL) OR "
        "(translation_job_id IS NOT NULL AND original_revision_id IS NOT NULL "
        "AND translation_provider IS NOT NULL AND length(translation_provider) > 0)",
    )


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_constraint(_UNIQUE, _TABLE, type_="unique")
    op.drop_constraint(_FOREIGN_KEY, _TABLE, type_="foreignkey")
    op.drop_column(_TABLE, "translation_provider")
    op.drop_column(_TABLE, "translation_job_id")
