"""Хранит текущий шаг ввода редактора в Telegram."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0039_editorial_bot_input"
down_revision = "0038_analytics"
branch_labels = None
depends_on = None

_TABLE = "editorial_bot_inputs"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column(
            "actor_id",
            sa.Uuid(),
            sa.ForeignKey("actors.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("data", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("id", name="uq_editorial_bot_inputs_id"),
        sa.CheckConstraint("action <> ''", name="ck_editorial_bot_inputs_action"),
        sa.CheckConstraint("jsonb_typeof(data) = 'object'", name="ck_editorial_bot_inputs_data"),
    )


def downgrade() -> None:
    op.drop_table(_TABLE)
