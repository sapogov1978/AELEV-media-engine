"""Сохранить задание редактора и этапы проверки новости."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0079_story_review"
down_revision = "0078_development_cover"
branch_labels = None
depends_on = None
_TABLE = "editorial_development_proposals"
_NAME = "ck_development_proposals_decision"
_OLD = (
    "'draft_created', 'technical_only', 'unconfirmed_impact',"
    " 'unavailable', 'already_prepared', 'merge', 'digest', 'skip'"
)


def _decisions(values: str) -> None:
    op.drop_constraint(_NAME, _TABLE, type_="check")
    op.create_check_constraint(_NAME, _TABLE, f"decision IN ({values})")


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("progress", postgresql.JSONB(), nullable=True))
    _decisions(_OLD + ", 'duplicate', 'quality_rejected'")


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_development_proposals IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM editorial_development_proposals WHERE "
            "progress IS NOT NULL OR decision IN ('duplicate','quality_rejected'))"
        )
    ):
        raise RuntimeError("Откат удалит данные литературной проверки")
    _decisions(_OLD)
    op.drop_column(_TABLE, "progress")
