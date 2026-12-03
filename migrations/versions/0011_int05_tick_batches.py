"""Хранит арендованную обработку принятого сигнала планировщика."""

import sqlalchemy as sa
from alembic import op

revision = "0011_int05_tick_batches"
down_revision = "0010_translation_approval"
branch_labels = None
depends_on = None

_TABLE = "inbound_tick_batches"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("event_id", sa.Uuid(), sa.ForeignKey("inbound_events.id"), primary_key=True),
        sa.Column("jobs_left", sa.Integer(), nullable=False),
        sa.Column("lease_token", sa.Uuid()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("jobs_left BETWEEN 0 AND 100", name="ck_inbound_tick_batches_jobs_left"),
        sa.CheckConstraint(
            "(lease_token IS NULL) = (lease_expires_at IS NULL)",
            name="ck_inbound_tick_batches_lease",
        ),
        sa.CheckConstraint(
            "(completed_at IS NULL AND jobs_left > 0) OR "
            "(completed_at IS NOT NULL AND jobs_left = 0 AND lease_token IS NULL)",
            name="ck_inbound_tick_batches_completion",
        ),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE inbound_tick_batches IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM inbound_tick_batches WHERE completed_at IS NULL) THEN
                RAISE EXCEPTION 'Ожидается завершение принятых сигналов планировщика';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(_TABLE)
