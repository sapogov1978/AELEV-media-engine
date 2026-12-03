"""Хранит общий бюджет попыток GitHub REST."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0010_int02_github_budget"
down_revision = "0009_editorial_translation"
branch_labels = None
depends_on = None

_TABLE = "github_request_budget"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.SmallInteger(), nullable=False, autoincrement=False),
        sa.Column("attempt_times", ARRAY(sa.DateTime(timezone=True)), nullable=False),
        sa.Column("blocked_until", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_github_request_budget_singleton"),
        sa.CheckConstraint(
            "cardinality(attempt_times) <= 30", name="ck_github_request_budget_size"
        ),
        sa.CheckConstraint(
            "array_position(attempt_times, NULL) IS NULL",
            name="ck_github_request_budget_timestamps",
        ),
    )


def downgrade() -> None:
    op.drop_table(_TABLE)
