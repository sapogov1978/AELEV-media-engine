"""Хранит состояние уведомлений и время повтора после ограничения Telegram."""

import sqlalchemy as sa
from alembic import op

from aelev_media_engine.editorial_bot import digest_models  # noqa: F401

revision = "0037_editorial_bot_delivery"
down_revision = "0036_editorial_bot"
branch_labels = None
depends_on = None

_TABLE = "editorial_bot_deliveries"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id"), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "state IN ('reserved', 'sent', 'unknown', 'rejected', 'rate_limited')",
            name="ck_editorial_bot_deliveries_state",
        ),
        sa.CheckConstraint(
            "(state = 'rate_limited') = (retry_at IS NOT NULL)",
            name="ck_editorial_bot_deliveries_retry",
        ),
    )
    op.create_index(
        "ix_editorial_bot_deliveries_retry",
        _TABLE,
        ["retry_at"],
        postgresql_where=sa.text("retry_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_bot_deliveries IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM editorial_bot_deliveries) THEN
                RAISE EXCEPTION 'Нельзя удалить журнал уведомлений редакции';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(_TABLE)
