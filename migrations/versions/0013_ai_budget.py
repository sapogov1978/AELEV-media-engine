"""Сохраняет резервы и расходы на вызовы модели."""

import sqlalchemy as sa
from alembic import op

revision = "0013_ai_budget"
down_revision = "0012_telegram_protected_content"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ai_usage",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("schema_version", sa.BigInteger(), nullable=False),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("maximum_microusd", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=9), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("actual_microusd", sa.BigInteger(), nullable=True),
        sa.Column("input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
        sa.CheckConstraint(
            "schema_version > 0 AND maximum_microusd > 0",
            name="ck_ai_usage_reservation",
        ),
        sa.CheckConstraint(
            "(status = 'reserved' AND settled_at IS NULL AND actual_microusd IS NULL "
            "AND input_tokens IS NULL AND output_tokens IS NULL) "
            "OR (status = 'settled' AND settled_at IS NOT NULL "
            "AND actual_microusd IS NOT NULL AND actual_microusd >= 0 "
            "AND input_tokens IS NOT NULL AND input_tokens >= 0 "
            "AND output_tokens IS NOT NULL AND output_tokens >= 0) "
            "OR (status = 'cancelled' AND settled_at IS NOT NULL "
            "AND actual_microusd IS NOT NULL AND actual_microusd = 0 "
            "AND input_tokens IS NULL AND output_tokens IS NULL)",
            name="ck_ai_usage_outcome",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ai_usage_reserved_at", "ai_usage", ["reserved_at"])


def downgrade() -> None:
    op.drop_index("ix_ai_usage_reserved_at", table_name="ai_usage")
    op.drop_table("ai_usage")
