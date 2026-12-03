"""Хранит общее состояние паузы выпуска."""

from uuid import UUID

import sqlalchemy as sa
from alembic import op

revision = "0021_publication_pause"
down_revision = "0020_external_candidate_decision"
branch_labels = None
depends_on = None

_CONTROL_ID = UUID("b6cda75b-fad4-4680-9826-9cc4dce286cf")


def upgrade() -> None:
    control = op.create_table(
        "publication_delivery_control",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            f"id = '{_CONTROL_ID}'", name="ck_publication_delivery_control_singleton"
        ),
    )
    op.bulk_insert(control, [{"id": _CONTROL_ID, "paused": False}])


def downgrade() -> None:
    op.execute("LOCK TABLE publication_delivery_control IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_delivery_control WHERE paused) THEN
                RAISE EXCEPTION 'Нельзя удалить настройку действующей паузы публикаций';
            END IF;
        END
        $$;
        """
    )
    op.drop_table("publication_delivery_control")
